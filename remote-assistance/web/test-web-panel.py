#!/usr/bin/env python3
"""Unit tests for the JolufaSoft Remote web panel server."""
import importlib.util
import unittest
from pathlib import Path
from unittest.mock import patch


def load_panel():
    path = Path(__file__).with_name("server.py")
    spec = importlib.util.spec_from_file_location("jremote_web_server", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


panel = load_panel()


class WebPanelTests(unittest.TestCase):
    def test_app_action_rejects_self_package_and_invalid_names(self):
        android = panel.Android("adb", "serial-1", "OPPO")
        with self.assertRaises(panel.PanelError):
            android.app_action("com.jolufasoft.remote", "stop")
        with self.assertRaises(panel.PanelError):
            android.app_action("com.example.app;id", "stop")
        with self.assertRaises(panel.PanelError):
            android.app_action("com.example.app", "shell")

    def test_app_action_executes_exact_allowlisted_script(self):
        android = panel.Android("adb", "serial-1", "OPPO")
        with patch.object(android, "command", return_value=b"JREMOTE_APP_ACTION_OK\n") as cmd:
            result = android.app_action("com.example.demo", "stop")
            self.assertTrue(result["ok"])
            self.assertEqual(cmd.call_args.args[0], "shell")
            self.assertIn("am force-stop --user \"$u\" 'com.example.demo'", cmd.call_args.args[1])

    def test_rename_and_remove_device_call_relay(self):
        targets = panel.PanelTargets("adb", relay=("remoto.jolufasoft.com", "tok", None))
        with patch.object(panel, "relay_request") as req:
            req.side_effect = [
                {},
                {"devices": [{"id": "d1", "name": "OPPO de mamá", "status": "ready"}]},
                {},
                {"devices": []},
            ]
            status = targets.rename_device("d1", "OPPO de mamá")
            self.assertEqual(status["devices"][0]["name"], "OPPO de mamá")
            status2 = targets.remove_device("d1")
            self.assertEqual(status2["devices"], [])

    def test_disconnect_notifies_relay_session_cleanup(self):
        targets = panel.PanelTargets("adb", relay=("remoto.jolufasoft.com", "tok", None))
        targets.device_id = "d1"
        with patch.object(panel, "relay_request", return_value={"disconnected": True}) as req:
            targets.disconnect()
            req.assert_called_once_with("remoto.jolufasoft.com", "disconnect", {}, "tok")

    def test_web_panel_static_assets_support_spanish_and_english(self):
        html = (Path(__file__).parent / "static" / "index.html").read_text(encoding="utf-8")
        js = (Path(__file__).parent / "static" / "panel.js").read_text(encoding="utf-8")
        self.assertIn('id="lang-select"', html)
        self.assertIn('data-i18n="connect"', html)
        self.assertIn("applyPanelLanguage", js)
        self.assertIn("Remote control access", js)
        self.assertIn("refreshHelpRequests", js)
        self.assertIn("/api/help-reply", js)

    def test_help_requests_ack_and_quick_reply_call_relay(self):
        targets = panel.PanelTargets("adb", relay=("remoto.jolufasoft.com", "tok", None))
        with patch.object(panel, "relay_request") as req:
            req.side_effect = [
                {"requests": [{"id": "hr-1", "fromName": "Mamá", "priority": "urgent", "status": "sent"}]},
                {"request": {"id": "hr-1", "status": "received"}},
                {"request": {"id": "hr-1", "status": "accepted"}},
            ]
            listed = targets.help_requests()
            self.assertEqual(listed["requests"][0]["status"], "received")
            replied = targets.reply_help_request("hr-1", "Ya te atiendo, mamá.", "accepted")
            self.assertEqual(replied["request"]["status"], "accepted")
            self.assertEqual(req.call_args_list[1].args[1], "help/requests/ack")
            self.assertEqual(req.call_args_list[2].args[1], "help/requests/reply")


if __name__ == "__main__":
    unittest.main(verbosity=2)
