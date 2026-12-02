#!/usr/bin/env python3
"""Private enrollment API. Publish /jremote with Tailscale Serve HTTPS."""
import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import struct
import time
import threading
import smtplib
import ssl
from datetime import datetime, timezone
from email.message import EmailMessage
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

OPERATOR = "remote-operator-01"
DEVICE = "remote-device-01"
BOTH = "both"
USER_NAME = re.compile(r"[a-z][a-z0-9_.-]{2,31}")
PASSWORD_ROUNDS = 600_000
EMAIL = re.compile(r"[a-z0-9][a-z0-9.!#$%&'*+/=?^_`{|}~-]{0,63}@[a-z0-9](?:[a-z0-9.-]{0,249}[a-z0-9])?\.[a-z]{2,63}")
CODE = re.compile(r"[A-Z2-9]{10}")
INSTALL_ID = re.compile(r"[A-Za-z0-9._-]{8,64}")
APP_VERSION = re.compile(r"[0-9][a-zA-Z0-9.+-]{0,31}")
HEARTBEAT_STATUSES = (
    "ready", "session", "connecting", "adb", "consent",
    "network", "notification", "paused", "stopped", "error",
)
HEARTBEAT_UNSTABLE_SECONDS = 60
HEARTBEAT_OFFLINE_SECONDS = 90
GUEST = "paired-guest"
RELAY_VERSION = "0.9.21-beta"
PERMANENT_CERT_SHA256 = "2543ca33493683c767852a2bd82f5dd9a53a4950ec5eed2b4727da080faaefa4"
SHA256_HEX = re.compile(r"[0-9a-f]{64}")
COUNTRY_CODE = re.compile(r"[A-Z]{2}")
MAX_HISTORY_RECORDS = 1000
MAX_PUSH_EVENTS = 128


def extract_geo(headers, address):
    """Extract approximate IP geolocation metadata from reverse-proxy headers (never GPS)."""
    ip = ""
    if headers is not None:
        cf_ip = (headers.get("CF-Connecting-IP") or "").strip()
        xff = (headers.get("X-Forwarded-For") or "").split(",")[0].strip()
        ip = cf_ip or xff or (address or "")
    else:
        ip = address or ""
    ip = ip[:64]
    country = (headers.get("CF-IPCountry") or "").strip().upper() if headers is not None else ""
    if not COUNTRY_CODE.fullmatch(country) or country in ("XX", "T1"):
        country = ""
    city = optional_short_label((headers.get("CF-IPCity") or "") if headers is not None else "")
    isp = optional_short_label((headers.get("CF-ISP") or headers.get("CF-ASN") or "") if headers is not None else "")
    return {
        "ip": ip,
        "country": country,
        "city": city,
        "isp": isp,
        "approximate": True,
        "source": "ip_geolocation",
    }


def optional_install_id(value):
    if isinstance(value, str) and INSTALL_ID.fullmatch(value.strip()):
        return value.strip()
    return ""


def optional_version(value):
    if isinstance(value, str) and APP_VERSION.fullmatch(value.strip()):
        return value.strip()
    return ""


def optional_short_label(value):
    if not isinstance(value, str):
        return ""
    text = value.strip()
    if not 1 <= len(text) <= 48 or any(ord(char) < 32 for char in text):
        return ""
    return text


def token_hash(value):
    return hashlib.sha256(value.encode()).hexdigest()


def password_hash(password, salt):
    return hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), PASSWORD_ROUNDS).hex()



def display_name(value):
    if not isinstance(value, str):
        raise ValueError("missing name")
    text = value.strip()
    if not 1 <= len(text) <= 60 or any(ord(char) < 32 for char in text):
        raise ValueError("invalid name")
    return text

CURVE = b"ecdsa-sha2-nistp256"


def atomic(path, value):
    temp = path.with_suffix(".new")
    temp.write_text(value)
    os.replace(temp, path)


def public_key(value):
    fields = value.split()
    if len(fields) < 2 or fields[0] != CURVE.decode():
        raise ValueError()
    raw = base64.b64decode(fields[1], validate=True)
    curve = b"nistp256"
    prefix = struct.pack(">I", len(CURVE)) + CURVE + struct.pack(">I", len(curve)) + curve
    if len(raw) != len(prefix) + 69 or not raw.startswith(prefix + b"\0\0\0A\x04"):
        raise ValueError()
    return f"{fields[0]} {fields[1]}", hashlib.sha256(raw).hexdigest()


class Relay:
    def __init__(self, config, directory):
        self.config = config
        self.directory = directory
        self.path = directory / "state.json"
        self.state = json.loads(self.path.read_text()) if self.path.exists() else {"devices": {}, "operators": {}}
        self.state["schemaVersion"] = max(int(self.state.get("schemaVersion", 2)), 3)
        self.state.setdefault("devices", {})
        self.state.setdefault("operators", {})
        self.state.setdefault("sessionHistory", [])
        self.state.setdefault("securityAudit", [])
        self.state.setdefault("visualProfiles", {})
        self.state.setdefault("authorizations", {})
        self.state.setdefault("trustLists", {})
        self.state.setdefault("blacklists", {})
        self.state.setdefault("screenshots", {})
        self.state.setdefault("schedules", {})
        self.state.setdefault("fileTransfers", {})
        self.state.setdefault("helpRequests", [])
        self.state.setdefault("retentionDays", 90)
        self.accounts = self.state.setdefault("accounts", {})
        for username, entry in config["users"].items():
            self.accounts.setdefault(username, {**entry, "role": username, "enabled": True})
        for role, collection in ((DEVICE, "devices"), (OPERATOR, "operators")):
            for record in self.state[collection].values():
                record.setdefault("account", role)
        self.accounts.setdefault(GUEST, {"role": DEVICE, "name": "Dispositivo vinculado", "enabled": True})
        self.links = self.state.setdefault("pairLinks", {})
        self.challenges = {}
        self.pairings = {}
        self.limits = {}
        self.failures = {}
        self.alerts = {}
        self.presence_path = directory / "presence.json"
        self.presence = json.loads(self.presence_path.read_text()) if self.presence_path.exists() else {}
        self.events_path = directory / "events.json"
        self.events = json.loads(self.events_path.read_text()) if self.events_path.exists() else []
        self.event_seq = max((int(ev.get("seq", 0)) for ev in self.events if isinstance(ev, dict)), default=0)
        self.last_presence_save = 0.0
        self.commit()

    def emit_push_event(self, account, event_type, **fields):
        if not account or account == GUEST and event_type != "session_revoked":
            return
        self.event_seq += 1
        entry = {"seq": self.event_seq, "account": account, "type": event_type, "ts": int(time.time()), **fields}
        self.events.append(entry)
        if len(self.events) > MAX_PUSH_EVENTS:
            self.events = self.events[-MAX_PUSH_EVENTS:]
        atomic(self.events_path, json.dumps(self.events, ensure_ascii=False))

    def prune_history(self):
        days = int(self.state.get("retentionDays", 90))
        cutoff = int(time.time()) - max(1, days) * 86400
        history = self.state.setdefault("sessionHistory", [])
        history[:] = [row for row in history if int(row.get("startedAt", 0)) >= cutoff][-MAX_HISTORY_RECORDS:]

    def record_session_start(self, session_id, device_id, operator_id, operator, device, scope, geo, data):
        self.prune_history()
        history = self.state.setdefault("sessionHistory", [])
        now = int(time.time())
        # Automatic reconnect within 45s of same operator/device increments reconnectCount instead of new session.
        for existing in reversed(history[-10:]):
            if (
                existing.get("deviceId") == device_id
                and existing.get("operatorId") == operator_id
                and existing.get("outcome") == "active"
                and now - int(existing.get("lastUpdatedAt", existing.get("startedAt", 0))) <= 45
            ):
                existing["reconnectCount"] = int(existing.get("reconnectCount", 0)) + 1
                existing["sessionId"] = session_id
                existing["lastUpdatedAt"] = now
                return
        history.append({
            "sessionId": session_id,
            "deviceId": device_id,
            "deviceName": device.get("displayName", device.get("name", device_id[:12])),
            "operatorId": operator_id,
            "operatorName": operator.get("name", operator["account"]),
            "account": device["account"],
            "operatorAccount": operator["account"],
            "startedAt": now,
            "lastUpdatedAt": now,
            "endedAt": 0,
            "durationSec": 0,
            "outcome": "active",
            "endReason": "",
            "reconnectCount": 0,
            "capabilities": list(scope),
            "transport": optional_short_label(data.get("transport")) or ("wss_relay" if data.get("websocket") else "tailnet"),
            "clientVersion": optional_version(data.get("clientVersion")),
            "clientOs": optional_short_label(data.get("clientOs")),
            "geo": geo or {},
        })
        if len(history) > MAX_HISTORY_RECORDS:
            del history[:-MAX_HISTORY_RECORDS]

    def close_session_history(self, session_id, reason="ended", outcome="completed"):
        now = int(time.time())
        for row in reversed(self.state.setdefault("sessionHistory", [])):
            if row.get("sessionId") == session_id and row.get("outcome") == "active":
                row["endedAt"] = now
                row["lastUpdatedAt"] = now
                row["durationSec"] = max(0, now - int(row.get("startedAt", now)))
                row["outcome"] = outcome
                row["endReason"] = reason
                break

    def record_rejected_attempt(self, device_id, operator_id, operator, reason, geo):
        self.prune_history()
        now = int(time.time())
        self.state.setdefault("sessionHistory", []).append({
            "sessionId": f"rej-{secrets.token_hex(6)}",
            "deviceId": str(device_id or "")[:64],
            "deviceName": self.state["devices"].get(device_id, {}).get("name", ""),
            "operatorId": operator_id,
            "operatorName": operator.get("name", operator["account"]),
            "account": operator["account"],
            "operatorAccount": operator["account"],
            "startedAt": now,
            "lastUpdatedAt": now,
            "endedAt": now,
            "durationSec": 0,
            "outcome": "rejected",
            "endReason": reason,
            "reconnectCount": 0,
            "capabilities": [],
            "transport": "relay",
            "geo": geo or {},
        })

    def session_stats(self, username, include_ip=True):
        self.prune_history()
        now = int(time.time())
        rows = [
            row for row in self.state.get("sessionHistory", [])
            if row.get("account") == username or row.get("operatorAccount") == username
        ]
        sanitized = []
        for row in rows:
            item = dict(row)
            if not include_ip and isinstance(item.get("geo"), dict):
                item["geo"] = {k: v for k, v in item["geo"].items() if k != "ip"}
            sanitized.append(item)
        total = len(sanitized)
        successful = sum(1 for r in sanitized if r.get("outcome") in ("completed", "active"))
        failed = sum(1 for r in sanitized if r.get("outcome") == "failed")
        rejected = sum(1 for r in sanitized if r.get("outcome") == "rejected")
        durations = [
            max(0, (now - int(r["startedAt"])) if r.get("outcome") == "active" else int(r.get("durationSec", 0)))
            for r in sanitized if r.get("outcome") in ("completed", "active")
        ]
        total_dur = sum(durations)
        avg_dur = (total_dur // len(durations)) if durations else 0
        longest = max(durations, default=0)
        starts = [int(r.get("startedAt", 0)) for r in sanitized if int(r.get("startedAt", 0)) > 0]
        day_cut = now - 86400
        week_cut = now - 7 * 86400
        month_cut = now - 30 * 86400
        return {
            "firstConnection": min(starts, default=0),
            "lastConnection": max(starts, default=0),
            "totalSessions": total,
            "successfulSessions": successful,
            "failedSessions": failed,
            "rejectedAttempts": rejected,
            "totalDurationSec": total_dur,
            "averageDurationSec": avg_dur,
            "longestDurationSec": longest,
            "daySessions": sum(1 for r in sanitized if int(r.get("startedAt", 0)) >= day_cut),
            "weekSessions": sum(1 for r in sanitized if int(r.get("startedAt", 0)) >= week_cut),
            "monthSessions": sum(1 for r in sanitized if int(r.get("startedAt", 0)) >= month_cut),
            "retentionDays": int(self.state.get("retentionDays", 90)),
            "history": sanitized[-200:],
            "serverTime": now,
        }

    def commit(self):
        devices = self.state["devices"]
        by_port = {device["port"]: identity for identity, device in devices.items()}
        for identity, operator in self.state["operators"].items():
            target = by_port.get(operator.get("port"))
            if target is not None and not self.can_connect(identity, operator, target):
                operator.pop("port", None)
        atomic(self.path, json.dumps(self.state, ensure_ascii=False))
        devices = self.state["devices"]
        for role, records, rule in (
            (DEVICE, devices.values(), 'permitlisten'),
            (OPERATOR, (rec for rec in self.state["operators"].values() if rec.get("port")), 'permitopen'),
        ):
            atomic(self.directory / role, "".join(
                f'{self.ssh_restrictions(rec)}restrict,port-forwarding,{rule}="127.0.0.1:{rec["port"]}" {rec["key"]}\n'
                for rec in records if rec.get("authorized", True)
                and self.accounts.get(rec["account"], {}).get("enabled")
            ))

    @staticmethod
    def ssh_restrictions(record):
        return 'from="127.0.0.1",' if record.get("wssOnly") or record["account"] == GUEST else ''

    def settings(self, port):
        return {**self.config["ssh"], "relayPort": port}

    def grant(self, operator_id, operator, device_id):
        grant = self.links.get(device_id, {}).get(operator_id)
        if (grant and grant["account"] == operator["account"]
                and (grant["expires"] == 0 or grant["expires"] > int(time.time()))):
            return grant
        return None

    def can_connect(self, identity, operator, target):
        device = self.state["devices"].get(target)
        if not (device and device.get("authorized", True)
                and self.accounts.get(device["account"], {}).get("enabled")):
            return False
        if self.is_blacklisted(device["account"], target_user=operator["account"], target_device=operator.get("deviceId"), operator_id=identity):
            return False
        if (device["account"] == operator["account"]
                or self.grant(identity, operator, target)
                or (operator["account"] == OPERATOR and device["account"] == DEVICE)):
            return True
        rule = self.find_active_authorization(device["account"], operator["account"], target, identity)
        return rule is not None

    def record_security_audit(self, account, event_type, **details):
        log = self.state.setdefault("securityAudit", [])
        log.append({"ts": int(time.time()), "account": account, "type": event_type, **details})
        if len(log) > 500:
            del log[:-500]

    def is_blacklisted(self, owner_account, target_user=None, target_device=None, operator_id=None):
        entries = self.state.setdefault("blacklists", {}).get(owner_account, [])
        if not entries:
            return False
        now = int(time.time())
        active = []
        blocked = False
        for item in entries:
            exp = item.get("expiresAt")
            if exp is not None and int(exp) > 0 and int(exp) <= now:
                continue
            active.append(item)
            t_type = item.get("targetType")
            t_val = item.get("targetId")
            if t_type == "user" and target_user and t_val == target_user:
                blocked = True
            elif t_type == "device" and t_val and t_val in (target_device, operator_id):
                blocked = True
            elif t_type == "request" and t_val and t_val in (target_user, target_device, operator_id):
                blocked = True
        if len(active) != len(entries):
            self.state["blacklists"][owner_account] = active
        return blocked

    def evaluate_authorization_rule(self, rule, now_ts=None):
        now = int(time.time()) if now_ts is None else int(now_ts)
        if rule.get("status") != "active":
            return False, rule.get("status", "revoked")
        exp = rule.get("expiresAt")
        if exp is not None and int(exp) > 0 and now >= int(exp):
            rule["status"] = "expired"
            return False, "expired_time"
        max_sess = rule.get("maxSessions")
        if max_sess is not None and int(max_sess) > 0 and int(rule.get("usedSessions", 0)) >= int(max_sess):
            rule["status"] = "expired"
            return False, "expired_sessions"
        tz_offset = int(rule.get("tzOffsetMinutes", 0))
        dt = datetime.fromtimestamp(now + tz_offset * 60, tz=timezone.utc)
        allowed_days = rule.get("allowedDays")
        if isinstance(allowed_days, list) and allowed_days:
            if dt.isoweekday() not in [int(d) for d in allowed_days]:
                return False, "outside_allowed_days"
        w_start = rule.get("windowStartMinute")
        w_end = rule.get("windowEndMinute")
        if w_start is not None and w_end is not None:
            minute_now = dt.hour * 60 + dt.minute
            ws, we = int(w_start), int(w_end)
            in_window = (ws <= minute_now <= we) if ws <= we else (minute_now >= ws or minute_now <= we)
            if not in_window:
                return False, "outside_time_window"
        return True, "ok"

    def find_active_authorization(self, owner_account, target_user, device_id, operator_id=None):
        rules = self.state.setdefault("authorizations", {}).get(owner_account, [])
        now = int(time.time())
        for rule in rules:
            if rule.get("targetUser") and rule.get("targetUser") != target_user:
                continue
            if rule.get("targetDeviceId") and rule.get("targetDeviceId") not in (device_id, operator_id):
                continue
            ok, _ = self.evaluate_authorization_rule(rule, now)
            if ok:
                return rule
        return None

    def active_capabilities_for_rule(self, rule, now_ts=None):
        now = int(time.time()) if now_ts is None else int(now_ts)
        caps = list(rule.get("capabilities") or ["view_control"])
        elev = rule.get("tempElevation")
        if isinstance(elev, dict):
            if int(elev.get("expiresAt", 0)) > now:
                for c in elev.get("capabilities", []):
                    if c not in caps:
                        caps.append(c)
            else:
                rule.pop("tempElevation", None)
        return caps

    def revoke_matching_authorizations(self, owner_account, target_user=None, target_device=None, reason="revoked"):
        rules = self.state.setdefault("authorizations", {}).get(owner_account, [])
        revoked_count = 0
        for rule in rules:
            if rule.get("status") != "active":
                continue
            match_u = target_user and rule.get("targetUser") == target_user
            match_d = target_device and rule.get("targetDeviceId") == target_device
            if (target_user is None and target_device is None) or match_u or match_d:
                rule["status"] = "revoked"
                rule["revokeReason"] = reason
                rule.pop("tempElevation", None)
                revoked_count += 1
        return revoked_count

    def list_devices(self, username, operator_id=None):
        operator = self.state["operators"].get(operator_id)
        return [
            {"id": key, "name": rec.get("displayName", rec["name"]), **self.device_status(key),
             "paired": bool(operator and self.grant(operator_id, operator, key)),
             "accessPassword": bool(operator and (self.grant(operator_id, operator, key) or {}).get("password"))}
            for key, rec in self.state["devices"].items()
            if rec.get("authorized", True) and self.accounts.get(rec["account"], {}).get("enabled")
            and (self.can_connect(operator_id, operator, key) if operator else
                 rec["account"] == username and username != GUEST)
        ]

    def inventory(self, username, operator_id=None, device_id=None):
        operators = self.state["operators"]
        devices = self.list_devices(username, operator_id)
        if operator_id:
            device_id = operators[operator_id].get("deviceId")
        if username == GUEST and device_id in self.state["devices"]:
            local = self.state["devices"][device_id]
            devices = [{"id": device_id, "name": local["name"], **self.device_status(device_id)}]
        rows = {row["id"]: {**row, "canReceive": True, "canControl": False,
                            "thisDevice": row["id"] == device_id} for row in devices}
        unlinked_operators = {}
        for identity, record in operators.items():
            account = record["account"]
            if not self.accounts.get(account, {}).get("enabled") or username != account:
                continue
            linked = record.get("deviceId")
            if linked in rows and self.state["devices"][linked]["account"] == account:
                rows[linked]["canControl"] = True
                rows[linked]["thisDevice"] |= identity == operator_id
                continue
            if linked and linked in self.state["devices"]:
                # Linked device was disabled or belongs elsewhere; do not emit a ghost operator row.
                continue
            op_name = record.get("name", self.accounts[account].get("name", account))
            dedup_key = record.get("installationId") or f"name:{op_name.casefold()}"
            candidate = {
                "id": identity, "name": op_name,
                "canReceive": False, "canControl": True, "thisDevice": identity == operator_id,
                "status": "controller", "lastSeen": record.get("lastSeen", 0),
                "version": record.get("version", ""),
            }
            existing = unlinked_operators.get(dedup_key)
            if existing is None or candidate["thisDevice"] or (
                not existing["thisDevice"] and candidate["lastSeen"] > existing["lastSeen"]
            ):
                unlinked_operators[dedup_key] = candidate
        for candidate in unlinked_operators.values():
            # Hide legacy unlinked ghost rows named like the default admin account when real devices exist.
            if not candidate["thisDevice"] and candidate["name"] == username and any(
                row["canReceive"] for row in rows.values()
            ):
                continue
            rows[candidate["id"]] = candidate
        return sorted(rows.values(), key=lambda row: (not row["thisDevice"], row["name"].casefold(), row["id"]))

    def device_inventory(self, token):
        identity = self.device_identity(token)
        if identity is None:
            return 403, {}
        username = self.state["devices"][identity]["account"]
        return 200, {"items": self.inventory(username, device_id=identity)}

    def device_identity(self, token):
        if not re.fullmatch(r"Bearer [A-Za-z0-9_-]{43}", token):
            return None
        digest = hashlib.sha256(token[7:].encode()).hexdigest()
        for identity, record in self.state["devices"].items():
            caps = (record.get("presenceToken", ""), record.get("token", ""))
            if (record.get("authorized", True) and self.accounts.get(record["account"], {}).get("enabled")
                    and any(hmac.compare_digest(digest, cap) for cap in caps)):
                return identity
        return None

    def device_status(self, identity):
        last = self.presence.get(identity)
        if not last:
            device = self.state["devices"].get(identity, {})
            return {
                "status": "paused",
                "lastSeen": device.get("lastSeen", 0),
                "lastStatus": "paused",
                "version": device.get("version", ""),
                "protected": False,
                "adbReady": False,
                "transportReady": False,
                "sessionActive": False,
                "serviceRunning": False,
            }
        seen = last["lastSeen"]
        age = max(0, int(time.time()) - seen)
        reported_status = last["status"]
        if reported_status in ("paused", "stopped", "consent"):
            effective = reported_status
        elif age <= HEARTBEAT_UNSTABLE_SECONDS:
            effective = reported_status
        elif age <= HEARTBEAT_OFFLINE_SECONDS:
            effective = "unstable"
        else:
            effective = "offline"
        return {
            "status": effective,
            "lastSeen": seen,
            "lastStatus": reported_status,
            "version": last.get("version", ""),
            "protected": bool(last.get("protected", False)),
            "adbReady": bool(last.get("adbReady", reported_status in ("ready", "session"))),
            "transportReady": bool(last.get("transportReady", reported_status in ("ready", "session"))),
            "sessionActive": bool(last.get("sessionActive", reported_status == "session")),
            "serviceRunning": bool(last.get("serviceRunning", reported_status in ("ready", "session", "connecting", "adb"))),
            "geo": last.get("geo", {}),
            "connectionType": last.get("connectionType", ""),
            "osVersion": last.get("osVersion", ""),
        }

    def heartbeat(self, token, data, geo=None):
        if not re.fullmatch(r"Bearer [A-Za-z0-9_-]{43}", token):
            return 403, {}
        status = data.get("status")
        version = data.get("version", "")
        if not isinstance(version, str) or version and not APP_VERSION.fullmatch(version):
            return 400, {}
        if status not in HEARTBEAT_STATUSES:
            return 400, {}
        identity = self.device_identity(token)
        if identity is None:
            return 403, {}
        previous = self.presence.get(identity, {})
        reported = version or previous.get("version", "")
        protected = bool(data.get("protected", previous.get("protected", False)))
        adb_ready = data.get("adbReady")
        transport_ready = data.get("transportReady")
        session_active = bool(data.get("sessionActive", status == "session"))
        service_running = bool(data.get("serviceRunning", status in ("ready", "session", "connecting", "adb")))
        conn_type = optional_short_label(data.get("connectionType")) or previous.get("connectionType", "")
        os_ver = optional_short_label(data.get("osVersion")) or previous.get("osVersion", "")
        if status in ("ready", "session"):
            if adb_ready is False:
                status = "adb"
                session_active = False
            elif transport_ready is False:
                status = "connecting"
                session_active = False
            elif session_active:
                status = "session"
        adb_flag = status in ("ready", "session") if adb_ready is None else bool(adb_ready)
        transport_flag = status in ("ready", "session") if transport_ready is None else bool(transport_ready)
        effective_geo = geo if isinstance(geo, dict) and geo.get("ip") else previous.get("geo", {})
        self.presence[identity] = {
            "status": status,
            "lastSeen": int(time.time()),
            "version": reported,
            "protected": protected,
            "adbReady": adb_flag,
            "transportReady": transport_flag,
            "sessionActive": session_active,
            "serviceRunning": service_running,
            "geo": effective_geo,
            "connectionType": conn_type,
            "osVersion": os_ver,
        }
        now = time.monotonic()
        if status != previous.get("status"):
            acct = self.state["devices"][identity].get("account", "")
            self.emit_push_event(acct, "presence_changed", deviceId=identity, status=status, adbReady=adb_flag)
        if (
            status != previous.get("status")
            or reported != previous.get("version")
            or protected != previous.get("protected")
            or session_active != previous.get("sessionActive")
            or now - self.last_presence_save >= 60
        ):
            atomic(self.presence_path, json.dumps(self.presence))
            self.last_presence_save = now
        now_epoch = int(time.time())
        active_session = self.state["devices"][identity].get("activeSession")
        valid_session_id = ""
        revoked_flag = False
        if isinstance(active_session, dict):
            op = self.state["operators"].get(active_session.get("operatorId"))
            is_valid = (
                not active_session.get("revoked")
                and int(active_session.get("expiresAt", 0)) > now_epoch
                and bool(op)
                and op.get("connection") == active_session.get("sessionId")
                and bool(self.accounts.get(op["account"], {}).get("enabled"))
            )
            if is_valid:
                valid_session_id = active_session.get("sessionId", "")
            else:
                revoked_flag = bool(active_session.get("revoked"))
        return 200, {
            "status": status,
            "serverTime": now_epoch,
            "sessionActive": bool(valid_session_id),
            "sessionRevoked": revoked_flag,
            "activeSessionId": valid_session_id,
        }

    def login(self, data):
        username = data.get("username")
        password = data.get("password")
        if not isinstance(username, str) or not USER_NAME.fullmatch(username):
            return 401, {}
        if not isinstance(password, str) or not 1 <= len(password) <= 256:
            return 401, {}
        entry = self.accounts.get(username)
        if entry is None or not entry["enabled"] or "digest" not in entry:
            return 401, {}
        if time.monotonic() < self.failures.get(username, 0):
            return 429, {}
        digest = hashlib.pbkdf2_hmac(
            "sha256", password.encode(), bytes.fromhex(entry["salt"]), PASSWORD_ROUNDS
        )
        if not hmac.compare_digest(digest, bytes.fromhex(entry["digest"])):
            self.failures[username] = time.monotonic() + 1
            return 401, {}
        return self.enroll(username, entry, data)

    def enroll(self, username, entry, data):
        assigned = entry["role"]
        unified = "publicKeys" in data
        # Preserve the single-role response expected by older clients.
        permissions = (OPERATOR, DEVICE) if assigned == BOTH or (username == OPERATOR and unified) else (assigned,)
        if unified:
            if "role" in data or not isinstance(data["publicKeys"], dict):
                return 400, {}
            roles = permissions
            keys = {role: public_key(data["publicKeys"][role]) for role in roles}
            if len({identity for _, identity in keys.values()}) != len(roles):
                return 400, {}
        else:
            requested = data.get("role", assigned)
            if requested not in permissions:
                return 401, {}
            roles = (requested,)
            keys = {requested: public_key(data["publicKey"])}

        install_id = optional_install_id(data.get("installationId"))
        app_version = optional_version(data.get("appVersion"))
        manufacturer = optional_short_label(data.get("manufacturer"))
        model = optional_short_label(data.get("model"))
        device_data = None
        replaced_device_id = None
        preserved_display_name = None
        if DEVICE in roles:
            name = display_name(data["name"])
            key, identity = keys[DEVICE]
            devices = self.state["devices"]
            if identity in devices:
                if devices[identity]["account"] != username:
                    return 409, {}
                port = devices[identity]["port"]
            else:
                duplicate = None
                if install_id and username != GUEST:
                    duplicate = next(
                        (
                            existing_id
                            for existing_id, rec in devices.items()
                            if rec.get("account") == username and rec.get("installationId") == install_id
                        ),
                        None,
                    )
                if duplicate is not None:
                    replaced_device_id = duplicate
                    port = devices[duplicate]["port"]
                    preserved_display_name = devices[duplicate].get("displayName")
                else:
                    occupied = {r["port"] for r in devices.values()}
                    port = next((p for p in range(27000, 28000) if p not in occupied), None)
                    if port is None:
                        return 409, {}
            device_data = key, identity, port, name
        if OPERATOR in roles:
            operator_name = display_name(data.get("name") or entry.get("name", username))
            _, identity = keys[OPERATOR]
            operators = self.state["operators"]
            previous = operators.get(identity)
            if previous and previous["account"] != username:
                return 409, {}
            if identity not in operators and len(operators) >= 500:
                return 409, {}

        grants = {}
        now_ts = int(time.time())
        if device_data is not None:
            key, identity, port, name = device_data
            if replaced_device_id is not None and replaced_device_id != identity:
                self.state["devices"].pop(replaced_device_id, None)
                if replaced_device_id in self.links:
                    self.links[identity] = self.links.pop(replaced_device_id)
                old_presence = self.presence.pop(replaced_device_id, None)
                if old_presence is not None and identity not in self.presence:
                    self.presence[identity] = old_presence
            device = self.state["devices"].setdefault(identity, {"key": key, "port": port})
            if device.get("account") not in (None, username):
                device.pop("displayName", None)
            if preserved_display_name and "displayName" not in device:
                device["displayName"] = preserved_display_name
            device.update(name=name, account=username, authorized=True, lastSeen=now_ts)
            if install_id:
                device["installationId"] = install_id
            if app_version:
                device["version"] = app_version
            if manufacturer:
                device["manufacturer"] = manufacturer
            if model:
                device["model"] = model
            response = self.settings(port)
            if identity not in self.presence:
                self.presence[identity] = {
                    "status": "paused",
                    "lastSeen": now_ts,
                    "version": app_version,
                    "protected": False,
                    "adbReady": False,
                    "transportReady": False,
                    "sessionActive": False,
                    "serviceRunning": False,
                }
            presence_token = secrets.token_urlsafe(32)
            device["presenceToken"] = hashlib.sha256(presence_token.encode()).hexdigest()
            response["presenceToken"] = presence_token
            response["deviceId"] = identity
            if data.get("websocket") is True:
                token = secrets.token_urlsafe(32)
                device["token"] = hashlib.sha256(token.encode()).hexdigest()
                response["tunnelToken"] = token
            else:
                device.pop("token", None)
            grants[DEVICE] = response
        if OPERATOR in roles:
            key, identity = keys[OPERATOR]
            operators = self.state["operators"]
            for old_op_id in list(operators):
                if old_op_id == identity:
                    continue
                old_op = operators[old_op_id]
                if old_op.get("account") != username:
                    continue
                same_install = bool(install_id and old_op.get("installationId") == install_id)
                same_device = bool(device_data is not None and old_op.get("deviceId") in (device_data[1], replaced_device_id))
                if same_install or same_device:
                    del operators[old_op_id]
            token = secrets.token_urlsafe(32)
            op_record = {
                "key": key, "account": username, "token": hashlib.sha256(token.encode()).hexdigest(),
                "name": operator_name, "lastSeen": now_ts,
            }
            if install_id:
                op_record["installationId"] = install_id
            if app_version:
                op_record["version"] = app_version
            if device_data is not None:
                op_record["deviceId"] = device_data[1]
            operators[identity] = op_record
            grants[OPERATOR] = {
                "token": token, "admin": username == OPERATOR, "devices": self.list_devices(username, identity),
                "items": self.inventory(username, operator_id=identity),
            }
        self.commit()
        return 200, {"permissions": grants} if unified else grants[roles[0]]

    def rate(self, key, interval, max_keys=4096):
        now = time.monotonic()
        self.limits = {key: until for key, until in self.limits.items() if until > now}
        if key in self.limits or len(self.limits) >= max_keys:
            return False
        self.limits[key] = now + interval
        return True

    def prepare_email(self, data, address):
        email = data.get("email", "").strip().lower()
        if len(email) > 254 or not EMAIL.fullmatch(email):
            return 400, {}, None
        if mail_transport() is None:
            return 503, {}, None
        now = int(time.time())
        self.challenges = {key: item for key, item in self.challenges.items() if item["until"] > now}
        if (len(self.challenges) >= 500 or not self.rate(("email-ip", address), 12)
                or not self.rate(("email", email), 60)):
            return 429, {}, None
        identity = secrets.token_urlsafe(24)
        code = f"{secrets.randbelow(100_000_000):08d}"
        self.challenges[identity] = {"email": email, "hash": token_hash(identity + code),
                                     "until": now + 600, "tries": 0}
        return 200, {"challenge": identity}, (email, code)

    def email_verify(self, data):
        challenge = data.get("challenge", "")
        code = data.get("code", "")
        if not isinstance(challenge, str) or not isinstance(code, str) or not re.fullmatch(r"[0-9]{8}", code):
            return 400, {}
        record = self.challenges.get(challenge)
        if not record or record["until"] < time.time() or record["tries"] >= 5:
            return 403, {}
        record["tries"] += 1
        if not hmac.compare_digest(record["hash"], token_hash(challenge + code)):
            return 403, {}
        self.challenges.pop(challenge)
        user = "mail-" + token_hash(record["email"])[:26]
        if user not in self.accounts and len(self.accounts) >= 1500:
            return 409, {}
        created = user not in self.accounts
        entry = self.accounts.setdefault(user, {"name": record["email"], "email": record["email"],
                                                "role": BOTH, "enabled": True})
        if not entry["enabled"] or entry.get("email") != record["email"]:
            return 403, {}
        try:
            status, response = self.enroll(user, entry, data)
        except (ValueError, KeyError, TypeError, AttributeError):
            status, response = 400, {}
        if status != 200:
            if created:
                self.accounts.pop(user, None)
            return status, response
        return 200, {**response, "username": user}

    def guest_enroll(self, data, address):
        if data.get("websocket") is not True:
            return 400, {}
        _, identity = public_key(data["publicKey"])
        if identity in self.state["devices"]:
            return 409, {}
        if (sum(record["account"] == GUEST for record in self.state["devices"].values()) >= 250
                or not self.rate(("guest-ip", address), 20)):
            return 429, {}
        return self.enroll(GUEST, self.accounts[GUEST], {**data, "role": DEVICE})

    def pairing(self, path, token, data, address):
        now = int(time.time())
        self.pairings = {key: item for key, item in self.pairings.items() if item["until"] > now}
        if path == "/pair/claim":
            matched = self.operator_identity(token)
            code = data.get("code", "")
            if matched is None:
                return 401, {}
            if not isinstance(code, str) or not CODE.fullmatch(code):
                return 400, {}
            operator_id, operator = matched
            if not self.rate(("pair-operator", operator_id), 2):
                return 429, {}
            item = self.pairings.get(code)
            if not item or item.get("operator"):
                return 404, {}
            dev_owner = self.state["devices"].get(item["device"], {}).get("account", "")
            if dev_owner and self.is_blacklisted(dev_owner, target_user=operator["account"], target_device=operator.get("deviceId"), operator_id=operator_id):
                self.record_security_audit(dev_owner, "blocked_pair_claim", operatorAccount=operator["account"], operatorId=operator_id)
                self.commit()
                return 403, {"error": "blacklisted"}
            proof = f"{secrets.randbelow(1_000_000):06d}"
            item.update(operator=operator_id, account=operator["account"], name=operator["name"], proof=proof)
            return 200, {"proof": proof}
        identity = self.device_identity(token)
        if identity is None:
            return 403, {}
        if path == "/pair/revoke":
            self.links.pop(identity, None)
            self.pairings = {code: item for code, item in self.pairings.items() if item["device"] != identity}
            self.revoke_device_sessions(identity)
            return 200, {}
        if path == "/pair/new":
            mode = data.get("permanent", False)
            password = data.get("password", "")
            if (type(mode) is not bool or not isinstance(password, str)
                    or password and (not mode or not 12 <= len(password) <= 128)):
                return 400, {}
            if (len(self.pairings) >= 500 or not self.rate(("pair-device", identity), 2)):
                return 429, {}
            self.pairings = {code: item for code, item in self.pairings.items() if item["device"] != identity}
            alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
            code = "".join(secrets.choice(alphabet) for _ in range(10))
            while code in self.pairings:
                code = "".join(secrets.choice(alphabet) for _ in range(10))
            password_record = {}
            if password:
                salt = secrets.token_hex(16)
                password_record = {"salt": salt, "password": password_hash(password, salt)}
            self.pairings[code] = {"device": identity, "until": now + 300, "permanent": mode, **password_record}
            return 200, {"code": code, "id": identity[:12].upper(), "validFor": 300}
        code = data.get("code", "")
        if not isinstance(code, str) or not CODE.fullmatch(code):
            return 400, {}
        item = self.pairings.get(code)
        if not item or item["device"] != identity:
            return 404, {}
        if path == "/pair/check":
            return 200, {key: item[key] for key in ("name", "proof") if key in item}
        if path != "/pair/approve" or not item.get("operator"):
            return 409, {}
        operator = self.state["operators"].get(item["operator"])
        if not operator or operator["account"] != item["account"] or data.get("proof") != item["proof"]:
            return 409, {}
        grants = self.links.setdefault(identity, {})
        for expired in [key for key, grant in grants.items() if 0 < grant["expires"] < now]:
            del grants[expired]
        if len(grants) >= 30 and item["operator"] not in grants:
            return 409, {}
        grants[item["operator"]] = {"account": item["account"],
                                     "expires": 0 if item["permanent"] else now + 900,
                                     **{key: item[key] for key in ("salt", "password") if key in item}}
        self.pairings.pop(code)
        self.commit()
        return 200, {}

    def account_alert(self, path, token, data):
        if not re.fullmatch(r"Bearer [A-Za-z0-9_-]{43}", token):
            return 403, {}
        digest = hashlib.sha256(token[7:].encode()).hexdigest()
        operator = next((r for r in self.state["operators"].values()
                         if hmac.compare_digest(digest, r["token"])), None)
        if operator is None:
            identity = self.device_identity(token)
            if identity is None:
                return 403, {}
            username = self.state["devices"][identity]["account"]
        else:
            username = operator["account"]
        if username == GUEST or not self.accounts.get(username, {}).get("enabled"):
            return 403, {}
        keys = self.state.setdefault("accountAlertKeys", {})
        key = keys.get(username)
        if path == "/account-alerts/key":
            if key is None:
                key = secrets.token_hex(32)
                keys[username] = key
                self.commit()
            return 200, {"key": key}
        if key is None:
            return 404, {}
        channel = hashlib.sha256(("jremote-account-alerts-v1:" + key).encode()).digest()
        status_code, resp = self.alert_queue(channel, path.endswith("/poll"), data)
        if status_code == 200 and path.endswith("/publish"):
            self.emit_push_event(username, "account_alert", eventId=str(data.get("id", ""))[:32])
        return status_code, resp

    def help_request(self, token, data):
        identity = self.device_identity(token)
        if identity is None:
            return 403, {}
        device = self.state["devices"][identity]
        account = device["account"]
        if not self.rate(("help-req", identity), 10):
            return 429, {}
        note = optional_short_label(data.get("message")) or "Solicitud de ayuda"
        self.emit_push_event(
            account,
            "help_request",
            deviceId=identity,
            deviceName=device.get("displayName", device.get("name", "Dispositivo")),
            message=note,
        )
        return 200, {"notified": True, "serverTime": int(time.time())}

    def alert(self, path, token, data):
        # The capability is independent of login and ADB. It is derived from the
        # device pairing secret with a different label than the encryption key.
        if not re.fullmatch(r"Bearer [a-f0-9]{64}", token):
            return 403, {}
        channel = hashlib.sha256(token[7:].encode()).digest()
        return self.alert_queue(channel, path == "/alerts/poll", data)

    def alert_queue(self, channel, polling, data):
        now = time.monotonic()
        for key in list(self.alerts):
            records = self.alerts[key]
            for event_id in list(records):
                if records[event_id][0] <= now:
                    del records[event_id]
            if not records:
                del self.alerts[key]
        if polling:
            return 200, {"events": [
                {"id": event_id, "box": box}
                for event_id, (_, box) in self.alerts.get(channel, {}).items()
            ]}
        event_id = data.get("id", "")
        box = data.get("box", "")
        if not isinstance(event_id, str) or not re.fullmatch(r"[a-f0-9]{32}", event_id):
            return 400, {}
        if not isinstance(box, str) or not re.fullmatch(r"[A-Za-z0-9_=-]{40,11000}", box):
            return 400, {}
        if channel not in self.alerts and len(self.alerts) >= 256:
            return 429, {}
        records = self.alerts.setdefault(channel, {})
        if len(records) >= 32 and event_id not in records:
            return 429, {}
        records.setdefault(event_id, (now + 180, box))
        return 200, {}

    def operator_identity(self, token):
        if not re.fullmatch(r"Bearer [A-Za-z0-9_-]{43}", token):
            return None
        digest = token_hash(token[7:])
        return next(((identity, rec) for identity, rec in self.state["operators"].items()
                     if hmac.compare_digest(digest, rec["token"])
                     and self.accounts.get(rec["account"], {}).get("enabled")), None)

    def authenticated(self, path, token, data, geo=None):
        matched = self.operator_identity(token)
        if matched is None:
            return 401, {}
        identity, operator = matched
        if path in ("/settings/load", "/settings/save"):
            backups = self.state.setdefault("settings", {})
            username = operator["account"]
            if path == "/settings/load":
                return 200, {"config": backups.get(username)}
            config = data.get("config")
            if not isinstance(config, dict) or len(json.dumps(config, ensure_ascii=False).encode()) > 65536:
                return 400, {}
            backups[username] = config
            self.commit()
            return 200, {}
        if path == "/profiles/load":
            return 200, {"profile": self.state.setdefault("visualProfiles", {}).get(operator["account"], {})}
        if path == "/profiles/sync":
            prof = data.get("profile")
            if not isinstance(prof, dict) or len(json.dumps(prof, ensure_ascii=False).encode()) > 32768:
                return 400, {}
            self.state.setdefault("visualProfiles", {})[operator["account"]] = prof
            self.commit()
            return 200, {"saved": True}
        if path == "/sessions/history":
            return 200, self.session_stats(operator["account"], include_ip=True)
        if path == "/sessions/retention":
            days = data.get("retentionDays")
            purge = data.get("purge") is True
            if days is not None:
                if type(days) is not int or not 1 <= days <= 3650:
                    return 400, {}
                self.state["retentionDays"] = days
            if purge:
                acct = operator["account"]
                self.state["sessionHistory"] = [
                    r for r in self.state.get("sessionHistory", [])
                    if r.get("account") != acct and r.get("operatorAccount") != acct
                ]
            else:
                self.prune_history()
            self.commit()
            return 200, {"retentionDays": int(self.state.get("retentionDays", 90)), "purged": purge}
        if path.startswith("/authorizations/") or path.startswith("/trust/") or path.startswith("/blacklist/") or path.startswith("/screenshots/") or path.startswith("/schedule/") or path.startswith("/help/requests/") or path in ("/emergency/stop", "/security/audit"):
            return self.handle_v0920_features(path, operator["account"], identity, data)
        if path.startswith("/accounts"):
            return self.manage_accounts(path, operator["account"], data)
        if path == "/devices/name":
            target = data.get("id")
            device = self.state["devices"].get(target)
            if device is not None:
                owns = device["account"] == operator["account"]
                if not owns and operator["account"] != OPERATOR:
                    return 403, {}
                if not owns and not self.can_connect(identity, operator, target):
                    return 404, {}
                device["displayName"] = display_name(data.get("name"))
                self.commit()
                return 200, {}
            op_target = self.state["operators"].get(target)
            if op_target is not None:
                if op_target["account"] != operator["account"] and operator["account"] != OPERATOR:
                    return 403, {}
                op_target["name"] = display_name(data.get("name"))
                self.commit()
                return 200, {}
            return 404, {}
        if path == "/devices/remove":
            target = data.get("id")
            if not isinstance(target, str) or not target:
                return 400, {}
            device = self.state["devices"].get(target)
            if device is not None:
                owns = device["account"] == operator["account"]
                if not owns and operator["account"] != OPERATOR:
                    return 403, {}
                removed_port = device.get("port")
                del self.state["devices"][target]
                self.presence.pop(target, None)
                self.links.pop(target, None)
                for op_id in list(self.state["operators"]):
                    rec = self.state["operators"][op_id]
                    if rec.get("port") == removed_port:
                        rec.pop("port", None)
                    if rec.get("deviceId") == target:
                        if op_id == identity:
                            rec.pop("deviceId", None)
                        else:
                            del self.state["operators"][op_id]
                atomic(self.presence_path, json.dumps(self.presence))
                self.commit()
                return 200, {}
            op_target = self.state["operators"].get(target)
            if op_target is not None:
                if op_target["account"] != operator["account"] and operator["account"] != OPERATOR:
                    return 403, {}
                if target == identity:
                    return 409, {}
                del self.state["operators"][target]
                self.commit()
                return 200, {}
            return 404, {}
        if path == "/devices":
            return 200, {"devices": self.list_devices(operator["account"], identity),
                         "items": self.inventory(operator["account"], operator_id=identity)}
        if path == "/disconnect":
            port = operator.pop("port", None)
            conn_id = operator.pop("connection", None)
            if port is not None or conn_id is not None:
                for dev_id, dev in self.state["devices"].items():
                    sess = dev.get("activeSession")
                    if isinstance(sess, dict) and (
                        (conn_id and sess.get("sessionId") == conn_id)
                        or (port is not None and dev.get("port") == port and sess.get("operatorId") == identity)
                    ):
                        self.close_session_history(sess.get("sessionId", ""), reason="operator_disconnect", outcome="completed")
                        sess["revoked"] = True
                        sess["expiresAt"] = 0
                        self.emit_push_event(dev["account"], "session_revoked", deviceId=dev_id, sessionId=sess.get("sessionId", ""))
                self.commit()
            return 200, {"disconnected": True}
        target = data.get("id")
        device_pre = self.state["devices"].get(target)
        if device_pre and self.is_blacklisted(device_pre["account"], target_user=operator["account"], target_device=operator.get("deviceId"), operator_id=identity):
            self.record_rejected_attempt(target, identity, operator, "blacklisted", geo)
            self.record_security_audit(device_pre["account"], "blocked_connect", operatorAccount=operator["account"], operatorId=identity)
            self.commit()
            return 403, {"error": "blacklisted"}
        if not self.can_connect(identity, operator, target):
            self.record_rejected_attempt(target, identity, operator, "unauthorized_or_not_found", geo)
            self.commit()
            return 404, {}
        grant = self.grant(identity, operator, target)
        if grant and self.state["devices"][target]["account"] != operator["account"] and data.get("websocket") is not True:
            self.record_rejected_attempt(target, identity, operator, "websocket_required", geo)
            self.commit()
            return 400, {}
        if grant and grant.get("password"):
            password = data.get("password", "")
            if not self.rate(("pair-password", identity, target), 2):
                return 429, {}
            if not isinstance(password, str) or not 12 <= len(password) <= 128 or not hmac.compare_digest(
                password_hash(password, grant["salt"]), grant["password"]
            ):
                self.record_rejected_attempt(target, identity, operator, "invalid_access_password", geo)
                self.commit()
                return 403, {}
        device = self.state["devices"][target]
        now = int(time.time())
        same_account = device["account"] == operator["account"]
        auth_rule = self.find_active_authorization(device["account"], operator["account"], target, identity)
        # If explicit authorization rules exist for this pair (and no same-account override without rule), validate and consume server-side.
        if auth_rule is not None:
            ok_rule, rule_reason = self.evaluate_authorization_rule(auth_rule, now)
            if not ok_rule:
                self.record_rejected_attempt(target, identity, operator, rule_reason, geo)
                self.commit()
                return 403, {"error": rule_reason}
            # Reconnect within 45s of same operator/device does NOT consume a new session use.
            prev_sess = device.get("activeSession")
            is_reconnect = (
                isinstance(prev_sess, dict)
                and not prev_sess.get("revoked")
                and prev_sess.get("operatorId") == identity
                and now - int(prev_sess.get("issuedAt", 0)) <= 45
            )
            if not is_reconnect:
                auth_rule["usedSessions"] = int(auth_rule.get("usedSessions", 0)) + 1
            auth_rule["lastUsedAt"] = now
            if auth_rule.get("maxSessions") is not None and int(auth_rule["usedSessions"]) >= int(auth_rule["maxSessions"]):
                # Current session is allowed to run, mark remaining uses exhausted after this session starts.
                auth_rule["remainingSessions"] = 0
            else:
                ms = auth_rule.get("maxSessions")
                auth_rule["remainingSessions"] = None if ms is None else max(0, int(ms) - int(auth_rule["usedSessions"]))
        is_temp_grant = bool(grant and not same_account and grant.get("expires", 0) > 0)
        privacy_mode = data.get("privacyMode", "normal")
        if privacy_mode not in ("normal", "incognito", "enhanced"):
            privacy_mode = "normal"
        ephemeral_pub = data.get("ephemeralPubKey", "")
        if not isinstance(ephemeral_pub, str) or len(ephemeral_pub) > 128:
            ephemeral_pub = ""
        if auth_rule is not None:
            semantic_caps = self.active_capabilities_for_rule(auth_rule, now)
            scope = self.wire_scope(semantic_caps)
            rule_exp = int(auth_rule.get("expiresAt") or 0)
            expires_at = min(rule_exp, now + 3600) if rule_exp > now else (now + 3600)
        else:
            scope = ["screen_control"] if is_temp_grant else ["screen_control", "app_management"]
            semantic_caps = list(scope)
            expires_at = min(grant["expires"], now + 900) if is_temp_grant else now + 3600
        session_id = secrets.token_hex(16)
        ephemeral_alias = f"eph-{secrets.token_hex(6)}" if privacy_mode == "enhanced" else ""
        device["activeSession"] = {
            "sessionId": session_id,
            "operatorId": identity,
            "operatorName": ephemeral_alias or operator.get("name", operator["account"]),
            "account": operator["account"],
            "scope": scope,
            "privacyMode": privacy_mode,
            "ephemeralPubKey": ephemeral_pub,
            "authorizationId": auth_rule.get("id", "") if auth_rule else "",
            "issuedAt": now,
            "expiresAt": expires_at,
            "revoked": False,
        }
        operator["port"] = device["port"]
        operator["wssOnly"] = bool(grant and not same_account) or (auth_rule is not None and not same_account)
        operator["connection"] = session_id
        linked_request = auth_rule.get("requestId", "") if auth_rule else ""
        if linked_request:
            self.mark_request_in_progress(linked_request, session_id, now)
        if privacy_mode == "incognito":
            self.record_security_audit(device["account"], "incognito_session_started", deviceId=target, sessionId=session_id)
        else:
            self.record_session_start(session_id, target, identity, operator, device, scope, geo if privacy_mode != "enhanced" else {}, data)
        self.commit()
        return 200, {
            **self.settings(device["port"]),
            "sessionId": session_id,
            "expiresAt": expires_at,
            "scope": scope,
            "capabilities": semantic_caps,
            "privacyMode": privacy_mode,
            "ephemeralAlias": ephemeral_alias,
            # Honest flag: the relay only RECEIVED a client key. No session-level E2EE is negotiated
            # for the scrcpy/ADB tunnel in this version (it is protected by TLS/WSS only).
            "ephemeralKeyReceived": bool(ephemeral_pub),
            "sessionE2ee": False,
            "serverTime": now,
            "geo": {} if privacy_mode == "enhanced" else (geo or {}),
        }

    def device_session(self, token):
        identity = self.device_identity(token)
        if identity is None:
            return 403, {}
        now = int(time.time())
        session = self.state["devices"][identity].get("activeSession")
        if (
            not isinstance(session, dict)
            or session.get("revoked")
            or int(session.get("expiresAt", 0)) <= now
        ):
            return 200, {"active": False, "deviceId": identity, "protocolVersion": 2, "serverTime": now}
        op = self.state["operators"].get(session.get("operatorId"))
        if not op or op.get("connection") != session.get("sessionId") or not self.accounts.get(op["account"], {}).get("enabled"):
            return 200, {"active": False, "deviceId": identity, "protocolVersion": 2, "serverTime": now}
        return 200, {"active": True, "deviceId": identity, "protocolVersion": 2, "session": session, "serverTime": now}

    def health(self):
        return 200, {
            "ok": True,
            "version": RELAY_VERSION,
            "schemaVersion": self.state.get("schemaVersion", 3),
            "sessionGrants": True,
            "updatesChannel": True,
            "pushSignaling": True,
            "serverTime": int(time.time()),
        }

    def updates_manifest(self):
        configured = os.environ.get("JREMOTE_UPDATES_MANIFEST")
        manifest_path = Path(configured) if configured else (self.directory / "updates" / "latest.json")
        if not manifest_path.is_file():
            return 404, {"available": False, "reason": "no_manifest_published"}
        try:
            data = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return 503, {"available": False, "reason": "invalid_manifest"}
        if not isinstance(data, dict):
            return 503, {"available": False, "reason": "invalid_manifest"}
        version = data.get("version", "")
        version_code = data.get("versionCode")
        sha256 = str(data.get("sha256", "")).lower()
        apk_url = data.get("apkUrl", "")
        cert_sha256 = str(data.get("certSha256", "")).lower()
        expires_at = data.get("expiresAt")
        if expires_at is not None:
            try:
                exp_ts = int(expires_at)
                if exp_ts <= int(time.time()):
                    return 503, {"available": False, "reason": "manifest_expired"}
            except (TypeError, ValueError):
                return 503, {"available": False, "reason": "invalid_manifest_expiry"}
        if (
            not isinstance(version, str) or not APP_VERSION.fullmatch(version)
            or type(version_code) is not int or version_code <= 0
            or not SHA256_HEX.fullmatch(sha256)
            or not isinstance(apk_url, str) or not apk_url.startswith("https://")
            or cert_sha256 != PERMANENT_CERT_SHA256
        ):
            return 503, {"available": False, "reason": "manifest_validation_failed"}
        return 200, data

    def updates_keys(self):
        keys_path = self.directory / "updates" / "keys.json"
        if not keys_path.is_file():
            return 404, {"available": False}
        try:
            data = json.loads(keys_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return 503, {"available": False}
        return (200, data) if isinstance(data, dict) else (503, {"available": False})

    def security_reputation(self):
        rep_path = self.directory / "security" / "reputation.json"
        if not rep_path.is_file():
            return 404, {"available": False}
        try:
            data = json.loads(rep_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return 503, {"available": False}
        return (200, data) if isinstance(data, dict) else (503, {"available": False})

    def revoke_device_sessions(self, identity):
        device = self.state["devices"].get(identity)
        if device is None:
            return
        session = device.get("activeSession")
        if isinstance(session, dict):
            self.close_session_history(session.get("sessionId", ""), reason="device_revoked", outcome="completed")
            session["revoked"] = True
            session["expiresAt"] = 0
            self.emit_push_event(device["account"], "session_revoked", deviceId=identity, sessionId=session.get("sessionId", ""))
        port = device.get("port")
        for op in self.state["operators"].values():
            if op.get("port") == port:
                op.pop("port", None)
                op.pop("connection", None)
        self.commit()

    def device_revoke_sessions(self, token):
        identity = self.device_identity(token)
        if identity is None:
            return 403, {}
        self.revoke_device_sessions(identity)
        return 200, {"revoked": True}

    def execute_emergency_stop(self, owner_account, actor_id):
        now = int(time.time())
        terminated_sessions = 0
        revoked_auths = 0
        invalidated_codes = 0
        # 1. Terminate active sessions & revoke pair links for all devices of this account
        for dev_id, dev in self.state["devices"].items():
            if dev.get("account") != owner_account:
                continue
            sess = dev.get("activeSession")
            if isinstance(sess, dict) and not sess.get("revoked"):
                self.close_session_history(sess.get("sessionId", ""), reason="emergency_stop", outcome="completed")
                sess["revoked"] = True
                sess["expiresAt"] = 0
                terminated_sessions += 1
            if dev_id in self.links:
                revoked_auths += len(self.links.pop(dev_id, {}))
            port = dev.get("port")
            for op in self.state["operators"].values():
                if op.get("port") == port:
                    op.pop("port", None)
                    op.pop("connection", None)
        # 2. Revoke all active authorization rules for this account
        revoked_auths += self.revoke_matching_authorizations(owner_account, reason="emergency_stop")
        # 3. Invalidate all temporary pairing codes belonging to devices of this account
        acct_devs = {d_id for d_id, d in self.state["devices"].items() if d.get("account") == owner_account}
        before_codes = len(self.pairings)
        self.pairings = {c: item for c, item in self.pairings.items() if item.get("device") not in acct_devs}
        invalidated_codes = before_codes - len(self.pairings)
        # 4. Emit push event & record minimal security audit
        self.emit_push_event(owner_account, "emergency_stop", actor=actor_id, terminatedSessions=terminated_sessions)
        self.record_security_audit(
            owner_account, "emergency_stop", actor=actor_id,
            terminatedSessions=terminated_sessions, revokedAuthorizations=revoked_auths,
            invalidatedCodes=invalidated_codes,
        )
        self.commit()
        return {
            "stopped": True,
            "terminatedSessions": terminated_sessions,
            "revokedAuthorizations": revoked_auths,
            "invalidatedCodes": invalidated_codes,
            "serverTime": now,
        }

    def device_emergency_stop(self, token):
        identity = self.device_identity(token)
        if identity is None:
            return 403, {}
        owner = self.state["devices"][identity]["account"]
        return 200, self.execute_emergency_stop(owner, identity)

    def handle_v0920_features(self, path, account, operator_id, data):
        now = int(time.time())
        if path == "/emergency/stop":
            return 200, self.execute_emergency_stop(account, operator_id)
        if path == "/security/audit":
            rows = [r for r in self.state.get("securityAudit", []) if r.get("account") == account]
            return 200, {"events": rows[-200:], "serverTime": now}

        # --- §1 Advanced Authorizations ---
        if path == "/authorizations/list":
            rules = self.state.setdefault("authorizations", {}).get(account, [])
            for r in rules:
                if r.get("status") == "active":
                    self.evaluate_authorization_rule(r, now)
            return 200, {"authorizations": rules, "serverTime": now}
        if path == "/authorizations/grant":
            target_user = str(data.get("targetUser", "")).strip()
            target_device = str(data.get("targetDeviceId", "")).strip()
            if not target_user and not target_device:
                return 400, {"error": "target_required"}
            if self.is_blacklisted(account, target_user=target_user or None, target_device=target_device or None):
                return 403, {"error": "target_blacklisted"}
            max_sessions = data.get("maxSessions")
            if max_sessions is not None and (type(max_sessions) is not int or max_sessions < 1 or max_sessions > 10000):
                return 400, {"error": "invalid_max_sessions"}
            expires_at = data.get("expiresAt")
            if expires_at is None:
                hours = data.get("durationHours")
                days = data.get("durationDays")
                if hours is not None and isinstance(hours, (int, float)) and hours > 0:
                    expires_at = now + int(hours * 3600)
                elif days is not None and isinstance(days, (int, float)) and days > 0:
                    expires_at = now + int(days * 86400)
            elif type(expires_at) is not int or expires_at <= now:
                return 400, {"error": "invalid_expires_at"}
            allowed_days = data.get("allowedDays")
            if allowed_days is not None:
                if not isinstance(allowed_days, list) or not all(type(d) is int and 1 <= d <= 7 for d in allowed_days):
                    return 400, {"error": "invalid_allowed_days"}
            w_start = data.get("windowStartMinute")
            w_end = data.get("windowEndMinute")
            if (w_start is not None) != (w_end is not None):
                return 400, {"error": "invalid_window"}
            if w_start is not None and (type(w_start) is not int or type(w_end) is not int or not (0 <= w_start <= 1439 and 0 <= w_end <= 1439)):
                return 400, {"error": "invalid_window"}
            caps = data.get("capabilities")
            valid_caps = {"view_only", "view_control", "screen_control", "app_admin", "app_management", "communication", "file_transfer", "temp_assist", "custom"}
            if not isinstance(caps, list) or not caps or not all(isinstance(c, str) and c in valid_caps for c in caps):
                caps = ["view_only"]
            rule = {
                "id": f"auth-{secrets.token_hex(8)}",
                "owner": account,
                "targetUser": target_user,
                "targetDeviceId": target_device,
                "grantedAt": now,
                "expiresAt": int(expires_at) if expires_at is not None else None,
                "maxSessions": max_sessions,
                "usedSessions": 0,
                "remainingSessions": max_sessions,
                "allowedDays": allowed_days or [],
                "windowStartMinute": w_start,
                "windowEndMinute": w_end,
                "tzOffsetMinutes": int(data.get("tzOffsetMinutes", 0)) if isinstance(data.get("tzOffsetMinutes", 0), int) else 0,
                "capabilities": list(dict.fromkeys(caps)),
                "status": "active",
                "lastUsedAt": 0,
                "note": str(data.get("note", ""))[:160],
            }
            rules = self.state.setdefault("authorizations", {}).setdefault(account, [])
            rules.append(rule)
            if len(rules) > 200:
                del rules[:-200]
            self.record_security_audit(account, "authorization_granted", authId=rule["id"], targetUser=target_user, targetDeviceId=target_device)
            self.commit()
            return 200, {"authorization": rule, "serverTime": now}
        if path in ("/authorizations/modify", "/authorizations/renew", "/authorizations/revoke", "/authorizations/elevate"):
            auth_id = str(data.get("id", ""))
            rules = self.state.setdefault("authorizations", {}).get(account, [])
            rule = next((r for r in rules if r.get("id") == auth_id), None)
            if rule is None:
                return 404, {}
            if path == "/authorizations/revoke":
                rule["status"] = "revoked"
                rule["revokeReason"] = str(data.get("reason", "manual"))[:120]
                rule.pop("tempElevation", None)
                # Terminate any active session tied to this authorization
                for dev_id, dev in self.state["devices"].items():
                    sess = dev.get("activeSession")
                    if isinstance(sess, dict) and (sess.get("authorizationId") == auth_id or (dev["account"] == account and rule.get("targetUser") and sess.get("account") == rule.get("targetUser"))):
                        self.revoke_device_sessions(dev_id)
                self.record_security_audit(account, "authorization_revoked", authId=auth_id)
            elif path == "/authorizations/renew":
                add_sessions = int(data.get("addSessions", 0)) if isinstance(data.get("addSessions", 0), int) else 0
                add_hours = int(data.get("addHours", 0)) if isinstance(data.get("addHours", 0), int) else 0
                if add_sessions > 0 and rule.get("maxSessions") is not None:
                    rule["maxSessions"] = int(rule["maxSessions"]) + add_sessions
                    rule["remainingSessions"] = max(0, int(rule["maxSessions"]) - int(rule.get("usedSessions", 0)))
                if add_hours > 0:
                    base = max(now, int(rule.get("expiresAt") or now))
                    rule["expiresAt"] = base + add_hours * 3600
                rule["status"] = "active"
                self.record_security_audit(account, "authorization_renewed", authId=auth_id)
            elif path == "/authorizations/modify":
                if "capabilities" in data and isinstance(data["capabilities"], list) and data["capabilities"]:
                    rule["capabilities"] = [str(c)[:32] for c in data["capabilities"][:10]]
                if "maxSessions" in data:
                    rule["maxSessions"] = data["maxSessions"]
                if "expiresAt" in data:
                    rule["expiresAt"] = data["expiresAt"]
                if "allowedDays" in data and isinstance(data["allowedDays"], list):
                    rule["allowedDays"] = data["allowedDays"]
                if "windowStartMinute" in data and "windowEndMinute" in data:
                    rule["windowStartMinute"] = data["windowStartMinute"]
                    rule["windowEndMinute"] = data["windowEndMinute"]
                self.record_security_audit(account, "authorization_modified", authId=auth_id)
            elif path == "/authorizations/elevate":
                extra_caps = data.get("capabilities")
                duration_sec = int(data.get("durationSeconds", 300)) if isinstance(data.get("durationSeconds", 300), int) else 300
                duration_sec = max(30, min(1800, duration_sec))
                if not isinstance(extra_caps, list) or not extra_caps:
                    return 400, {}
                rule["tempElevation"] = {
                    "capabilities": [str(c)[:32] for c in extra_caps[:6]],
                    "grantedAt": now,
                    "expiresAt": now + duration_sec,
                }
                self.record_security_audit(account, "authorization_elevated", authId=auth_id, durationSeconds=duration_sec)
            self.commit()
            return 200, {"authorization": rule, "serverTime": now}
        if path == "/authorizations/revoke-all":
            count = self.revoke_matching_authorizations(account, reason="revoke_all")
            for dev_id, dev in self.state["devices"].items():
                if dev.get("account") == account:
                    self.links.pop(dev_id, None)
                    self.revoke_device_sessions(dev_id)
            self.record_security_audit(account, "authorizations_revoked_all", count=count)
            self.commit()
            return 200, {"revokedCount": count, "serverTime": now}
        if path == "/authorizations/forget":
            target_user = str(data.get("targetUser", "")).strip() or None
            target_device = str(data.get("targetDeviceId", "")).strip() or None
            if not target_user and not target_device:
                return 400, {}
            self.revoke_matching_authorizations(account, target_user=target_user, target_device=target_device, reason="forgotten")
            rules = self.state.setdefault("authorizations", {}).get(account, [])
            self.state["authorizations"][account] = [
                r for r in rules
                if not ((target_user and r.get("targetUser") == target_user) or (target_device and r.get("targetDeviceId") == target_device))
            ]
            tl = self.state.setdefault("trustLists", {}).setdefault(account, {"trustedUsers": [], "trustedDevices": []})
            if target_user and target_user in tl["trustedUsers"]:
                tl["trustedUsers"].remove(target_user)
            if target_device and target_device in tl["trustedDevices"]:
                tl["trustedDevices"].remove(target_device)
            self.record_security_audit(account, "entity_forgotten", targetUser=target_user or "", targetDeviceId=target_device or "")
            self.commit()
            return 200, {"forgotten": True, "serverTime": now}

        # --- §2 Trust Lists & Blacklists ---
        if path == "/trust/list":
            tl = self.state.setdefault("trustLists", {}).setdefault(account, {"trustedUsers": [], "trustedDevices": []})
            return 200, {**tl, "serverTime": now}
        if path == "/trust/update":
            tl = self.state.setdefault("trustLists", {}).setdefault(account, {"trustedUsers": [], "trustedDevices": []})
            action = data.get("action", "add")
            t_type = data.get("targetType", "user")
            t_id = str(data.get("targetId", "")).strip()
            if action not in ("add", "remove") or t_type not in ("user", "device") or not t_id:
                return 400, {}
            bucket = tl["trustedUsers"] if t_type == "user" else tl["trustedDevices"]
            if action == "add" and t_id not in bucket:
                bucket.append(t_id)
            elif action == "remove" and t_id in bucket:
                bucket.remove(t_id)
            self.commit()
            return 200, {**tl, "serverTime": now}
        if path == "/blacklist/list":
            self.is_blacklisted(account)  # trigger lazy expiry cleanup
            entries = self.state.setdefault("blacklists", {}).get(account, [])
            return 200, {"blacklist": entries, "serverTime": now}
        if path == "/blacklist/block":
            t_type = data.get("targetType", "device")
            t_id = str(data.get("targetId", "")).strip()
            if t_type not in ("user", "device", "request") or not t_id:
                return 400, {}
            expires_at = data.get("expiresAt")
            if expires_at is None:
                dur_h = data.get("durationHours")
                if dur_h is not None and isinstance(dur_h, (int, float)) and dur_h > 0:
                    expires_at = now + int(dur_h * 3600)
            reason = str(data.get("reason", ""))[:160]
            entry = {
                "id": f"blk-{secrets.token_hex(6)}",
                "targetType": t_type,
                "targetId": t_id,
                "createdAt": now,
                "expiresAt": int(expires_at) if expires_at is not None else None,
                "reason": reason,
            }
            entries = self.state.setdefault("blacklists", {}).setdefault(account, [])
            entries[:] = [e for e in entries if not (e.get("targetType") == t_type and e.get("targetId") == t_id)]
            entries.append(entry)
            # Remove from trust list
            tl = self.state.setdefault("trustLists", {}).setdefault(account, {"trustedUsers": [], "trustedDevices": []})
            if t_type == "user" and t_id in tl["trustedUsers"]:
                tl["trustedUsers"].remove(t_id)
            if t_type == "device" and t_id in tl["trustedDevices"]:
                tl["trustedDevices"].remove(t_id)
            # Immediately revoke authorizations, pair links, and active sessions
            revoked = self.revoke_matching_authorizations(
                account,
                target_user=t_id if t_type == "user" else None,
                target_device=t_id if t_type == "device" else None,
                reason="blacklisted",
            )
            for dev_id, dev in self.state["devices"].items():
                if dev.get("account") != account:
                    continue
                links = self.links.get(dev_id, {})
                for op_id in list(links):
                    item = links[op_id]
                    if (t_type == "user" and item.get("account") == t_id) or (t_type == "device" and op_id == t_id):
                        del links[op_id]
                sess = dev.get("activeSession")
                if isinstance(sess, dict) and (
                    (t_type == "user" and sess.get("account") == t_id)
                    or (t_type == "device" and sess.get("operatorId") == t_id)
                ):
                    self.revoke_device_sessions(dev_id)
            self.emit_push_event(account, "blacklist_updated", targetType=t_type, targetId=t_id)
            self.record_security_audit(account, "entity_blocked", targetType=t_type, targetId=t_id, revokedAuthorizations=revoked)
            self.commit()
            return 200, {"blocked": entry, "revokedAuthorizations": revoked, "serverTime": now}
        if path == "/blacklist/unblock":
            t_id = str(data.get("targetId", "")).strip()
            blk_id = str(data.get("id", "")).strip()
            entries = self.state.setdefault("blacklists", {}).get(account, [])
            before = len(entries)
            entries[:] = [e for e in entries if not ((blk_id and e.get("id") == blk_id) or (t_id and e.get("targetId") == t_id))]
            self.record_security_audit(account, "entity_unblocked", targetId=t_id or blk_id)
            self.commit()
            return 200, {"removed": before - len(entries), "serverTime": now}

        # --- §6 Screenshot Exchange Center ---
        if path.startswith("/screenshots/"):
            shots = self.state.setdefault("screenshots", {}).setdefault(account, [])
            shots[:] = [s for s in shots if s.get("expiresAt") is None or int(s["expiresAt"]) > now]
            if path == "/screenshots/list":
                meta = [{k: v for k, v in s.items() if k != "payload"} for s in shots]
                return 200, {"screenshots": meta, "serverTime": now}
            if path == "/screenshots/request":
                target_dev = str(data.get("targetDeviceId", "")).strip()
                expiry = str(data.get("expiryPolicy", "1h"))
                if expiry not in ("after_view", "1h", "1d", "7d", "manual"):
                    expiry = "1h"
                ttl_map = {"after_view": 86400, "1h": 3600, "1d": 86400, "7d": 7 * 86400, "manual": None}
                ttl = ttl_map[expiry]
                shot = {
                    "id": f"shot-{secrets.token_hex(8)}",
                    "fromOperator": operator_id,
                    "targetDeviceId": target_dev,
                    "status": "pending",
                    "expiryPolicy": expiry,
                    "createdAt": now,
                    "expiresAt": (now + ttl) if ttl is not None else None,
                    "encrypted": bool(data.get("encrypted", False)),
                    "payload": "",
                }
                shots.append(shot)
                self.emit_push_event(account, "screenshot_requested", screenshotId=shot["id"], targetDeviceId=target_dev)
                self.commit()
                return 200, {"screenshot": {k: v for k, v in shot.items() if k != "payload"}, "serverTime": now}
            if path == "/screenshots/respond":
                sid = str(data.get("id", ""))
                approved = bool(data.get("approved", False))
                shot = next((s for s in shots if s.get("id") == sid), None)
                if shot is None:
                    return 404, {}
                shot["status"] = "approved" if approved else "declined"
                if approved and isinstance(data.get("payload"), str):
                    shot["payload"] = data["payload"][:180000]
                    shot["encrypted"] = bool(data.get("encrypted", shot.get("encrypted", False)))
                self.commit()
                return 200, {"status": shot["status"], "serverTime": now}
            if path == "/screenshots/view":
                sid = str(data.get("id", ""))
                shot = next((s for s in shots if s.get("id") == sid), None)
                if shot is None:
                    return 404, {}
                result = dict(shot)
                if shot.get("expiryPolicy") == "after_view":
                    shots.remove(shot)
                    self.commit()
                return 200, {"screenshot": result, "deletedAfterView": shot.get("expiryPolicy") == "after_view", "serverTime": now}
            if path == "/screenshots/delete":
                sid = str(data.get("id", ""))
                before = len(shots)
                shots[:] = [s for s in shots if s.get("id") != sid]
                self.commit()
                return 200, {"deleted": before - len(shots), "serverTime": now}

        # --- §8 Assistance Schedule (Agenda) ---
        if path.startswith("/schedule/"):
            items = self.state.setdefault("schedules", {}).setdefault(account, [])
            if path == "/schedule/list":
                return 200, {"schedules": items, "serverTime": now}
            if path == "/schedule/create":
                scheduled_at = data.get("scheduledAt")
                if type(scheduled_at) is not int or scheduled_at <= 0:
                    return 400, {}
                entry = {
                    "id": f"sch-{secrets.token_hex(6)}",
                    "deviceId": str(data.get("deviceId", ""))[:64],
                    "contact": str(data.get("contact", ""))[:80],
                    "scheduledAt": scheduled_at,
                    "reminderMinutes": int(data.get("reminderMinutes", 15)) if isinstance(data.get("reminderMinutes", 15), int) else 15,
                    "notes": str(data.get("notes", ""))[:300],
                    "status": "pending",
                    "autoStart": False,
                    "createdAt": now,
                }
                items.append(entry)
                self.commit()
                return 200, {"schedule": entry, "serverTime": now}
            sid = str(data.get("id", ""))
            entry = next((s for s in items if s.get("id") == sid), None)
            if entry is None:
                return 404, {}
            if path == "/schedule/confirm":
                entry["status"] = "confirmed"
            elif path == "/schedule/cancel":
                entry["status"] = "cancelled"
            elif path == "/schedule/update":
                if isinstance(data.get("scheduledAt"), int) and data["scheduledAt"] > 0:
                    entry["scheduledAt"] = data["scheduledAt"]
                if isinstance(data.get("notes"), str):
                    entry["notes"] = data["notes"][:300]
                if isinstance(data.get("status"), str) and data["status"] in ("pending", "confirmed", "completed", "cancelled"):
                    entry["status"] = data["status"]
            self.commit()
            return 200, {"schedule": entry, "serverTime": now}

        # --- §P1 One-Tap Assistance (Asistencia a un toque) ---
        if path.startswith("/help/requests/"):
            return self.handle_one_tap_help(path, account, operator_id, data)

        return 404, {}

    @staticmethod
    def wire_scope(caps):
        """Translate semantic authorization capabilities into the wire scope the assisted device enforces."""
        chosen = set(caps or [])
        scope = []
        if chosen & {"view_control", "screen_control", "app_admin", "app_management", "temp_assist"}:
            scope.append("screen_control")
        if chosen & {"app_admin", "app_management"}:
            scope.append("app_management")
        return scope or ["screen_view"]

    def mark_request_in_progress(self, request_id, session_id, now):
        for r in self.state.setdefault("helpRequests", []):
            if r.get("id") == request_id and r.get("status") not in ("cancelled", "expired", "resolved"):
                r["status"] = "in_progress"
                r["sessionId"] = session_id
                r["updatedAt"] = now
                for acct in {r.get("fromAccount"), r.get("targetAccount")}:
                    self.emit_push_event(acct, "help_request_updated", requestId=request_id, status="in_progress")

    def end_request_access(self, entry, reason):
        """Revoke the authorization (and any live session) that a help request created."""
        auth_id = entry.get("authorizationId", "")
        owner = entry.get("fromAccount", "")
        rules = self.state.setdefault("authorizations", {}).get(owner, [])
        for rule in rules:
            if rule.get("id") == auth_id and rule.get("status") == "active":
                rule["status"] = "revoked"
                rule["revokeReason"] = reason
                rule.pop("tempElevation", None)
        for dev_id, dev in self.state["devices"].items():
            sess = dev.get("activeSession")
            if dev.get("account") == owner and isinstance(sess, dict) and auth_id and sess.get("authorizationId") == auth_id:
                self.revoke_device_sessions(dev_id)
        entry["authorized"] = False

    def dual_auth(self, path, token, data):
        """Operator OR device bearer token -> account-scoped help/files handlers (works with a locked UI)."""
        matched = self.operator_identity(token)
        if matched is not None:
            actor, op = matched
            account = op["account"]
        else:
            actor = self.device_identity(token)
            if actor is None:
                return 403, {}
            account = self.state["devices"][actor]["account"]
        if path.startswith("/files/"):
            return self.handle_files(path, account, actor, data)
        return self.handle_one_tap_help(path, account, actor, data)

    FILE_MAX_BYTES = 25 * 1024 * 1024
    FILE_CHUNK_MAX = 262144 + 16

    def files_dir(self):
        folder = self.directory / "files"
        folder.mkdir(mode=0o700, exist_ok=True)
        return folder

    def drop_blob(self, entry):
        try:
            (self.files_dir() / (entry["id"] + ".bin")).unlink()
        except OSError:
            pass

    def handle_files(self, path, account, actor_id, data):
        """Store-and-forward transfer of CLIENT-ENCRYPTED chunks. The relay never holds the key."""
        now = int(time.time())
        transfers = self.state.setdefault("fileTransferList", [])
        for t in transfers:
            if t.get("status") not in ("completed", "rejected", "cancelled", "expired", "integrity_failed") and now >= int(t.get("expiresAt", 0)):
                t["status"] = "expired"
                self.drop_blob(t)
        if len(transfers) > 300:
            for t in transfers[:-300]:
                self.drop_blob(t)
            del transfers[:-300]
        if path == "/files/list":
            rows = [t for t in transfers if account in (t.get("fromAccount"), t.get("targetAccount"))]
            return 200, {"transfers": rows[-100:], "self": account, "serverTime": now}
        if path == "/files/offer":
            target = str(data.get("targetAccount", "")).strip()
            if target not in self.accounts or not self.accounts[target].get("enabled"):
                return 404, {"error": "target_unavailable"}
            if self.is_blacklisted(target, target_user=account, operator_id=actor_id):
                self.record_security_audit(target, "blocked_file_offer", fromAccount=account)
                self.commit()
                return 403, {"error": "blacklisted"}
            name = os.path.basename(str(data.get("fileName", "")).replace("\\", "/")).strip()[:180]
            size = data.get("fileSize")
            sha = str(data.get("sha256", "")).lower()
            sender_pub = data.get("senderPub", "")
            chunk = data.get("chunkSize", 131072)
            if (not name or type(size) is not int or not 1 <= size <= self.FILE_MAX_BYTES
                    or not SHA256_HEX.fullmatch(sha) or not isinstance(sender_pub, str)
                    or not 40 <= len(sender_pub) <= 128 or type(chunk) is not int or not 1024 <= chunk <= 262144):
                return 400, {}
            if sum(1 for t in transfers if t.get("fromAccount") == account and t.get("status") in ("pending_acceptance", "accepted", "uploading")) >= 10:
                return 429, {"error": "too_many_pending"}
            if not self.rate(("file-offer", actor_id), 2):
                return 429, {"error": "rate_limited"}
            full, rest = divmod(size, chunk)
            cipher_total = full * (chunk + 16) + ((rest + 16) if rest else 0)
            ttl = data.get("ttlSeconds", 86400)
            ttl = max(600, min(7 * 86400, ttl)) if type(ttl) is int else 86400
            entry = {
                "id": f"ft-{secrets.token_hex(8)}", "fromAccount": account, "targetAccount": target,
                "fileName": name, "fileSize": size, "sha256": sha, "chunkSize": chunk,
                "cipherTotal": cipher_total, "senderPub": sender_pub, "recipientPub": "",
                "uploaded": 0, "noOverwrite": True, "status": "pending_acceptance",
                "createdAt": now, "updatedAt": now, "expiresAt": now + ttl,
            }
            transfers.append(entry)
            self.emit_push_event(target, "file_offered", transferId=entry["id"], fileName=name, fileSize=size)
            self.commit()
            return 200, {"transfer": entry, "self": account, "serverTime": now}
        entry = next((t for t in transfers if t.get("id") == str(data.get("id", "")) and account in (t.get("fromAccount"), t.get("targetAccount"))), None)
        if entry is None:
            return 404, {}
        is_sender = entry["fromAccount"] == account
        other = entry["targetAccount"] if is_sender else entry["fromAccount"]
        if path == "/files/respond":
            if is_sender or entry["status"] != "pending_acceptance":
                return 403 if is_sender else 409, {}
            if data.get("accepted") is True:
                pub = data.get("recipientPub", "")
                if not isinstance(pub, str) or not 40 <= len(pub) <= 128:
                    return 400, {}
                entry["recipientPub"] = pub
                entry["status"] = "accepted"
            else:
                entry["status"] = "rejected"
            entry["updatedAt"] = now
            self.emit_push_event(other, "file_updated", transferId=entry["id"], status=entry["status"])
            self.commit()
            return 200, {"transfer": entry, "self": account, "serverTime": now}
        if path == "/files/upload":
            if not is_sender:
                return 403, {}
            if entry["status"] not in ("accepted", "uploading"):
                return 409, {"error": "not_accepted"}
            offset = data.get("offset")
            try:
                blob = base64.b64decode(str(data.get("data", "")), validate=True)
            except (ValueError, TypeError):
                return 400, {}
            if type(offset) is not int or not 1 <= len(blob) <= self.FILE_CHUNK_MAX:
                return 400, {}
            if offset != entry["uploaded"]:
                return 409, {"error": "offset_mismatch", "received": entry["uploaded"]}
            if entry["uploaded"] + len(blob) > entry["cipherTotal"]:
                return 400, {}
            with open(self.files_dir() / (entry["id"] + ".bin"), "ab") as handle:
                handle.write(blob)
            entry["uploaded"] += len(blob)
            before = entry["status"]
            entry["status"] = "uploaded" if entry["uploaded"] == entry["cipherTotal"] else "uploading"
            entry["updatedAt"] = now
            if entry["status"] != before:
                self.emit_push_event(other, "file_updated", transferId=entry["id"], status=entry["status"])
            self.commit()
            return 200, {"received": entry["uploaded"], "status": entry["status"], "serverTime": now}
        if path == "/files/download":
            if is_sender:
                return 403, {}
            offset, length = data.get("offset"), data.get("length")
            if (entry["status"] not in ("accepted", "uploading", "uploaded") or type(offset) is not int
                    or type(length) is not int or not 1 <= length <= self.FILE_CHUNK_MAX or offset < 0
                    or offset + length > entry["uploaded"]):
                return 409, {"error": "range_unavailable", "available": entry["uploaded"]}
            with open(self.files_dir() / (entry["id"] + ".bin"), "rb") as handle:
                handle.seek(offset)
                blob = handle.read(length)
            return 200, {"data": base64.b64encode(blob).decode(), "serverTime": now}
        if path == "/files/complete":
            if is_sender or entry["status"] not in ("uploaded", "uploading", "accepted"):
                return 403 if is_sender else 409, {}
            entry["status"] = "completed" if data.get("verified") is True else "integrity_failed"
            entry["updatedAt"] = now
            self.drop_blob(entry)
            self.emit_push_event(other, "file_updated", transferId=entry["id"], status=entry["status"])
            self.commit()
            return 200, {"transfer": entry, "serverTime": now}
        if path == "/files/cancel":
            if entry["status"] in ("completed", "rejected", "cancelled", "expired", "integrity_failed"):
                return 409, {}
            entry["status"] = "cancelled"
            entry["updatedAt"] = now
            self.drop_blob(entry)
            self.emit_push_event(other, "file_updated", transferId=entry["id"], status="cancelled")
            self.commit()
            return 200, {"transfer": entry, "serverTime": now}
        return 404, {}

    def handle_one_tap_help(self, path, account, actor_id, data):
        now = int(time.time())
        reqs = self.state.setdefault("helpRequests", [])
        # Auto-expire overdue pending/sent/received/read requests
        for r in reqs:
            exp = r.get("expiresAt")
            if exp is not None and int(exp) > 0 and now >= int(exp) and r.get("status") in ("sent", "received", "read"):
                r["status"] = "expired"
                r["updatedAt"] = now

        if path == "/help/requests/create":
            target_account = str(data.get("targetAccount", "")).strip() or account
            if target_account not in self.accounts or not self.accounts[target_account].get("enabled"):
                return 404, {"error": "target_unavailable"}
            # Respect server-enforced blacklists
            if self.is_blacklisted(target_account, target_user=account, target_device=data.get("deviceId") or actor_id, operator_id=actor_id):
                self.record_security_audit(target_account, "blocked_help_request", fromAccount=account, actorId=actor_id)
                self.commit()
                return 403, {"error": "blacklisted"}
            # Idempotent deduplication by clientRequestId (prevents duplicate offline retries)
            client_req_id = str(data.get("clientRequestId", "")).strip()[:64]
            if client_req_id:
                existing = next(
                    (r for r in reqs if r.get("fromAccount") == account and r.get("clientRequestId") == client_req_id),
                    None,
                )
                if existing is not None:
                    return 200, {"request": existing, "deduplicated": True, "self": account, "serverTime": now}
            # Anti-abuse rate limit (max 1 creation per 3s per actor, bypassable only for deduplicated retries above)
            if not self.rate(("help-req", actor_id), 3):
                return 429, {"error": "rate_limited"}
            priority = str(data.get("priority", "when_possible"))
            if priority not in ("urgent", "important", "when_possible", "no_rush", "schedule"):
                priority = "when_possible"
            problem = str(data.get("problemCode", "other"))[:64]
            message = str(data.get("message", ""))[:500]
            device_id = str(data.get("deviceId", actor_id))[:64]
            device_name = str(data.get("deviceName", ""))[:80]
            ttl_sec = int(data.get("ttlSeconds", 86400)) if isinstance(data.get("ttlSeconds", 86400), int) else 86400
            ttl_sec = max(300, min(7 * 86400, ttl_sec))
            attachments = data.get("attachments")
            clean_att = []
            if isinstance(attachments, list):
                for att in attachments[:5]:
                    if isinstance(att, dict):
                        clean_att.append({
                            "kind": str(att.get("kind", "file"))[:24],
                            "name": os.path.basename(str(att.get("name", "adjunto")))[:120],
                            "size": int(att.get("size", 0)) if isinstance(att.get("size", 0), int) else 0,
                            "sha256": str(att.get("sha256", ""))[:64],
                            "expiresAt": int(att.get("expiresAt", now + ttl_sec)) if isinstance(att.get("expiresAt", now + ttl_sec), int) else (now + ttl_sec),
                            "encrypted": bool(att.get("encrypted", True)),
                        })
            tech_info = data.get("techInfo") if isinstance(data.get("techInfo"), dict) and data.get("techInfoAuthorized") is True else {}
            entry = {
                "id": f"hr-{secrets.token_hex(8)}",
                "clientRequestId": client_req_id,
                "fromAccount": account,
                "fromActorId": actor_id,
                "fromName": str(data.get("fromName", self.accounts.get(account, {}).get("name", account)))[:80],
                "targetAccount": target_account,
                "deviceId": device_id,
                "deviceName": device_name,
                "priority": priority,
                "problemCode": problem,
                "message": message,
                "attachments": clean_att,
                "techInfo": tech_info,
                "status": "sent",  # Strictly SENT until recipient explicitly acknowledges receipt
                "grantsRemoteAccess": False,  # Urgent request NEVER grants remote access automatically
                "authorized": False,
                "authorizationId": "",
                "replies": [],
                "scheduleId": "",
                "createdAt": now,
                "updatedAt": now,
                "expiresAt": now + ttl_sec,
            }
            reqs.append(entry)
            if len(reqs) > 500:
                del reqs[:-500]
            self.emit_push_event(
                target_account,
                "one_tap_help_request",
                requestId=entry["id"],
                fromName=entry["fromName"],
                priority=priority,
                problemCode=problem,
                deviceId=device_id,
            )
            self.record_security_audit(account, "one_tap_help_created", requestId=entry["id"], priority=priority, targetAccount=target_account)
            self.commit()
            return 200, {"request": entry, "deduplicated": False, "self": account, "serverTime": now}

        if path == "/help/requests/list":
            role_filter = str(data.get("direction", "all"))  # sent, received, all
            since = data.get("since", 0) if type(data.get("since", 0)) is int else 0
            prio_filter = str(data.get("priority", ""))
            status_filter = str(data.get("status", ""))
            visible = [
                r for r in reqs
                if (
                    (role_filter in ("all", "sent") and r.get("fromAccount") == account)
                    or (role_filter in ("all", "received") and r.get("targetAccount") == account)
                )
                and (not prio_filter or r.get("priority") == prio_filter)
                and (not status_filter or r.get("status") == status_filter)
                and int(r.get("updatedAt", 0)) >= since
            ]
            return 200, {"requests": visible[-150:], "self": account, "serverTime": now}

        req_id = str(data.get("id", ""))
        entry = next(
            (r for r in reqs if r.get("id") == req_id and (r.get("fromAccount") == account or r.get("targetAccount") == account)),
            None,
        )
        if entry is None:
            return 404, {}

        if path == "/help/requests/authorize":
            # Only the REQUESTER (owner of the assisted device) can grant access; never implied by priority.
            if entry.get("fromAccount") != account:
                return 403, {}
            device = self.state["devices"].get(entry.get("deviceId"))
            if not device or device.get("account") != account:
                return 403, {"error": "device_not_owned"}
            if entry.get("status") in ("cancelled", "expired", "resolved"):
                return 409, {"error": "request_closed"}
            responder = entry["targetAccount"]
            if self.is_blacklisted(account, target_user=responder):
                return 403, {"error": "blacklisted"}
            minutes = data.get("minutes", 120)
            minutes = max(10, min(1440, minutes)) if type(minutes) is int else 120
            max_sessions = data.get("maxSessions", 3)
            max_sessions = max(1, min(10, max_sessions)) if type(max_sessions) is int else 3
            wanted = data.get("capabilities")
            allowed_caps = ("view_only", "view_control", "app_admin")
            caps = [c for c in wanted if c in allowed_caps] if isinstance(wanted, list) else []
            caps = caps or ["view_control"]
            self.end_request_access(entry, "superseded")
            rule = {
                "id": f"auth-{secrets.token_hex(8)}", "owner": account, "requestId": entry["id"],
                "targetUser": responder, "targetDeviceId": entry["deviceId"], "grantedAt": now,
                "expiresAt": now + minutes * 60, "maxSessions": max_sessions, "usedSessions": 0,
                "remainingSessions": max_sessions, "allowedDays": [], "windowStartMinute": None,
                "windowEndMinute": None, "tzOffsetMinutes": 0, "capabilities": caps,
                "status": "active", "lastUsedAt": 0, "note": f"Solicitud {entry['id']}",
            }
            self.state.setdefault("authorizations", {}).setdefault(account, []).append(rule)
            entry["authorized"] = True
            entry["authorizationId"] = rule["id"]
            entry["updatedAt"] = now
            self.record_security_audit(account, "help_access_authorized", requestId=entry["id"], targetUser=responder, minutes=minutes)
            self.emit_push_event(responder, "help_request_updated", requestId=req_id, status=entry["status"], authorized=True)
            self.commit()
            return 200, {"request": entry, "authorization": rule, "self": account, "serverTime": now}

        if path == "/help/requests/revoke-access":
            if entry.get("fromAccount") != account:
                return 403, {}
            self.end_request_access(entry, "owner_revoked")
            entry["updatedAt"] = now
            self.record_security_audit(account, "help_access_revoked", requestId=entry["id"])
            self.emit_push_event(entry["targetAccount"], "help_request_updated", requestId=req_id, status=entry["status"], authorized=False)
            self.commit()
            return 200, {"request": entry, "self": account, "serverTime": now}

        if path == "/help/requests/ack":
            if entry.get("targetAccount") != account:
                return 403, {}
            ack_state = str(data.get("state", "received"))
            if ack_state not in ("received", "read"):
                return 400, {}
            order = {"sent": 1, "received": 2, "read": 3}
            if order.get(ack_state, 0) > order.get(entry.get("status", ""), 0):
                entry["status"] = ack_state
                entry["updatedAt"] = now
                self.emit_push_event(entry["fromAccount"], "help_request_updated", requestId=req_id, status=ack_state)
                self.commit()
            return 200, {"request": entry, "serverTime": now}

        if path == "/help/requests/reply":
            text = str(data.get("text", "")).strip()[:400]
            kind = str(data.get("kind", "text"))
            if kind not in ("text", "quick_reply", "voice"):
                kind = "text"
            new_status = str(data.get("status", ""))
            valid_statuses = ("accepted", "scheduled", "in_progress", "resolved")
            if text:
                entry.setdefault("replies", []).append({
                    "id": f"rep-{secrets.token_hex(6)}",
                    "fromAccount": account,
                    "kind": kind,
                    "text": text,
                    "ts": now,
                })
            if new_status in valid_statuses:
                entry["status"] = new_status
                if new_status == "resolved":
                    self.end_request_access(entry, "request_resolved")
            # Optional direct conversion into an Assistance Schedule appointment (never auto-starts!)
            sched_at = data.get("scheduledAt")
            if isinstance(sched_at, int) and sched_at > 0:
                sch_entry = {
                    "id": f"sch-{secrets.token_hex(6)}",
                    "deviceId": entry.get("deviceId", ""),
                    "contact": entry.get("fromName", ""),
                    "scheduledAt": sched_at,
                    "reminderMinutes": int(data.get("reminderMinutes", 15)) if isinstance(data.get("reminderMinutes", 15), int) else 15,
                    "notes": f"Desde solicitud {req_id}: {entry.get('message', '')}"[:300],
                    "status": "pending",
                    "autoStart": False,
                    "createdAt": now,
                }
                self.state.setdefault("schedules", {}).setdefault(account, []).append(sch_entry)
                entry["scheduleId"] = sch_entry["id"]
                entry["status"] = "scheduled"
            entry["updatedAt"] = now
            other = entry["fromAccount"] if account == entry["targetAccount"] else entry["targetAccount"]
            self.emit_push_event(other, "help_request_updated", requestId=req_id, status=entry["status"], hasReply=bool(text))
            self.commit()
            return 200, {"request": entry, "serverTime": now}

        if path == "/help/requests/update":
            if entry.get("fromAccount") != account:
                return 403, {}
            if data.get("cancel") is True:
                entry["status"] = "cancelled"
                self.end_request_access(entry, "request_cancelled")
            if isinstance(data.get("priority"), str) and data["priority"] in ("urgent", "important", "when_possible", "no_rush", "schedule"):
                entry["priority"] = data["priority"]
            if isinstance(data.get("appendMessage"), str) and data["appendMessage"].strip():
                extra = data["appendMessage"].strip()[:300]
                entry["message"] = (entry.get("message", "") + "\n" + extra).strip()[:800]
            entry["updatedAt"] = now
            self.emit_push_event(entry["targetAccount"], "help_request_updated", requestId=req_id, status=entry["status"], priority=entry["priority"])
            self.commit()
            return 200, {"request": entry, "serverTime": now}

        return 404, {}


    def manage_accounts(self, path, principal, data):
        if principal != OPERATOR:
            return 403, {}
        if path == "/accounts":
            return 200, {"accounts": [
                {"username": name, "name": record.get("name", name), "role": record["role"],
                 "enabled": record["enabled"], "admin": name == OPERATOR}
                for name, record in sorted(self.accounts.items()) if name != GUEST
            ]}
        username = data.get("username")
        if not isinstance(username, str) or not USER_NAME.fullmatch(username) or username == GUEST:
            return 400, {}
        record = self.accounts.get(username)
        if path == "/accounts/name":
            if record is None:
                return 404, {}
            record["name"] = display_name(data.get("name"))
        elif path == "/accounts/both":
            if record is None:
                return 404, {}
            record["role"] = BOTH
        elif path == "/accounts/status":
            enabled = data.get("enabled")
            if record is None or type(enabled) is not bool or username == OPERATOR:
                return 400, {}
            record["enabled"] = enabled
            if not enabled:
                self.revoke(username)
        else:
            password = data.get("password")
            if not isinstance(password, str) or not 12 <= len(password) <= 256:
                return 400, {}
            if path == "/accounts/create":
                role = data.get("role")
                if role not in (OPERATOR, DEVICE, BOTH):
                    return 400, {}
                if record is not None or len(self.accounts) >= 1000:
                    return 409, {}
                record = {"role": role, "enabled": True, "name": display_name(data.get("name", username))}
                self.accounts[username] = record
            elif path == "/accounts/password":
                if record is None:
                    return 404, {}
                if "email" in record:
                    return 403, {}
                self.revoke(username)
            else:
                return 404, {}
            salt = secrets.token_bytes(16)
            record["salt"] = salt.hex()
            record["digest"] = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, PASSWORD_ROUNDS).hex()
            self.failures.pop(username, None)
        self.commit()
        return 200, {}

    def revoke(self, username):
        self.state.get("accountAlertKeys", {}).pop(username, None)
        for device_id, links in list(self.links.items()):
            if self.state["devices"].get(device_id, {}).get("account") == username:
                del self.links[device_id]
            else:
                self.links[device_id] = {key: item for key, item in links.items() if item["account"] != username}
        operators = self.state["operators"]
        for key in [key for key, rec in operators.items() if rec["account"] == username]:
            del operators[key]
        ports = set()
        for record in self.state["devices"].values():
            sess = record.get("activeSession")
            if isinstance(sess, dict) and (record["account"] == username or sess.get("account") == username):
                sess["revoked"] = True
                sess["expiresAt"] = 0
            if record["account"] == username:
                record["authorized"] = False
                ports.add(record["port"])
        for operator in operators.values():
            if operator.get("port") in ports:
                operator.pop("port", None)
                operator.pop("connection", None)


def mail_transport():
    sender = os.environ.get("JREMOTE_SMTP_FROM")
    if sender and not EMAIL.fullmatch(sender.lower()):
        return None
    host = os.environ.get("JREMOTE_SMTP_HOST")
    if host and sender:
        return "smtp"
    credential_dir = os.environ.get("CREDENTIALS_DIRECTORY")
    if credential_dir and (Path(credential_dir) / "cloudflare-email.token").is_file():
        return "cloudflare"
    if os.environ.get("JREMOTE_MAIL_LOCAL") == "1":
        return "local"
    return None


def send_verification(email, code):
    transport = mail_transport()
    if transport is None:
        raise ValueError("mail transport unavailable")
    sender = os.environ.get("JREMOTE_SMTP_FROM") or "registro@jolufasoft.com"
    message = EmailMessage()
    message["Subject"] = "Tu código de JolufaSoft Remote"
    message["From"] = sender
    message["To"] = email
    message.set_content(f"Tu código es {code}. Se usa una sola vez y vence en 10 minutos.")

    if transport == "local":
        # This connection terminates in the same host's configured mail relay.
        with smtplib.SMTP("127.0.0.1", 25, timeout=7) as client:
            client.send_message(message)
        return
    if transport == "cloudflare":
        host, port, user = "smtp.mx.cloudflare.net", 465, "api_token"
        password = (Path(os.environ["CREDENTIALS_DIRECTORY"]) / "cloudflare-email.token").read_text().strip()
        if not password:
            raise ValueError("mail credential is empty")
    else:
        host = os.environ["JREMOTE_SMTP_HOST"]
        port = int(os.environ.get("JREMOTE_SMTP_PORT", "587"))
        user = os.environ.get("JREMOTE_SMTP_USER")
        password = os.environ.get("JREMOTE_SMTP_PASSWORD")
        if port not in (465, 587):
            raise ValueError("invalid SMTP submission port")

    context = ssl.create_default_context()
    client = (smtplib.SMTP_SSL(host, port, timeout=7, context=context)
              if port == 465 else smtplib.SMTP(host, port, timeout=7))
    with client:
        if port != 465:
            client.starttls(context=context)
        if user:
            client.login(user, password or "")
        client.send_message(message)

class Handler(BaseHTTPRequestHandler):
    timeout = 5

    def _send_json(self, status, payload):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("?", 1)[0].removeprefix("/jremote")
        with self.server.state_lock:
            if path == "/health":
                status, payload = self.server.relay.health()
            elif path == "/geo":
                geo = extract_geo(self.headers, self.client_address[0])
                status, payload = 200, {**geo, "serverTime": int(time.time())}
            elif path == "/updates/latest.json":
                status, payload = self.server.relay.updates_manifest()
            elif path == "/updates/keys.json":
                status, payload = self.server.relay.updates_keys()
            elif path == "/security/reputation.json":
                status, payload = self.server.relay.security_reputation()
            else:
                status, payload = 404, {}
        self._send_json(status, payload)

    def do_POST(self):
        path = self.path.removeprefix("/jremote")
        payload = {}
        status = 400
        try:
            size = int(self.headers.get("Content-Length", 0))
            limit = 400000 if path == "/files/upload" else 262144 if path == "/screenshots/respond" else (
                131072 if path in ("/settings/save", "/profiles/sync") else (
                    12000 if path in ("/alerts/publish", "/account-alerts/publish") else 8192
                )
            )
            mail = None
            token = self.headers.get("Authorization", "")
            address = self.client_address[0]
            geo = extract_geo(self.headers, address)
            if 0 < size <= limit:
                data = json.loads(self.rfile.read(size))
                if isinstance(data, dict):
                    with self.server.state_lock:
                        if path == "/login":
                            status, payload = self.server.relay.login(data)
                        elif path == "/email/start":
                            status, payload, mail = self.server.relay.prepare_email(data, address)
                        elif path == "/email/verify":
                            status, payload = self.server.relay.email_verify(data)
                        elif path == "/guest/enroll":
                            status, payload = self.server.relay.guest_enroll(data, address)
                        elif path in ("/pair/new", "/pair/claim", "/pair/check", "/pair/approve", "/pair/revoke"):
                            status, payload = self.server.relay.pairing(path, token, data, address)
                        elif path == "/devices/inventory":
                            status, payload = self.server.relay.device_inventory(self.headers.get("Authorization", ""))
                        elif path == "/devices/heartbeat":
                            status, payload = self.server.relay.heartbeat(self.headers.get("Authorization", ""), data, geo)
                        elif path == "/devices/session":
                            status, payload = self.server.relay.device_session(self.headers.get("Authorization", ""))
                        elif path == "/devices/revoke-sessions":
                            status, payload = self.server.relay.device_revoke_sessions(self.headers.get("Authorization", ""))
                        elif path == "/devices/emergency-stop":
                            status, payload = self.server.relay.device_emergency_stop(self.headers.get("Authorization", ""))
                        elif path == "/help/request":
                            status, payload = self.server.relay.help_request(self.headers.get("Authorization", ""), data)
                        elif path in ("/help/requests/create", "/help/requests/list", "/help/requests/ack", "/help/requests/reply",
                                      "/help/requests/update", "/help/requests/authorize", "/help/requests/revoke-access",
                                      "/files/offer", "/files/respond", "/files/list", "/files/upload", "/files/download",
                                      "/files/complete", "/files/cancel"):
                            status, payload = self.server.relay.dual_auth(path, self.headers.get("Authorization", ""), data)
                        elif path in ("/account-alerts/key", "/account-alerts/publish", "/account-alerts/poll"):
                            status, payload = self.server.relay.account_alert(
                                path, self.headers.get("Authorization", ""), data
                            )
                        elif path in ("/alerts/publish", "/alerts/poll"):
                            status, payload = self.server.relay.alert(path, self.headers.get("Authorization", ""), data)
                        elif path in (
                            "/devices", "/devices/name", "/devices/remove", "/connect", "/disconnect",
                            "/accounts", "/accounts/create", "/accounts/password", "/accounts/status",
                            "/accounts/name", "/accounts/both", "/settings/save", "/settings/load",
                            "/profiles/sync", "/profiles/load", "/sessions/history", "/sessions/retention",
                            "/emergency/stop", "/security/audit",
                            "/authorizations/grant", "/authorizations/list", "/authorizations/modify",
                            "/authorizations/renew", "/authorizations/revoke", "/authorizations/revoke-all",
                            "/authorizations/forget", "/authorizations/elevate",
                            "/trust/list", "/trust/update",
                            "/blacklist/list", "/blacklist/block", "/blacklist/unblock",
                            "/screenshots/request", "/screenshots/respond", "/screenshots/list",
                            "/screenshots/view", "/screenshots/delete",
                            "/schedule/create", "/schedule/list", "/schedule/update",
                            "/schedule/confirm", "/schedule/cancel",
                        ):
                            status, payload = self.server.relay.authenticated(
                                path, self.headers.get("Authorization", ""), data, geo
                            )
                        else:
                            status = 404
            if mail is not None:
                try:
                    send_verification(*mail)
                except (OSError, smtplib.SMTPException, ValueError):
                    with self.server.state_lock:
                        self.server.relay.challenges.pop(payload["challenge"], None)
                    status, payload = 503, {}
        except (ValueError, KeyError, TypeError, AttributeError):
            pass
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class LoginServer(ThreadingHTTPServer):
    state_lock = threading.Lock()
    slots = threading.BoundedSemaphore(32)

    def process_request(self, request, client_address):
        if self.slots.acquire(blocking=False):
            try:
                super().process_request(request, client_address)
            except BaseException:
                self.slots.release()
                raise
        else:
            self.shutdown_request(request)

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()


if __name__ == "__main__":
    import sys
    os.umask(0o077)
    config = json.loads(Path(sys.argv[1]).read_text())
    server = LoginServer(("127.0.0.1", 17666), Handler)
    server.relay = Relay(config, Path(sys.argv[2]))
    server.serve_forever()
