#!/usr/bin/env python3
"""Exercise the live HTTP handler and WSS claims against a temporary relay."""
import importlib.util
import json
import os
import struct
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch


def module(name, filename):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(filename))
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result


relay = module("relay_login", "relay-login.py")
wss = module("relay_wss", "relay-wss.py")


def key(index):
    # Real ECDSA public keys from stdlib-accessible OpenSSL are unnecessary:
    # this test checks scoped relay state and not the independent SSH server.
    def field(data):
        return struct.pack(">I", len(data)) + data
    point = b"\x04" + bytes([index]) * 64
    key_blob = field(b"ecdsa-sha2-nistp256") + field(b"nistp256") + field(point)
    return "ecdsa-sha2-nistp256 " + relay.base64.b64encode(key_blob).decode()


def credentials(device_index, controller_index, **extras):
    return {"name": "Equipo de prueba", "publicKeys": {
        relay.DEVICE: key(device_index), relay.OPERATOR: key(controller_index)
    }, "websocket": True, **extras}


class Integration(unittest.TestCase):
    def setUp(self):
        self.files = tempfile.TemporaryDirectory()
        self.addCleanup(self.files.cleanup)
        config = {
            "ssh": {"host": "test.example", "port": 2223, "fingerprint": "SHA256:" + "A" * 43},
            "users": {},
        }
        directory = Path(self.files.name)
        self.server = relay.LoginServer(("127.0.0.1", 0), relay.Handler)
        self.server.relay = relay.Relay(config, directory)
        worker = threading.Thread(target=self.server.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.mail = {}
        self.patch = patch.multiple(
            relay, send_verification=lambda address, code: self.mail.__setitem__(address, code)
        )
        self.patch.start()
        self.addCleanup(self.patch.stop)
        env = patch.dict(os.environ, {"JREMOTE_SMTP_HOST": "test.example", "JREMOTE_SMTP_FROM": "registro@test.example"})
        env.start()
        self.addCleanup(env.stop)
        wss.STATE = directory / "state.json"

    def call(self, path, data=None, token="", status=200):
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.server.server_port}/jremote/{path}",
            data=json.dumps(data or {}).encode(),
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
        )
        try:
            response = urllib.request.urlopen(request, timeout=3)
        except urllib.error.HTTPError as error:
            response = error
        with response:
            output = json.load(response)
            self.assertEqual(response.status, status, output)
            return output

    def email(self, address, device, operator):
        challenge = self.call("email/start", {"email": address})["challenge"]
        code = self.mail[address]
        failed = "00000000" if code != "00000000" else "11111111"
        self.call("email/verify", credentials(device, operator, challenge=challenge, code=failed), status=403)
        response = self.call("email/verify", credentials(device, operator, challenge=challenge, code=code))
        self.call("email/verify", credentials(device, operator, challenge=challenge, code=code), status=403)
        return response["permissions"][relay.OPERATOR]["token"]

    def test_email_code_is_one_time_and_account_settings_are_isolated(self):
        first = self.email("primero@test.example", 1, 2)
        self.server.relay.limits.clear()
        second = self.email("segundo@test.example", 3, 4)
        first_device = relay.public_key(key(1))[1]
        self.assertIn(first_device, [d["id"] for d in self.call("devices", token=first)["devices"]])
        self.assertNotIn(first_device, [d["id"] for d in self.call("devices", token=second)["devices"]])
        self.call("connect", {"id": first_device}, second, 404)
        settings = {"interval": 75}
        self.call("settings/save", {"config": settings}, first)
        self.assertIsNone(self.call("settings/load", token=second)["config"])
        self.assertEqual(self.call("settings/load", token=first)["config"], settings)
        self.server.relay.limits.clear()
        another_phone = self.email("primero@test.example", 5, 6)
        self.assertIn(first_device, [d["id"] for d in self.call("devices", token=another_phone)["devices"]])
        self.assertEqual(self.call("settings/load", token=another_phone)["config"], settings)

    def test_permanent_guest_requires_local_approval_password_and_revocation(self):
        operator = self.email("controlador@test.example", 1, 2)
        guest = self.call("guest/enroll", {"name": "Invitado", "publicKey": key(3), "websocket": True})
        identity = relay.public_key(key(3))[1]
        device_auth = guest["presenceToken"]
        self.call("account-alerts/key", token=device_auth, status=403)
        self.call("connect", {"id": identity, "websocket": True}, operator, 404)
        password = "Doce-palabras-fuertes"
        create = self.call("pair/new", {"permanent": True, "password": password}, device_auth)
        code = {"code": create["code"]}
        claimed = self.call("pair/claim", code, operator)
        self.call("connect", {"id": identity, "websocket": True}, operator, 404)
        self.call("pair/approve", {**code, "proof": "x"}, device_auth, 409)
        self.assertEqual(self.call("pair/check", code, device_auth)["proof"], claimed["proof"])
        self.call("pair/approve", {**code, "proof": claimed["proof"]}, device_auth)
        self.call("pair/check", code, device_auth, 404)
        self.call("connect", {"id": identity, "password": password}, operator, 400)
        self.call("connect", {"id": identity, "websocket": True, "password": "otra-contraseña"}, operator, 403)
        self.server.relay.limits.clear()
        self.call("connect", {"id": identity, "websocket": True, "password": password}, operator)
        headers = {"Authorization": f"Bearer {operator}", "X-Jremote-Role": "operator"}
        self.assertIsNotNone(wss.authenticated(headers))
        self.assertIn('from="127.0.0.1"', (wss.STATE.parent / relay.OPERATOR).read_text())
        self.call("pair/revoke", token=device_auth)
        self.assertIsNone(wss.authenticated(headers))
        self.call("connect", {"id": identity, "websocket": True, "password": password}, operator, 404)

    def test_migrated_default_accounts_keep_their_connection(self):
        salt = "22" * 16
        password = "contraseña-migrada-de-prueba"
        self.server.relay.accounts[relay.OPERATOR] = {
            "role": relay.OPERATOR, "name": "Operador", "enabled": True, "salt": salt,
            "digest": relay.password_hash(password, salt),
        }
        self.server.relay.accounts[relay.DEVICE] = {
            "role": relay.DEVICE, "name": "Dispositivo", "enabled": True, "salt": salt,
            "digest": relay.password_hash(password, salt),
        }
        self.call("login", {"username": relay.DEVICE, "password": password,
                            "publicKey": key(1), "name": "Android anterior", "websocket": True})
        token = self.call("login", {"username": relay.OPERATOR, "password": password,
                                   "publicKey": key(2), "name": "Operador anterior"})["token"]
        device_id = relay.public_key(key(1))[1]
        self.assertIn(device_id, [item["id"] for item in self.call("devices", token=token)["devices"]])
        self.call("connect", {"id": device_id}, token)

    def test_temporary_guest_loses_wss_access_at_expiry(self):
        operator = self.email("controlador@test.example", 1, 2)
        guest = self.call("guest/enroll", {"name": "Invitado", "publicKey": key(3), "websocket": True})
        identity = relay.public_key(key(3))[1]
        device_auth = guest["presenceToken"]
        code = self.call("pair/new", {}, device_auth)["code"]
        proof = self.call("pair/claim", {"code": code}, operator)["proof"]
        self.call("pair/approve", {"code": code, "proof": proof}, device_auth)
        self.call("connect", {"id": identity, "websocket": True}, operator)
        headers = {"Authorization": f"Bearer {operator}", "X-Jremote-Role": "operator"}
        self.assertIsNotNone(wss.authenticated(headers))
        with patch.object(wss.time, "time", return_value=time.time() + 901):
            self.assertIsNone(wss.authenticated(headers))
            self.call("connect", {"id": identity, "websocket": True}, operator, 404)

    def test_installation_id_deduplicates_devices_and_allows_account_rename_and_remove(self):
        first_token = self.email("familia@test.example", 10, 11)
        self.server.relay.limits.clear()
        challenge = self.call("email/start", {"email": "familia@test.example"})["challenge"]
        code = self.mail["familia@test.example"]
        oppo_v1 = self.call(
            "email/verify",
            credentials(
                12, 13, challenge=challenge, code=code,
                name="OPPO CPH2551", installationId="install-oppo-0001", appVersion="0.9.16-beta",
            ),
        )
        oppo_v1_id = oppo_v1["permissions"][relay.DEVICE]["deviceId"]
        self.call("devices/name", {"id": oppo_v1_id, "name": "OPPO de mamá"}, first_token)
        # Re-enroll same installation with fresh keys: must deduplicate and preserve displayName & port.
        self.server.relay.limits.clear()
        challenge2 = self.call("email/start", {"email": "familia@test.example"})["challenge"]
        code2 = self.mail["familia@test.example"]
        oppo_v2 = self.call(
            "email/verify",
            credentials(
                14, 15, challenge=challenge2, code=code2,
                name="OPPO CPH2551", installationId="install-oppo-0001", appVersion="0.9.17-beta",
            ),
        )
        oppo_v2_id = oppo_v2["permissions"][relay.DEVICE]["deviceId"]
        self.assertEqual(oppo_v1["permissions"][relay.DEVICE]["relayPort"], oppo_v2["permissions"][relay.DEVICE]["relayPort"])
        items = self.call("devices", token=first_token)["items"]
        oppo_rows = [row for row in items if row["name"] == "OPPO de mamá"]
        self.assertEqual(len(oppo_rows), 1)
        self.assertEqual(oppo_rows[0]["id"], oppo_v2_id)
        # Another account cannot rename or remove familia's device.
        self.server.relay.limits.clear()
        other_token = self.email("ajeno@test.example", 16, 17)
        self.call("devices/name", {"id": oppo_v2_id, "name": "Intruso"}, other_token, 403)
        self.call("devices/remove", {"id": oppo_v2_id}, other_token, 403)
        # Owner can remove their own device cleanly.
        self.call("devices/remove", {"id": oppo_v2_id}, first_token)
        remaining = [row["id"] for row in self.call("devices", token=first_token)["items"]]
        self.assertNotIn(oppo_v2_id, remaining)

    def test_heartbeat_reports_honest_readiness_unstable_offline_and_protected(self):
        challenge = self.call("email/start", {"email": "latido@test.example"})["challenge"]
        code = self.mail["latido@test.example"]
        enrolled = self.call(
            "email/verify",
            credentials(20, 21, challenge=challenge, code=code, name="HONOR 200", appVersion="0.9.17-beta"),
        )
        op_token = enrolled["permissions"][relay.OPERATOR]["token"]
        dev_token = enrolled["permissions"][relay.DEVICE]["presenceToken"]
        dev_id = enrolled["permissions"][relay.DEVICE]["deviceId"]
        # Honest readiness: claiming ready while adbReady=False downgrades to adb.
        self.call("devices/heartbeat", {
            "status": "ready", "version": "0.9.17-beta", "protected": True,
            "adbReady": False, "transportReady": True, "serviceRunning": True,
        }, dev_token)
        item = next(row for row in self.call("devices", token=op_token)["items"] if row["id"] == dev_id)
        self.assertEqual(item["status"], "adb")
        self.assertTrue(item["protected"])
        # Ready and protected.
        self.call("devices/heartbeat", {
            "status": "ready", "version": "0.9.17-beta", "protected": True,
            "adbReady": True, "transportReady": True, "serviceRunning": True,
        }, dev_token)
        item = next(row for row in self.call("devices", token=op_token)["items"] if row["id"] == dev_id)
        self.assertEqual(item["status"], "ready")
        # 70s later -> unstable; 100s later -> offline.
        now = time.time()
        with patch.object(relay.time, "time", return_value=now + 70):
            item = next(row for row in self.call("devices", token=op_token)["items"] if row["id"] == dev_id)
            self.assertEqual(item["status"], "unstable")
        with patch.object(relay.time, "time", return_value=now + 100):
            item = next(row for row in self.call("devices", token=op_token)["items"] if row["id"] == dev_id)
            self.assertEqual(item["status"], "offline")

    def test_inventory_hides_duplicate_legacy_operator_ghost_rows(self):
        salt = "33" * 16
        password = "contraseña-admin-prueba"
        self.server.relay.accounts[relay.OPERATOR] = {
            "role": relay.OPERATOR, "name": "Admin", "enabled": True, "salt": salt,
            "digest": relay.password_hash(password, salt),
        }
        # Simulate two legacy unlinked operator rows left in state.json
        self.server.relay.state["operators"]["ghost-1"] = {
            "key": key(30), "account": relay.OPERATOR, "token": "1" * 64,
            "name": relay.OPERATOR, "lastSeen": 100,
        }
        self.server.relay.state["operators"]["ghost-2"] = {
            "key": key(31), "account": relay.OPERATOR, "token": "2" * 64,
            "name": relay.OPERATOR, "lastSeen": 200,
        }
        res = self.call("login", credentials(32, 33, username=relay.OPERATOR, password=password, name="HONOR 200"))
        items = res["permissions"][relay.OPERATOR]["items"]
        ghost_names = [row["name"] for row in items if row["name"] == relay.OPERATOR]
        self.assertEqual(ghost_names, [])

    def test_session_grant_scope_expiration_and_revocation_are_enforced(self):
        # 1. Temporary guest link receives restricted screen_control-only scope and capped expiry.
        operator = self.email("control@test.example", 40, 41)
        guest = self.call("guest/enroll", {"name": "Invitado seguro", "publicKey": key(42), "websocket": True})
        guest_id = relay.public_key(key(42))[1]
        guest_token = guest["presenceToken"]
        self.assertFalse(self.call("devices/session", token=guest_token)["active"])
        code = self.call("pair/new", {"permanent": False}, guest_token)["code"]
        proof = self.call("pair/claim", {"code": code}, operator)["proof"]
        self.call("pair/approve", {"code": code, "proof": proof}, guest_token)
        connected = self.call("connect", {"id": guest_id, "websocket": True}, operator)
        self.assertEqual(connected["scope"], ["screen_control"])
        session_info = self.call("devices/session", token=guest_token)
        self.assertTrue(session_info["active"])
        self.assertEqual(session_info["session"]["scope"], ["screen_control"])
        headers = {"Authorization": f"Bearer {operator}", "X-Jremote-Role": "operator"}
        self.assertIsNotNone(wss.authenticated(headers))
        # Revoking from the assisted device invalidates both /devices/session and WSS immediately.
        self.call("devices/revoke-sessions", token=guest_token)
        self.assertFalse(self.call("devices/session", token=guest_token)["active"])
        self.assertIsNone(wss.authenticated(headers))

    def test_non_destructive_migration_preserves_legacy_state(self):
        with tempfile.TemporaryDirectory() as directory:
            state_dir = Path(directory)
            legacy_state = {
                "devices": {"legacy-dev": {"key": key(50), "port": 27011, "name": "Viejo OPPO", "authorized": True}},
                "operators": {"legacy-op": {"key": key(51), "token": "a" * 64, "name": "Operador"}},
            }
            (state_dir / "state.json").write_text(json.dumps(legacy_state))
            config = {"ssh": {"host": "test.example", "port": 2223, "fingerprint": "SHA256:" + "A" * 43}, "users": {}}
            migrated = relay.Relay(config, state_dir)
            self.assertEqual(migrated.state["schemaVersion"], 3)
            self.assertIn("legacy-dev", migrated.state["devices"])
            self.assertEqual(migrated.state["devices"]["legacy-dev"]["account"], relay.DEVICE)
            self.assertEqual(migrated.state["operators"]["legacy-op"]["account"], relay.OPERATOR)

    def test_health_and_updates_manifest_endpoints(self):
        base = f"http://127.0.0.1:{self.server.server_port}"
        with urllib.request.urlopen(f"{base}/jremote/health", timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            health = json.loads(resp.read())
            self.assertTrue(health["ok"])
            self.assertEqual(health["version"], relay.RELAY_VERSION)
            self.assertTrue(health["sessionGrants"])
            self.assertTrue(health["updatesChannel"])

        # Unpublished manifest returns 404
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(f"{base}/jremote/updates/latest.json", timeout=5)
        self.assertEqual(ctx.exception.code, 404)

        # Valid published manifest returns 200
        updates_dir = self.server.relay.directory / "updates"
        updates_dir.mkdir(exist_ok=True)
        manifest = {
            "version": "0.9.19-beta",
            "versionCode": 30,
            "minSdk": 26,
            "sha256": "a" * 64,
            "apkUrl": "https://remoto.jolufasoft.com/downloads/JolufaSoft-Remote-0.9.19-beta.apk",
            "certSha256": relay.PERMANENT_CERT_SHA256,
            "releaseNotes": "Versión 0.9.19-beta",
        }
        (updates_dir / "latest.json").write_text(json.dumps(manifest), encoding="utf-8")
        with urllib.request.urlopen(f"{base}/jremote/updates/latest.json", timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            served = json.loads(resp.read())
            self.assertEqual(served["version"], "0.9.19-beta")
            self.assertEqual(served["versionCode"], 30)

        # Invalid cert fingerprint in manifest is rejected (503)
        manifest["certSha256"] = "0" * 64
        (updates_dir / "latest.json").write_text(json.dumps(manifest), encoding="utf-8")
        with self.assertRaises(urllib.error.HTTPError) as ctx2:
            urllib.request.urlopen(f"{base}/jremote/updates/latest.json", timeout=5)
        self.assertEqual(ctx2.exception.code, 503)

    def test_operator_disconnect_and_heartbeat_revocation_signal(self):
        operator = self.email("disconnect@test.example", 60, 61)
        guest = self.call("guest/enroll", {"name": "Equipo prueba", "publicKey": key(62), "websocket": True})
        guest_id = relay.public_key(key(62))[1]
        guest_token = guest["presenceToken"]
        code = self.call("pair/new", {"permanent": False}, guest_token)["code"]
        proof = self.call("pair/claim", {"code": code}, operator)["proof"]
        self.call("pair/approve", {"code": code, "proof": proof}, guest_token)
        connected = self.call("connect", {"id": guest_id, "websocket": True}, operator)

        # Heartbeat confirms active session ID
        hb_active = self.call("devices/heartbeat", {"status": "session", "adbReady": True, "transportReady": True, "sessionActive": True}, guest_token)
        self.assertTrue(hb_active["sessionActive"])
        self.assertFalse(hb_active["sessionRevoked"])
        self.assertEqual(hb_active["activeSessionId"], connected["sessionId"])

        # Operator disconnect revokes activeSession immediately
        disc = self.call("disconnect", {}, operator)
        self.assertTrue(disc["disconnected"])
        sess_after = self.call("devices/session", token=guest_token)
        self.assertFalse(sess_after["active"])
        self.assertEqual(sess_after["deviceId"], guest_id)
        hb_revoked = self.call("devices/heartbeat", {"status": "ready", "adbReady": True, "transportReady": True}, guest_token)
        self.assertFalse(hb_revoked["sessionActive"])
        self.assertTrue(hb_revoked["sessionRevoked"])

    def test_account_disable_revokes_active_session_immediately(self):
        salt = "44" * 16
        admin_pw = "contraseña-admin-prueba"
        self.server.relay.accounts[relay.OPERATOR] = {
            "role": relay.OPERATOR, "name": "Admin", "enabled": True, "salt": salt,
            "digest": relay.password_hash(admin_pw, salt),
        }
        admin_login = self.call("login", credentials(70, 71, username=relay.OPERATOR, password=admin_pw, name="Admin"))
        admin_token = admin_login["permissions"][relay.OPERATOR]["token"]
        self.call("accounts/create", {"username": "hija", "password": "clave-segura-hija-123", "role": relay.BOTH, "name": "Hija"}, admin_token)
        user_login = self.call("login", credentials(72, 73, username="hija", password="clave-segura-hija-123", name="OPPO Hija"))
        op_tok = user_login["permissions"][relay.OPERATOR]["token"]
        dev_tok = user_login["permissions"][relay.DEVICE]["presenceToken"]
        dev_id = user_login["permissions"][relay.DEVICE]["deviceId"]
        self.call("connect", {"id": dev_id, "websocket": True}, op_tok)
        self.assertTrue(self.call("devices/session", token=dev_tok)["active"])
        # Disabling account must revoke activeSession immediately
        self.call("accounts/status", {"username": "hija", "enabled": False}, admin_token)
        self.assertTrue(self.server.relay.state["devices"][dev_id]["activeSession"]["revoked"])

    def test_geo_help_request_push_auth_history_and_profiles(self):
        base = f"http://127.0.0.1:{self.server.server_port}"
        # 1. GET /jremote/geo extracts approximate proxy headers (never GPS)
        req = urllib.request.Request(
            f"{base}/jremote/geo",
            headers={"CF-Connecting-IP": "198.51.100.7", "CF-IPCountry": "AR", "CF-IPCity": "Buenos Aires"},
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            geo = json.loads(resp.read())
            self.assertEqual(geo["ip"], "198.51.100.7")
            self.assertEqual(geo["country"], "AR")
            self.assertEqual(geo["city"], "Buenos Aires")
            self.assertTrue(geo["approximate"])
            self.assertEqual(geo["source"], "ip_geolocation")

        # 2. Help request emits push event and WSS events authenticator authorizes operator & device
        operator = self.email("family@test.example", 80, 81)
        dev_id = relay.public_key(key(80))[1]
        # Retrieve presence token from state (login returns it on device grant; test via operator/device session)
        dev_tok = None
        # Re-verify via login using admin account to get both tokens directly
        salt = "55" * 16
        pw = "clave-admin-geo-1234"
        self.server.relay.accounts[relay.OPERATOR] = {
            "role": relay.OPERATOR, "name": "Admin", "enabled": True, "salt": salt,
            "digest": relay.password_hash(pw, salt),
        }
        logged = self.call("login", credentials(82, 83, username=relay.OPERATOR, password=pw, name="HONOR 200"))
        op_tok = logged["permissions"][relay.OPERATOR]["token"]
        dev_tok = logged["permissions"][relay.DEVICE]["presenceToken"]
        dev_id = logged["permissions"][relay.DEVICE]["deviceId"]
        self.assertIsNotNone(wss.authenticated_events({"Authorization": f"Bearer {op_tok}", "X-Jremote-Role": "operator"}))
        self.assertIsNotNone(wss.authenticated_events({"Authorization": f"Bearer {dev_tok}", "X-Jremote-Role": "device"}))

        help_res = self.call("help/request", {"message": "Necesito ayuda"}, dev_tok)
        self.assertTrue(help_res["notified"])
        events = json.loads((self.server.relay.directory / "events.json").read_text(encoding="utf-8"))
        self.assertTrue(any(e.get("type") == "help_request" and e.get("deviceId") == dev_id for e in events))

        # 3. Session history deduplicates rapid automatic reconnects & tracks retention/purge
        self.call("connect", {"id": dev_id, "websocket": True, "clientVersion": "0.9.20-beta", "clientOs": "Android 16"}, op_tok)
        self.call("connect", {"id": dev_id, "websocket": True, "clientVersion": "0.9.20-beta", "clientOs": "Android 16"}, op_tok)
        stats = self.call("sessions/history", {}, op_tok)
        self.assertEqual(stats["totalSessions"], 1)
        self.assertEqual(stats["history"][0]["reconnectCount"], 1)
        self.call("disconnect", {}, op_tok)
        stats_after = self.call("sessions/history", {}, op_tok)
        self.assertEqual(stats_after["successfulSessions"], 1)
        self.call("sessions/retention", {"retentionDays": 30, "purge": True}, op_tok)
        self.assertEqual(self.call("sessions/history", {}, op_tok)["totalSessions"], 0)

        # 4. Visual profile sync & load
        self.call("profiles/sync", {"profile": {"theme": "high_contrast", "accent": "#1E88E5"}}, op_tok)
        loaded = self.call("profiles/load", {}, op_tok)
        self.assertEqual(loaded["profile"]["theme"], "high_contrast")

    def test_expired_update_manifest_is_rejected_and_keys_served(self):
        base = f"http://127.0.0.1:{self.server.server_port}"
        updates_dir = self.server.relay.directory / "updates"
        updates_dir.mkdir(exist_ok=True)
        expired_manifest = {
            "version": "0.9.20-beta",
            "versionCode": 31,
            "minSdk": 26,
            "sha256": "b" * 64,
            "apkUrl": "https://remoto.jolufasoft.com/downloads/JolufaSoft-Remote-0.9.20-beta.apk",
            "certSha256": relay.PERMANENT_CERT_SHA256,
            "expiresAt": int(time.time()) - 60,
        }
        (updates_dir / "latest.json").write_text(json.dumps(expired_manifest), encoding="utf-8")
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(f"{base}/jremote/updates/latest.json", timeout=5)
        self.assertEqual(ctx.exception.code, 503)
        (updates_dir / "keys.json").write_text(json.dumps({"activeKeyId": "k1", "keys": {"k1": "pub"}}), encoding="utf-8")
        with urllib.request.urlopen(f"{base}/jremote/updates/keys.json", timeout=5) as resp:
            self.assertEqual(json.loads(resp.read())["activeKeyId"], "k1")

    def test_advanced_authorizations_blacklist_privacy_screenshots_schedule_files_and_emergency(self):
        # Enroll primary account (device + operator) and create a second user account for cross-account testing
        salt = "66" * 16
        pw = "clave-admin-v0920-1234"
        self.server.relay.accounts[relay.OPERATOR] = {
            "role": relay.OPERATOR, "name": "Owner", "enabled": True, "salt": salt,
            "digest": relay.password_hash(pw, salt),
        }
        both = self.call("login", credentials(72, 71, username=relay.OPERATOR, password=pw, name="Owner"))
        owner_tok = both["permissions"][relay.OPERATOR]["token"]
        owner_dev_tok = both["permissions"][relay.DEVICE]["presenceToken"]
        owner_dev_id = both["permissions"][relay.DEVICE]["deviceId"]

        # Create a secondary user "helper01"
        self.call("accounts/create", {
            "username": "helper01",
            "password": "helper-password-1234",
            "role": "both",
            "name": "Helper One",
        }, owner_tok)
        helper_login = self.call("login", credentials(74, 73, username="helper01", password="helper-password-1234", name="Helper Phone"))
        helper_tok = helper_login["permissions"][relay.OPERATOR]["token"]

        # 1. Combined authorization: max 2 sessions, 7 days, view_only
        granted = self.call("authorizations/grant", {
            "targetUser": "helper01",
            "targetDeviceId": owner_dev_id,
            "maxSessions": 2,
            "durationDays": 7,
            "capabilities": ["view_only"],
            "note": "Combined test",
        }, owner_tok)
        auth_id = granted["authorization"]["id"]
        self.assertEqual(granted["authorization"]["maxSessions"], 2)
        self.assertEqual(granted["authorization"]["capabilities"], ["view_only"])

        # Connect #1 (uses 1 of 2); immediate reconnect within 45s does NOT consume a 2nd session
        c1 = self.call("connect", {"id": owner_dev_id, "websocket": True}, helper_tok)
        self.assertEqual(c1["scope"], ["screen_view"])
        self.assertEqual(c1["capabilities"], ["view_only"])
        self.call("connect", {"id": owner_dev_id, "websocket": True}, helper_tok)
        listed = self.call("authorizations/list", {}, owner_tok)["authorizations"]
        rule_now = next(r for r in listed if r["id"] == auth_id)
        self.assertEqual(rule_now["usedSessions"], 1)

        # Temporary elevation adds app_admin without mutating base capability permanently
        self.call("authorizations/elevate", {"id": auth_id, "capabilities": ["app_admin"], "durationSeconds": 60}, owner_tok)
        self.call("disconnect", {}, helper_tok)
        # New session after disconnect consumes 2nd & final session
        c2 = self.call("connect", {"id": owner_dev_id, "websocket": True}, helper_tok)
        self.assertEqual(c2["scope"], ["screen_control", "app_management"])
        self.assertIn("view_only", c2["capabilities"])
        self.call("disconnect", {}, helper_tok)
        # 3rd session MUST be rejected (authorization exhausted)
        self.call("connect", {"id": owner_dev_id, "websocket": True}, helper_tok, status=404)

        # Renew +1 session, then test Blacklist enforcement even across pairing code rotation
        self.call("authorizations/renew", {"id": auth_id, "addSessions": 1}, owner_tok)
        blk = self.call("blacklist/block", {"targetType": "user", "targetId": "helper01", "reason": "test block"}, owner_tok)
        self.assertGreaterEqual(blk["revokedAuthorizations"], 1)
        # Rotate pairing code on owner's device — blacklisted helper01 STILL cannot claim it!
        pair_code = self.call("pair/new", {"permanent": False}, owner_dev_tok)["code"]
        self.call("pair/claim", {"code": pair_code}, helper_tok, status=403)
        # Blacklist persists on disk across Relay reload
        reloaded = relay.Relay(self.server.relay.config, self.server.relay.directory)
        self.assertTrue(reloaded.is_blacklisted(relay.OPERATOR, target_user="helper01"))
        self.call("blacklist/unblock", {"targetId": "helper01"}, owner_tok)

        # 2. Privacy modes: incognito skips sessionHistory, enhanced returns ephemeralAlias + e2eeSupported
        self.call("sessions/retention", {"purge": True}, owner_tok)
        incog = self.call("connect", {"id": owner_dev_id, "websocket": True, "privacyMode": "incognito"}, owner_tok)
        self.assertEqual(incog["privacyMode"], "incognito")
        self.assertEqual(self.call("sessions/history", {}, owner_tok)["totalSessions"], 0)
        audit = self.call("security/audit", {}, owner_tok)["events"]
        self.assertTrue(any(e.get("type") == "incognito_session_started" for e in audit))

        enh = self.call("connect", {
            "id": owner_dev_id, "websocket": True, "privacyMode": "enhanced",
            "ephemeralPubKey": relay.base64.b64encode(b"x" * 32).decode(),
        }, owner_tok)
        self.assertTrue(enh["ephemeralAlias"].startswith("eph-"))
        self.assertTrue(enh["ephemeralKeyReceived"])
        self.assertFalse(enh["sessionE2ee"])  # honest: no session-level E2EE negotiated
        self.assertEqual(enh["geo"], {})

        # 3. Screenshot exchange with after_view auto-delete
        shot = self.call("screenshots/request", {"targetDeviceId": owner_dev_id, "expiryPolicy": "after_view"}, owner_tok)["screenshot"]
        self.call("screenshots/respond", {"id": shot["id"], "approved": True, "payload": "YWJjZA==", "encrypted": True}, owner_tok)
        viewed = self.call("screenshots/view", {"id": shot["id"]}, owner_tok)
        self.assertTrue(viewed["deletedAfterView"])
        self.assertEqual(viewed["screenshot"]["payload"], "YWJjZA==")
        self.call("screenshots/view", {"id": shot["id"]}, owner_tok, status=404)

        # 4. Schedule never auto-starts + File transfer offer requires recipient acceptance
        sch = self.call("schedule/create", {"deviceId": owner_dev_id, "contact": "Mamá", "scheduledAt": int(time.time()) + 3600}, owner_tok)["schedule"]
        self.assertFalse(sch["autoStart"])
        self.assertEqual(self.call("schedule/confirm", {"id": sch["id"]}, owner_tok)["schedule"]["status"], "confirmed")
        # 5. Emergency Stop terminates sessions, revokes authorizations, invalidates codes
        self.server.relay.limits.clear()
        self.call("pair/new", {"permanent": False}, owner_dev_tok)
        stop = self.call("emergency/stop", {}, owner_tok)
        self.assertTrue(stop["stopped"])
        self.assertGreaterEqual(stop["terminatedSessions"], 1)
        self.assertGreaterEqual(stop["invalidatedCodes"], 1)
        self.assertFalse(self.call("devices/session", {}, owner_dev_tok)["active"])

        # 6. Cross-account isolation: helper01 cannot see owner's schedules, screenshots or security audit
        self.assertEqual(self.call("schedule/list", {}, helper_tok)["schedules"], [])
        self.assertEqual(self.call("security/audit", {}, helper_tok)["events"], [])

    def test_one_tap_assistance_full_lifecycle_dedup_rate_limit_blacklist_and_schedule(self):
        salt = "77" * 16
        pw = "clave-admin-onetap-1234"
        self.server.relay.accounts[relay.OPERATOR] = {
            "role": relay.OPERATOR, "name": "Hijo", "enabled": True, "salt": salt,
            "digest": relay.password_hash(pw, salt),
        }
        son = self.call("login", credentials(90, 91, username=relay.OPERATOR, password=pw, name="HONOR Hijo"))
        son_tok = son["permissions"][relay.OPERATOR]["token"]

        self.call("accounts/create", {
            "username": "mama01", "password": "mama-password-1234", "role": "both", "name": "Mamá",
        }, son_tok)
        mom = self.call("login", credentials(92, 93, username="mama01", password="mama-password-1234", name="OPPO de mamá"))
        mom_dev_tok = mom["permissions"][relay.DEVICE]["presenceToken"]
        mom_dev_id = mom["permissions"][relay.DEVICE]["deviceId"]

        # 1. Mom sends urgent request using ONLY device token (simulating locked/protected mode!)
        payload = {
            "clientRequestId": "cid-mom-fb-001",
            "targetAccount": relay.OPERATOR,
            "priority": "urgent",
            "problemCode": "cannot_open_app",
            "message": "Hijo, no puedo abrir Facebook",
            "deviceId": mom_dev_id,
            "deviceName": "OPPO de mamá",
            "attachments": [{"kind": "screenshot", "name": "fb.png", "size": 4096, "sha256": "f" * 64, "encrypted": True}],
            "techInfoAuthorized": True,
            "techInfo": {"battery": 82, "network": "wifi"},
        }
        created = self.call("help/requests/create", payload, mom_dev_tok)
        req = created["request"]
        self.assertFalse(created["deduplicated"])
        self.assertEqual(req["status"], "sent")  # NEVER received before recipient ACK!
        self.assertFalse(req["grantsRemoteAccess"])  # Urgent NEVER auto-grants remote control!
        self.assertEqual(req["attachments"][0]["name"], "fb.png")

        # 2. Duplicate retry with same clientRequestId deduplicates cleanly (no duplicate request, no rate limit error)
        dup = self.call("help/requests/create", payload, mom_dev_tok)
        self.assertTrue(dup["deduplicated"])
        self.assertEqual(dup["request"]["id"], req["id"])

        # 3. Rapid spam with new clientRequestId is rate-limited (429)
        self.call("help/requests/create", {**payload, "clientRequestId": "cid-spam-002"}, mom_dev_tok, status=429)

        # 4. Son receives push event, ACKs receipt -> read -> quick reply -> schedules -> resolves
        events = json.loads((self.server.relay.directory / "events.json").read_text(encoding="utf-8"))
        self.assertTrue(any(e.get("type") == "one_tap_help_request" and e.get("requestId") == req["id"] for e in events))

        acked = self.call("help/requests/ack", {"id": req["id"], "state": "received"}, son_tok)["request"]
        self.assertEqual(acked["status"], "received")
        read_req = self.call("help/requests/ack", {"id": req["id"], "state": "read"}, son_tok)["request"]
        self.assertEqual(read_req["status"], "read")

        replied = self.call("help/requests/reply", {
            "id": req["id"], "kind": "quick_reply", "text": "Ya te atiendo, mamá.", "status": "accepted",
        }, son_tok)["request"]
        self.assertEqual(replied["status"], "accepted")
        self.assertEqual(replied["replies"][0]["text"], "Ya te atiendo, mamá.")

        # Convert directly into Assistance Schedule appointment (autoStart must remain False)
        sched = self.call("help/requests/reply", {
            "id": req["id"], "text": "Te ayudo en 15 min", "scheduledAt": int(time.time()) + 900,
        }, son_tok)["request"]
        self.assertEqual(sched["status"], "scheduled")
        self.assertTrue(sched["scheduleId"].startswith("sch-"))
        schedules = self.call("schedule/list", {}, son_tok)["schedules"]
        linked = next(s for s in schedules if s["id"] == sched["scheduleId"])
        self.assertFalse(linked["autoStart"])

        resolved = self.call("help/requests/reply", {"id": req["id"], "text": "Problema solucionado.", "status": "resolved"}, son_tok)["request"]
        self.assertEqual(resolved["status"], "resolved")

        # 5. Mom can edit priority, append info, and cancel a new request
        self.server.relay.limits.clear()
        req2 = self.call("help/requests/create", {
            "clientRequestId": "cid-mom-002", "targetAccount": relay.OPERATOR,
            "priority": "no_rush", "problemCode": "slow_phone", "message": "Va lento",
        }, mom_dev_tok)["request"]
        upd = self.call("help/requests/update", {"id": req2["id"], "priority": "important", "appendMessage": "Ahora se traba"}, mom_dev_tok)["request"]
        self.assertEqual(upd["priority"], "important")
        self.assertIn("Ahora se traba", upd["message"])
        cancelled = self.call("help/requests/update", {"id": req2["id"], "cancel": True}, mom_dev_tok)["request"]
        self.assertEqual(cancelled["status"], "cancelled")

        # 6. Blacklisted requester is blocked from sending help requests (403)
        self.server.relay.limits.clear()
        self.call("blacklist/block", {"targetType": "user", "targetId": "mama01", "reason": "test"}, son_tok)
        self.call("help/requests/create", {
            "clientRequestId": "cid-mom-blocked", "targetAccount": relay.OPERATOR,
            "priority": "urgent", "message": "Bloqueada",
        }, mom_dev_tok, status=403)


    def _family(self):
        salt = "88" * 16
        pw = "clave-admin-familia-1234"
        self.server.relay.accounts[relay.OPERATOR] = {
            "role": relay.OPERATOR, "name": "Hijo", "enabled": True, "salt": salt,
            "digest": relay.password_hash(pw, salt),
        }
        son = self.call("login", credentials(100, 101, username=relay.OPERATOR, password=pw, name="HONOR del hijo"))
        son_tok = son["permissions"][relay.OPERATOR]["token"]
        self.call("accounts/create", {"username": "mama01", "password": "mama-password-1234", "role": "both", "name": "Mama"}, son_tok)
        mom = self.call("login", credentials(102, 103, username="mama01", password="mama-password-1234", name="OPPO de mama"))
        return (son_tok, son["permissions"][relay.DEVICE]["presenceToken"],
                mom["permissions"][relay.DEVICE]["presenceToken"], mom["permissions"][relay.DEVICE]["deviceId"],
                mom["permissions"][relay.OPERATOR]["token"])

    def test_acceptance_mama_cannot_open_facebook_end_to_end(self):
        son_tok, _son_dev, mom_dev_tok, mom_dev_id, mom_op_tok = self._family()
        events_path = self.server.relay.directory / "events.json"

        # 1. Mama (locked UI => only her device token) asks for help. Nothing is granted by urgency.
        created = self.call("help/requests/create", {
            "clientRequestId": "cid-fb-acceptance", "targetAccount": relay.OPERATOR, "priority": "urgent",
            "problemCode": "cannot_open_app", "message": "Hijo, no puedo abrir Facebook",
            "deviceId": mom_dev_id, "deviceName": "OPPO de mama",
        }, mom_dev_tok)
        req = created["request"]
        self.assertEqual((req["status"], req["authorized"], created["self"]), ("sent", False, "mama01"))

        # 2. Son's phone is signalled and syncs; mama still sees "sent" until the son's app acknowledges.
        pushed = json.loads(events_path.read_text(encoding="utf-8"))
        self.assertTrue(any(e["type"] == "one_tap_help_request" and e["account"] == relay.OPERATOR for e in pushed))
        inbox = self.call("help/requests/list", {"direction": "received"}, son_tok)
        self.assertEqual((inbox["self"], [r["id"] for r in inbox["requests"]]), (relay.OPERATOR, [req["id"]]))
        self.assertEqual(self.call("help/requests/list", {}, mom_dev_tok)["requests"][0]["status"], "sent")
        self.call("help/requests/ack", {"id": req["id"], "state": "received"}, son_tok)
        self.call("help/requests/ack", {"id": req["id"], "state": "read"}, son_tok)
        self.assertEqual(self.call("help/requests/list", {}, mom_dev_tok)["requests"][0]["status"], "read")
        # Only the recipient may acknowledge; the requester cannot fake "received".
        self.call("help/requests/ack", {"id": req["id"], "state": "read"}, mom_dev_tok, status=403)

        # 3. Son replies quickly. Reply reaches mama; STILL no remote access: connect is refused.
        self.call("help/requests/reply", {"id": req["id"], "kind": "quick_reply", "text": "Ya te atiendo, mama.", "status": "accepted"}, son_tok)
        mom_view = self.call("help/requests/list", {}, mom_dev_tok)["requests"][0]
        self.assertEqual((mom_view["status"], mom_view["replies"][0]["text"]), ("accepted", "Ya te atiendo, mama."))
        self.call("connect", {"id": mom_dev_id, "websocket": True}, son_tok, status=404)

        # 4. A stranger (third account) cannot read, answer or authorize this request.
        self.call("accounts/create", {"username": "intruso1", "password": "intruso-password-1234", "role": "both", "name": "X"}, son_tok)
        intruder = self.call("login", credentials(104, 105, username="intruso1", password="intruso-password-1234", name="X"))
        intr_tok = intruder["permissions"][relay.OPERATOR]["token"]
        self.assertEqual(self.call("help/requests/list", {}, intr_tok)["requests"], [])
        self.call("help/requests/reply", {"id": req["id"], "text": "hola"}, intr_tok, status=404)
        # The son cannot self-authorize either: only the requester owns the assisted device.
        self.call("help/requests/authorize", {"id": req["id"]}, son_tok, status=403)

        # 5. Mama explicitly approves (device token only) -> bounded, request-linked authorization.
        approved = self.call("help/requests/authorize", {"id": req["id"], "minutes": 60, "capabilities": ["view_control"]}, mom_dev_tok)
        self.assertTrue(approved["request"]["authorized"])
        self.assertEqual(approved["authorization"]["requestId"], req["id"])

        # 6. Son connects: wire scope understood by the device bridge, WSS tunnel really authorized.
        session = self.call("connect", {"id": mom_dev_id, "websocket": True}, son_tok)
        self.assertEqual(session["scope"], ["screen_control"])
        self.assertFalse(session["sessionE2ee"])
        op_headers = {"Authorization": f"Bearer {son_tok}", "X-Jremote-Role": "operator"}
        self.assertIsNotNone(wss.authenticated(op_headers))
        in_progress = self.call("help/requests/list", {}, mom_dev_tok)["requests"][0]
        self.assertEqual((in_progress["status"], in_progress["sessionId"]), ("in_progress", session["sessionId"]))
        self.assertTrue(self.call("devices/session", {}, mom_dev_tok)["active"])

        # 7. Son marks it solved -> access is revoked immediately on both server and tunnel.
        done = self.call("help/requests/reply", {"id": req["id"], "text": "Problema solucionado.", "status": "resolved"}, son_tok)["request"]
        self.assertEqual((done["status"], done["authorized"]), ("resolved", False))
        self.assertIsNone(wss.authenticated(op_headers))
        self.assertFalse(self.call("devices/session", {}, mom_dev_tok)["active"])
        self.call("connect", {"id": mom_dev_id, "websocket": True}, son_tok, status=404)

    def test_help_authorization_view_only_cancel_revokes_and_blacklist_cuts_tunnel(self):
        son_tok, _sd, mom_dev_tok, mom_dev_id, _mom_op = self._family()
        req = self.call("help/requests/create", {"clientRequestId": "cid-vo", "targetAccount": relay.OPERATOR,
                        "priority": "no_rush", "deviceId": mom_dev_id}, mom_dev_tok)["request"]
        self.call("help/requests/authorize", {"id": req["id"], "capabilities": ["view_only"]}, mom_dev_tok)
        op_headers = {"Authorization": f"Bearer {son_tok}", "X-Jremote-Role": "operator"}
        self.assertEqual(self.call("connect", {"id": mom_dev_id, "websocket": True}, son_tok)["scope"], ["screen_view"])
        self.assertIsNotNone(wss.authenticated(op_headers))
        # Requester revokes access without closing the request.
        self.call("help/requests/revoke-access", {"id": req["id"]}, mom_dev_tok)
        self.assertIsNone(wss.authenticated(op_headers))
        self.call("connect", {"id": mom_dev_id, "websocket": True}, son_tok, status=404)
        # Re-authorize, connect, then a blacklist entry (even without revoking rules) cuts the tunnel.
        self.server.relay.limits.clear()
        self.call("help/requests/authorize", {"id": req["id"]}, mom_dev_tok)
        self.call("connect", {"id": mom_dev_id, "websocket": True}, son_tok)
        self.assertIsNotNone(wss.authenticated(op_headers))
        state = self.server.relay.state
        state["blacklists"].setdefault("mama01", []).append({"id": "b", "targetType": "user", "targetId": relay.OPERATOR, "expiresAt": None})
        self.server.relay.commit()
        self.assertIsNone(wss.authenticated(op_headers))
        # Cancel closes the request and any live access.
        state["blacklists"]["mama01"].clear()
        self.server.relay.commit()
        self.call("help/requests/update", {"id": req["id"], "cancel": True}, mom_dev_tok)
        self.assertIsNone(wss.authenticated(op_headers))

    def test_offline_outbox_retry_is_idempotent_and_since_sync_returns_only_changes(self):
        son_tok, _sd, mom_dev_tok, mom_dev_id, _mom_op = self._family()
        body = {"clientRequestId": "cid-offline-1", "targetAccount": relay.OPERATOR, "priority": "when_possible", "deviceId": mom_dev_id}
        first = self.call("help/requests/create", body, mom_dev_tok)
        replay = self.call("help/requests/create", body, mom_dev_tok)  # client retried after losing the response
        self.assertEqual((replay["deduplicated"], replay["request"]["id"]), (True, first["request"]["id"]))
        self.assertEqual(len(self.call("help/requests/list", {"direction": "received"}, son_tok)["requests"]), 1)
        cutoff = self.call("help/requests/list", {}, son_tok)["serverTime"] + 1
        self.assertEqual(self.call("help/requests/list", {"since": cutoff}, son_tok)["requests"], [])
        time.sleep(1.1)
        self.call("help/requests/ack", {"id": first["request"]["id"], "state": "received"}, son_tok)
        self.assertEqual(len(self.call("help/requests/list", {"since": cutoff - 1}, son_tok)["requests"]), 1)

    def test_e2ee_file_transfer_relay_only_sees_ciphertext_resume_integrity_and_blacklist(self):
        son_tok, _sd, mom_dev_tok, _mom_dev_id, mom_op_tok = self._family()
        chunk, plain = 4096, 10000  # 3 chunks; the relay only ever stores opaque ciphertext
        offer = self.call("files/offer", {"targetAccount": "mama01", "fileName": "../../informe.pdf", "fileSize": plain,
                          "sha256": "a" * 64, "senderPub": "A" * 44, "chunkSize": chunk}, son_tok)["transfer"]
        total = offer["cipherTotal"]
        self.assertEqual((offer["fileName"], offer["status"], offer["noOverwrite"]), ("informe.pdf", "pending_acceptance", True))
        self.assertEqual(total, 2 * (chunk + 16) + (plain - 2 * chunk + 16))
        data = bytes((i * 7) % 256 for i in range(total))
        b64 = relay.base64.b64encode
        # No bytes are accepted before the recipient accepts.
        self.call("files/upload", {"id": offer["id"], "offset": 0, "data": b64(data[:100]).decode()}, son_tok, status=409)
        # Recipient (mama, device token only) sees it and accepts with her ephemeral key.
        listing = self.call("files/list", {}, mom_dev_tok)
        self.assertEqual(listing["transfers"][0]["id"], offer["id"])
        self.call("files/respond", {"id": offer["id"], "accepted": True, "recipientPub": "B" * 44}, son_tok, status=403)
        self.call("files/respond", {"id": offer["id"], "accepted": True, "recipientPub": "B" * 44}, mom_dev_tok)
        # Chunked upload with an interruption: wrong offset is refused and reports where to resume.
        first = chunk + 16
        self.call("files/upload", {"id": offer["id"], "offset": 0, "data": b64(data[:first]).decode()}, son_tok)
        lost = self.call("files/upload", {"id": offer["id"], "offset": 999, "data": b64(data[first:first + 10]).decode()}, son_tok, status=409)
        self.assertEqual(lost["received"], first)
        self.call("files/upload", {"id": offer["id"], "offset": first, "data": b64(data[first:]).decode()}, son_tok)
        self.assertEqual(self.call("files/list", {}, son_tok)["transfers"][0]["status"], "uploaded")
        # Recipient downloads exactly what the sender uploaded; the sender cannot download.
        got = self.call("files/download", {"id": offer["id"], "offset": 0, "length": first}, mom_dev_tok)["data"]
        self.assertEqual(relay.base64.b64decode(got), data[:first])
        self.call("files/download", {"id": offer["id"], "offset": 0, "length": 16}, son_tok, status=403)
        self.assertEqual((self.server.relay.directory / "files" / (offer["id"] + ".bin")).read_bytes(), data)
        done = self.call("files/complete", {"id": offer["id"], "verified": True}, mom_dev_tok)["transfer"]
        self.assertEqual(done["status"], "completed")
        self.assertFalse((self.server.relay.directory / "files" / (offer["id"] + ".bin")).exists())
        # A failed integrity check is recorded as such and still deletes the blob.
        self.server.relay.limits.clear()
        bad = self.call("files/offer", {"targetAccount": "mama01", "fileName": "x.bin", "fileSize": 100, "sha256": "b" * 64, "senderPub": "A" * 44, "chunkSize": 4096}, son_tok)["transfer"]
        self.call("files/respond", {"id": bad["id"], "accepted": True, "recipientPub": "B" * 44}, mom_dev_tok)
        self.call("files/upload", {"id": bad["id"], "offset": 0, "data": b64(bytes(116)).decode()}, son_tok)
        self.assertEqual(self.call("files/complete", {"id": bad["id"], "verified": False}, mom_dev_tok)["transfer"]["status"], "integrity_failed")
        # Rejection and blacklist: mama blocks the son => he cannot even offer files.
        self.server.relay.limits.clear()
        self.call("blacklist/block", {"targetType": "user", "targetId": relay.OPERATOR}, mom_op_tok)
        self.call("files/offer", {"targetAccount": "mama01", "fileName": "y.bin", "fileSize": 100, "sha256": "c" * 64, "senderPub": "A" * 44}, son_tok, status=403)

class MailTransport(unittest.TestCase):
    def test_configured_smtp_reuses_sender_and_upgrades_to_tls(self):
        settings = {"JREMOTE_SMTP_HOST": "mail.example", "JREMOTE_SMTP_FROM": "robot@example.com",
                    "JREMOTE_SMTP_USER": "mailer", "JREMOTE_SMTP_PASSWORD": "test-only"}
        with patch.dict(os.environ, settings, clear=True), patch.object(relay.smtplib, "SMTP") as factory:
            client = factory.return_value
            relay.send_verification("recipient@example.com", "01234567")
            factory.assert_called_once_with("mail.example", 587, timeout=7)
            client.starttls.assert_called_once()
            client.login.assert_called_once_with("mailer", "test-only")
            message = client.send_message.call_args.args[0]
            self.assertEqual(message["From"], "robot@example.com")

    def test_cloudflare_uses_managed_credential_and_tls(self):
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "cloudflare-email.token").write_text("test-only\n")
            with patch.dict(os.environ, {"CREDENTIALS_DIRECTORY": directory}, clear=True), \
                    patch.object(relay.smtplib, "SMTP_SSL") as factory:
                client = factory.return_value
                relay.send_verification("recipient@example.com", "01234567")
                self.assertEqual(factory.call_args.args, ("smtp.mx.cloudflare.net", 465))
                client.login.assert_called_once_with("api_token", "test-only")
                message = client.send_message.call_args.args[0]
                self.assertEqual(message["From"], "registro@jolufasoft.com")
                self.assertIn("01234567", message.get_content())

    def test_local_postfix_uses_fixed_loopback_endpoint(self):
        with patch.dict(os.environ, {"JREMOTE_MAIL_LOCAL": "1"}, clear=True), \
                patch.object(relay.smtplib, "SMTP") as factory:
            relay.send_verification("recipient@example.com", "01234567")
            factory.assert_called_once_with("127.0.0.1", 25, timeout=7)

    def test_missing_transport_stops_before_sending(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(relay.mail_transport())
            with self.assertRaises(ValueError):
                relay.send_verification("recipient@example.com", "01234567")


if __name__ == "__main__":
    unittest.main(verbosity=2)
