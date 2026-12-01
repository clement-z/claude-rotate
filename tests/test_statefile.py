"""Gateway and offline admin agreement on damaged or newer state."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from test_admin import Fixture

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import rotator as R


class StateFileTests(unittest.TestCase):
    def test_newer_version_refuses_startup_without_quarantine(self):
        with tempfile.TemporaryDirectory() as scratch:
            path = Path(scratch) / "state.json"
            raw = json.dumps({"version": R.STATE_VERSION + 1, "future_shape": True})
            path.write_text(raw)
            result = subprocess.run(
                [sys.executable, "-c", "import rotator"], cwd=ROOT, capture_output=True, text=True, timeout=10,
                env=dict(os.environ, CLAUDE_ROTATE_STATE=str(path)),
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("newer state version", result.stderr)
            self.assertEqual(path.read_text(), raw)
            self.assertFalse(list(path.parent.glob("state.json.corrupt-*")))

    def test_failed_quarantine_preserves_the_only_copy(self):
        with tempfile.TemporaryDirectory() as scratch:
            path = Path(scratch) / "state.json"
            path.write_text("{broken")
            with patch.object(R, "STATE_PATH", path), patch.object(R, "STATE_WRITES_BLOCKED", False, create=True), \
                    patch.object(Path, "rename", side_effect=PermissionError):
                state = R.load_state()
                self.assertEqual(state["active_account"], next(iter(R.ACCOUNTS)))
                R.write_state(state)
                self.assertEqual(path.read_text(), "{broken")

    def test_offline_status_uses_gateway_shape_validation(self):
        fixture = Fixture()
        self.addCleanup(fixture.cleanup)
        self.assertEqual(fixture.run("init").returncode, 3)
        fixture.state_dir.mkdir(parents=True)
        for raw in ("{broken", '{"accounts":{"a":{"auth_failures":[]}},"events":[]}'):
            with self.subTest(raw=raw):
                fixture.state.write_text(raw)
                status = fixture.run("status", "--json")
                self.assertEqual(status.returncode, 0, status.stderr)
                self.assertIn("quarantine", json.loads(status.stdout)["state_error"])
                self.assertEqual(fixture.state.read_text(), raw)


if __name__ == "__main__":
    unittest.main()
