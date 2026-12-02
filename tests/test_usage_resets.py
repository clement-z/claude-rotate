"""Usage resets: records, reminders and what marking one applied does, against disposable state."""
import asyncio
import io
import json
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import rotator as R


def record(rid="a1b2c3d4e5f6", target="acct-1", kind="claude", type_="weekly", expires_at=None, **fields):
    now = time.time()
    return {"id": rid, "target": target, "kind": kind, "type": type_,
            "expires_at": now + 7200 if expires_at is None else expires_at, "note": None,
            "created_at": now - 60, "status": "pending", "applied_at": None, "reminders_sent": []} | fields


class Files(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "usage_resets.json"
        self.patches = patch.multiple(R, USAGE_RESETS_PATH=self.path, USAGE_RESETS={}, USAGE_RESETS_DIRTY=False,
                                      USAGE_RESETS_BLOCKED=False, STORAGE_ERRORS={})
        self.patches.start()

    def tearDown(self):
        self.patches.stop()
        self.tmp.cleanup()


class RecordTests(Files):
    def test_records_survive_a_restart(self):
        rec = record(note="from the Claude settings page")
        R.USAGE_RESETS[rec["id"]] = rec
        self.assertTrue(R.save_usage_resets())
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(R.load_usage_resets(), {rec["id"]: rec})

    def test_a_corrupt_file_is_moved_aside_and_reported(self):
        self.path.write_text("{broken")
        with redirect_stderr(io.StringIO()):
            self.assertEqual(R.load_usage_resets(), {})
        self.assertIn("usage_resets_load", R.STORAGE_ERRORS)
        self.assertFalse(self.path.exists())
        self.assertEqual(len(list(self.path.parent.glob("usage_resets.json.corrupt-*"))), 1)

    def test_invalid_records_are_skipped(self):
        good, bad = record(), record(rid="000000000000", type_="monthly")
        self.path.write_text(json.dumps({"version": 1, "resets": [good, bad]}))
        with redirect_stderr(io.StringIO()):
            self.assertEqual(R.load_usage_resets(), {good["id"]: good})

    def test_a_failed_write_goes_through_storage_error(self):
        R.USAGE_RESETS["a1b2c3d4e5f6"] = record()
        with patch.object(R.providers, "write_private", side_effect=OSError(28, "fake full disk")), \
                redirect_stderr(io.StringIO()):
            self.assertFalse(R.save_usage_resets())
        self.assertIn("usage_resets_write", R.STORAGE_ERRORS)
        self.assertTrue(R.USAGE_RESETS_DIRTY)

    def test_expired_records_change_status_and_old_ones_are_dropped(self):
        now = time.time()
        fresh = record(rid="000000000001", expires_at=now - 60)
        old_applied = record(rid="000000000002", status="applied", applied_at=now - 31 * 86400,
                             expires_at=now - 20 * 86400)
        recent_applied = record(rid="000000000003", status="applied", applied_at=now - 29 * 86400,
                                expires_at=now - 29 * 86400)
        old_expired = record(rid="000000000004", status="expired", expires_at=now - 30 * 86400 - 1)
        pending = record(rid="000000000005")
        for rec in (fresh, old_applied, recent_applied, old_expired, pending):
            R.USAGE_RESETS[rec["id"]] = rec
        R.sweep_usage_resets(now)
        self.assertEqual(sorted(R.USAGE_RESETS), ["000000000001", "000000000003", "000000000005"])
        self.assertEqual(R.USAGE_RESETS["000000000001"]["status"], "expired")
        self.assertEqual(R.USAGE_RESETS["000000000005"]["status"], "pending")
        self.assertTrue(R.USAGE_RESETS_DIRTY)

    async def test_status_lists_pending_first_then_recent(self):
        now = time.time()
        later, sooner = record(rid="000000000001", expires_at=now + 9000), record(rid="000000000002")
        done = record(rid="000000000003", status="applied", applied_at=now - 100, expires_at=now + 50000)
        for rec in (later, sooner, done):
            R.USAGE_RESETS[rec["id"]] = rec
        with patch.multiple(R, STATE={"active_account": "acct-1", "events": [], "accounts": {}},
                            ACCOUNTS={"acct-1": {}}, DEVICE_BY_KEY={"fake-key": "fixture"}, DEVICE_GRANTS={},
                            PROVIDERS={}, DEVICE_PIN_OVERRIDES={}, HISTORY=[], save_state=Mock()):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=R.app), base_url="http://proxy",
                                         headers={"Authorization": "Bearer fake-key"}) as client:
                result = (await client.get("/rotate/status")).json()
        listed = result["usage_resets"]
        self.assertEqual([r["id"] for r in listed], ["000000000002", "000000000001", "000000000003"])
        self.assertAlmostEqual(listed[0]["seconds_left"], 7200, delta=5)
        self.assertIsNone(listed[2]["seconds_left"])
        self.assertEqual(result["reset_targets"], {"acct-1": "claude"})


if __name__ == "__main__":
    unittest.main()
