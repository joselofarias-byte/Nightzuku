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
