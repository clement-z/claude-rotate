"""claude-rotate-admin's usage reset helpers, imported directly: EXPIRES parsing and the PIN code hash."""
import importlib.util
import os
import sys
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
spec = importlib.util.spec_from_file_location("claude_rotate_admin", ROOT / "deploy" / "claude_rotate_admin.py")
admin = importlib.util.module_from_spec(spec)
spec.loader.exec_module(admin)
import rotator as R  # noqa: E402


class LocalZone:
    def __init__(self, zone):
        self.zone = zone

    def __enter__(self):
        self.saved = os.environ.get("TZ")
        os.environ["TZ"] = self.zone
        time.tzset()

    def __exit__(self, *_):
        if self.saved is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = self.saved
        time.tzset()


def utc(*fields):
    return datetime(*fields, tzinfo=timezone.utc).timestamp()


class ExpiresTests(unittest.TestCase):
    def test_iso_with_an_offset(self):
        for text in ("2026-12-10T23:00+01:00", "2026-12-10T22:00Z", "2026-12-10 22:00:00+00:00"):
            with self.subTest(text=text):
                self.assertEqual(admin.parse_expires(text), utc(2026, 12, 10, 22, 0))

    def test_plain_time_is_the_server_local_zone(self):
        with LocalZone("Europe/Paris"):
            self.assertEqual(admin.parse_expires("2026-12-10 23:00"), utc(2026, 12, 10, 22, 0))
            self.assertEqual(admin.parse_expires("2026-07-10 23:00"), utc(2026, 7, 10, 21, 0))
            utc_text, local_text = admin.expires_text(utc(2026, 12, 10, 22, 0))
        self.assertEqual(utc_text, "2026-12-10 22:00 UTC")
        self.assertEqual(local_text, "2026-12-10 23:00 CET")

    def test_refused_forms(self):
        for text in ("2026-12-10T23:00", "tomorrow", "2026-12-10", "10/12/2026 23:00", "2026-13-10 23:00", ""):
            with self.subTest(text=text), self.assertRaises(admin.Refused):
                admin.parse_expires(text)


class PanelPinHashTests(unittest.TestCase):
    def test_the_gateway_verifies_the_admin_hash(self):
        value = admin.make_panel_pin_hash("246810")
        self.assertTrue(value.startswith("pbkdf2_sha256$600000$"))
        parsed = R.parse_panel_pin_hash(value)
        self.assertTrue(R.panel_pin_matches("246810", parsed))
        self.assertFalse(R.panel_pin_matches("246811", parsed))
        self.assertNotEqual(admin.make_panel_pin_hash("246810"), value, "each hash has its own salt")

    def test_pin_code_shape(self):
        for pin, valid in (("123456", True), ("0123456789", True), ("12345", False), ("12345a", False),
                           ("１２３４５６", False), ("123 456", False)):
            with self.subTest(pin=pin):
                self.assertIs(admin.valid_panel_pin(pin), valid)


if __name__ == "__main__":
    unittest.main()
