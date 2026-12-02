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
RELAY_VERSION = "0.9.20-beta"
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
        self.state.setdefault("visualProfiles", {})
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
        return bool(device and device.get("authorized", True)
                    and self.accounts.get(device["account"], {}).get("enabled")
                    and (device["account"] == operator["account"]
                         or self.grant(identity, operator, target)
                         or (operator["account"] == OPERATOR and device["account"] == DEVICE)))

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
        is_temp_grant = bool(grant and not same_account and grant.get("expires", 0) > 0)
        scope = ["screen_control"] if is_temp_grant else ["screen_control", "app_management"]
        expires_at = min(grant["expires"], now + 900) if is_temp_grant else now + 3600
        session_id = secrets.token_hex(16)
        device["activeSession"] = {
            "sessionId": session_id,
            "operatorId": identity,
            "operatorName": operator.get("name", operator["account"]),
            "account": operator["account"],
            "scope": scope,
            "issuedAt": now,
            "expiresAt": expires_at,
            "revoked": False,
        }
        operator["port"] = device["port"]
        operator["wssOnly"] = bool(grant and not same_account)
        operator["connection"] = session_id
        self.record_session_start(session_id, target, identity, operator, device, scope, geo, data)
        self.commit()
        return 200, {**self.settings(device["port"]), "sessionId": session_id, "expiresAt": expires_at, "scope": scope, "geo": geo or {}}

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
            limit = 131072 if path in ("/settings/save", "/profiles/sync") else (
                12000 if path in ("/alerts/publish", "/account-alerts/publish") else 4096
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
                        elif path == "/help/request":
                            status, payload = self.server.relay.help_request(self.headers.get("Authorization", ""), data)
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
                            "/profiles/sync", "/profiles/load", "/sessions/history", "/sessions/retention"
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
