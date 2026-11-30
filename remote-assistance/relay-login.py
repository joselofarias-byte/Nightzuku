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
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

OPERATOR = "remote-operator-01"
DEVICE = "remote-device-01"
BOTH = "both"
USER_NAME = re.compile(r"[a-z][a-z0-9_.-]{2,31}")
PASSWORD_ROUNDS = 600_000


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
        self.accounts = self.state.setdefault("accounts", {})
        for username, entry in config["users"].items():
            self.accounts.setdefault(username, {**entry, "role": username, "enabled": True})
        for role, collection in ((DEVICE, "devices"), (OPERATOR, "operators")):
            for record in self.state[collection].values():
                record.setdefault("account", role)
        self.failures = {}
        self.alerts = {}
        self.presence_path = directory / "presence.json"
        self.presence = json.loads(self.presence_path.read_text()) if self.presence_path.exists() else {}
        self.last_presence_save = 0.0
        self.commit()

    def commit(self):
        atomic(self.path, json.dumps(self.state, ensure_ascii=False))
        devices = self.state["devices"]
        for role, records, rule in (
            (DEVICE, devices.values(), 'permitlisten'),
            (OPERATOR, (rec for rec in self.state["operators"].values() if rec.get("port")), 'permitopen'),
        ):
            atomic(self.directory / role, "".join(
                f'restrict,port-forwarding,{rule}="127.0.0.1:{rec["port"]}" {rec["key"]}\n'
                for rec in records if rec.get("authorized", True)
                and self.accounts.get(rec["account"], {}).get("enabled")
            ))

    def settings(self, port):
        return {**self.config["ssh"], "relayPort": port}

    def list_devices(self):
        return [
            {"id": key, "name": rec.get("displayName", rec["name"]), **self.device_status(key)}
            for key, rec in self.state["devices"].items()
            if rec.get("authorized", True) and self.accounts.get(rec["account"], {}).get("enabled")
        ]

    def inventory(self, username, operator_id=None, device_id=None):
        operators = self.state["operators"]
        devices = self.list_devices()
        if operator_id:
            device_id = operators[operator_id].get("deviceId")
        else:
            devices = [row for row in devices if self.state["devices"][row["id"]]["account"] == username]
        rows = {row["id"]: {**row, "canReceive": True, "canControl": False,
                            "thisDevice": row["id"] == device_id} for row in devices}
        for identity, record in operators.items():
            account = record["account"]
            if not self.accounts.get(account, {}).get("enabled") or username not in (OPERATOR, account):
                continue
            linked = record.get("deviceId")
            if linked in rows and self.state["devices"][linked]["account"] == account:
                rows[linked]["canControl"] = True
                rows[linked]["thisDevice"] |= identity == operator_id
                continue
            rows[identity] = {
                "id": identity, "name": record.get("name", self.accounts[account].get("name", account)),
                "canReceive": False, "canControl": True, "thisDevice": identity == operator_id,
                "status": "unknown", "lastSeen": record.get("lastSeen", 0),
            }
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
            return {"status": "unknown"}
        seen = last["lastSeen"]
        online = 0 <= int(time.time()) - seen <= 45
        return {"status": last["status"] if online else "offline",
                "lastSeen": seen, "lastStatus": last["status"], "version": last.get("version", "")}

    def heartbeat(self, token, data):
        if not re.fullmatch(r"Bearer [A-Za-z0-9_-]{43}", token):
            return 403, {}
        status = data.get("status")
        version = data.get("version", "")
        if not isinstance(version, str) or version and not re.fullmatch(r"[0-9][a-zA-Z0-9.+-]{0,31}", version):
            return 400, {}
        if status not in ("ready", "connecting", "adb", "network", "notification", "paused", "error"):
            return 400, {}
        identity = self.device_identity(token)
        if identity is None:
            return 403, {}
        previous = self.presence.get(identity, {})
        reported = version or previous.get("version", "")
        self.presence[identity] = {"status": status, "lastSeen": int(time.time()), "version": reported}
        now = time.monotonic()
        if status != previous.get("status") or reported != previous.get("version") or now - self.last_presence_save >= 60:
            atomic(self.presence_path, json.dumps(self.presence))
            self.last_presence_save = now
        return 200, {}

    def login(self, data):
        username = data.get("username")
        password = data.get("password")
        if not isinstance(username, str) or not USER_NAME.fullmatch(username):
            return 401, {}
        if not isinstance(password, str) or not 1 <= len(password) <= 256:
            return 401, {}
        entry = self.accounts.get(username)
        if entry is None or not entry["enabled"]:
            return 401, {}
        if time.monotonic() < self.failures.get(username, 0):
            return 429, {}
        digest = hashlib.pbkdf2_hmac(
            "sha256", password.encode(), bytes.fromhex(entry["salt"]), PASSWORD_ROUNDS
        )
        if not hmac.compare_digest(digest, bytes.fromhex(entry["digest"])):
            self.failures[username] = time.monotonic() + 1
            return 401, {}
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

        device_data = None
        if DEVICE in roles:
            name = display_name(data["name"])
            key, identity = keys[DEVICE]
            devices = self.state["devices"]
            if identity in devices:
                port = devices[identity]["port"]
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
            if identity not in operators and len(operators) >= 50:
                return 409, {}

        grants = {}
        if device_data is not None:
            key, identity, port, name = device_data
            device = self.state["devices"].setdefault(identity, {"key": key, "port": port})
            if device.get("account") != username:
                device.pop("displayName", None)
            device.update(name=name, account=username, authorized=True)
            response = self.settings(port)
            self.presence.pop(identity, None)
            presence_token = secrets.token_urlsafe(32)
            device["presenceToken"] = hashlib.sha256(presence_token.encode()).hexdigest()
            response["presenceToken"] = presence_token
            if data.get("websocket") is True:
                token = secrets.token_urlsafe(32)
                device["token"] = hashlib.sha256(token.encode()).hexdigest()
                response["tunnelToken"] = token
            else:
                device.pop("token", None)
            grants[DEVICE] = response
        if OPERATOR in roles:
            key, identity = keys[OPERATOR]
            token = secrets.token_urlsafe(32)
            self.state["operators"][identity] = {
                "key": key, "account": username, "token": hashlib.sha256(token.encode()).hexdigest(),
                "name": operator_name, "lastSeen": int(time.time()),
            }
            if device_data is not None:
                self.state["operators"][identity]["deviceId"] = device_data[1]
            grants[OPERATOR] = {
                "token": token, "admin": username == OPERATOR, "devices": self.list_devices(),
                "items": self.inventory(username, operator_id=identity),
            }
        self.commit()
        return 200, {"permissions": grants} if unified else grants[roles[0]]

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
        if not self.accounts.get(username, {}).get("enabled"):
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
        return self.alert_queue(channel, path.endswith("/poll"), data)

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
        if len(records) >= 16 and event_id not in records:
            return 429, {}
        records.setdefault(event_id, (now + 180, box))
        return 200, {}

    def authenticated(self, path, token, data):
        if not token.startswith("Bearer "):
            return 401, {}
        digest = hashlib.sha256(token[7:].encode()).hexdigest()
        matched = next(((identity, rec) for identity, rec in self.state["operators"].items()
                        if hmac.compare_digest(digest, rec["token"])), None)
        if matched is None:
            return 401, {}
        identity, operator = matched
        if not self.accounts.get(operator["account"], {}).get("enabled"):
            return 401, {}
        if path.startswith("/accounts"):
            return self.manage_accounts(path, operator["account"], data)
        if path == "/devices/name":
            if operator["account"] != OPERATOR:
                return 403, {}
            device = self.state["devices"].get(data.get("id"))
            if device is None:
                return 404, {}
            device["displayName"] = display_name(data.get("name"))
            self.commit()
            return 200, {}
        if path == "/devices":
            return 200, {"devices": self.list_devices(),
                         "items": self.inventory(operator["account"], operator_id=identity)}
        device = self.state["devices"].get(data.get("id"))
        if (device is None or not device.get("authorized", True)
                or not self.accounts.get(device["account"], {}).get("enabled")):
            return 404, {}
        operator["port"] = device["port"]
        self.commit()
        return 200, self.settings(device["port"])


    def manage_accounts(self, path, principal, data):
        if principal != OPERATOR:
            return 403, {}
        if path == "/accounts":
            return 200, {"accounts": [
                {"username": name, "name": record.get("name", name), "role": record["role"],
                 "enabled": record["enabled"], "admin": name == OPERATOR}
                for name, record in sorted(self.accounts.items())
            ]}
        username = data.get("username")
        if not isinstance(username, str) or not USER_NAME.fullmatch(username):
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
        operators = self.state["operators"]
        for key in [key for key, rec in operators.items() if rec["account"] == username]:
            del operators[key]
        ports = set()
        for record in self.state["devices"].values():
            if record["account"] == username:
                record["authorized"] = False
                ports.add(record["port"])
        for operator in operators.values():
            if operator.get("port") in ports:
                operator.pop("port")


class Handler(BaseHTTPRequestHandler):
    timeout = 5

    def do_POST(self):
        path = self.path.removeprefix("/jremote")
        payload = {}
        status = 400
        try:
            size = int(self.headers.get("Content-Length", 0))
            limit = 12_000 if path in ("/alerts/publish", "/account-alerts/publish") else 4096
            if 0 < size <= limit:
                data = json.loads(self.rfile.read(size))
                if isinstance(data, dict):
                    with self.server.state_lock:
                        if path == "/login":
                            status, payload = self.server.relay.login(data)
                        elif path == "/devices/inventory":
                            status, payload = self.server.relay.device_inventory(self.headers.get("Authorization", ""))
                        elif path == "/devices/heartbeat":
                            status, payload = self.server.relay.heartbeat(self.headers.get("Authorization", ""), data)
                        elif path in ("/account-alerts/key", "/account-alerts/publish", "/account-alerts/poll"):
                            status, payload = self.server.relay.account_alert(
                                path, self.headers.get("Authorization", ""), data
                            )
                        elif path in ("/alerts/publish", "/alerts/poll"):
                            status, payload = self.server.relay.alert(path, self.headers.get("Authorization", ""), data)
                        elif path in (
                            "/devices", "/devices/name", "/connect", "/accounts", "/accounts/create",
                            "/accounts/password", "/accounts/status", "/accounts/name", "/accounts/both"
                        ):
                            status, payload = self.server.relay.authenticated(
                                path, self.headers.get("Authorization", ""), data
                            )
                        else:
                            status = 404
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
