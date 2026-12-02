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

sys.path.insert(0, str(ROOT / "tests"))
from test_alerts import Receiver  # noqa: E402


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


def quiet_gateway(webhook, **alerts):
    """No other alert condition, so only reminders reach the receiver."""
    return patch.multiple(R, STATE={"accounts": {}, "events": []}, ACCOUNTS={}, PROVIDERS={}, API_KEY_SETS={},
                          STORAGE_ERRORS={}, REFRESH_LOOP_DEAD=False, LAST_LOOP_OK=time.time() + 10 ** 6,
                          ALERT_CFG={"webhook": webhook, "missing_quota_headers_after": 5} | alerts)


class ReminderTests(Files):
    async def deliver(self, client, at):
        await R.deliver_webhook_alerts(client, {}, {}, at)

    def payloads(self, receiver):
        return [json.loads(body) for _, body in receiver.requests]

    async def test_one_reminder_per_offset_then_the_expiry(self):
        expires = time.time() + 2 * 86400
        rec = R.USAGE_RESETS["a1b2c3d4e5f6"] = record(expires_at=expires)
        with Receiver() as receiver, quiet_gateway({"url": receiver.url, "format": "ntfy"}), \
                patch.dict(R.WEBHOOK_DELIVERY, failures=0, failed_at=0):
            async with httpx.AsyncClient(trust_env=False) as client:
                sent = []
                for minutes_before in (1441, 1439, 1400, 119, 29, 9, 5, -1, -2):
                    before = len(receiver.requests)
                    await self.deliver(client, expires - minutes_before * 60)
                    sent.append(len(receiver.requests) - before)
                self.assertEqual(sent, [0, 1, 0, 1, 1, 1, 0, 1, 0])
                titles = [headers["Title"] for headers, _ in receiver.requests]
                self.assertEqual([headers["Priority"] for headers, _ in receiver.requests], ["4", "4", "4", "5", "5"])
                self.assertIn("weekly reset of acct-1 expires in", titles[0])
                self.assertIn("expired", titles[-1])
                self.assertIn(b"Apply it in Claude", receiver.requests[0][1])
        self.assertEqual(rec["status"], "expired")
        self.assertEqual(sorted(rec["reminders_sent"]), [0, 10, 30, 120, 1440])
        self.assertEqual(R.load_usage_resets()["a1b2c3d4e5f6"]["reminders_sent"], rec["reminders_sent"])

    async def test_json_payload_names_the_reset(self):
        expires = time.time() + 1000
        R.USAGE_RESETS["a1b2c3d4e5f6"] = record(target="chatgpt", kind="openai-siwc", type_="5h",
                                                 expires_at=expires, note="fake note")
        with Receiver() as receiver, quiet_gateway({"url": receiver.url, "format": "json"}), \
                patch.dict(R.WEBHOOK_DELIVERY, failures=0, failed_at=0):
            async with httpx.AsyncClient(trust_env=False) as client:
                await self.deliver(client, expires - 600)
        payload, = self.payloads(receiver)
        self.assertEqual({key: payload[key] for key in ("event", "state", "reset_id", "target", "type",
                                                         "offset_minutes", "minutes_left", "note")},
                         {"event": "reset_expiring", "state": "reminder", "reset_id": "a1b2c3d4e5f6",
                          "target": "chatgpt", "type": "5h", "offset_minutes": 10, "minutes_left": 10,
                          "note": "fake note"})
        self.assertIn("Codex", payload["detail"])

    async def test_no_resend_after_a_restart(self):
        expires = time.time() + 3600
        R.USAGE_RESETS["a1b2c3d4e5f6"] = record(expires_at=expires)
        with Receiver() as receiver, quiet_gateway({"url": receiver.url, "format": "json"}), \
                patch.dict(R.WEBHOOK_DELIVERY, failures=0, failed_at=0):
            async with httpx.AsyncClient(trust_env=False) as client:
                await self.deliver(client, expires - 3500)
                R.USAGE_RESETS.clear()
                R.USAGE_RESETS.update(R.load_usage_resets())  # the restart
                await self.deliver(client, expires - 3400)
        self.assertEqual([p["offset_minutes"] for p in self.payloads(receiver)], [120])

    async def test_only_the_latest_due_reminder_after_downtime(self):
        expires = time.time() + 300
        rec = R.USAGE_RESETS["a1b2c3d4e5f6"] = record(expires_at=expires)
        with Receiver() as receiver, quiet_gateway({"url": receiver.url, "format": "json"}), \
                patch.dict(R.WEBHOOK_DELIVERY, failures=0, failed_at=0):
            async with httpx.AsyncClient(trust_env=False) as client:
                await self.deliver(client, expires - 300)
                await self.deliver(client, expires - 240)
        self.assertEqual([p["offset_minutes"] for p in self.payloads(receiver)], [10])
        self.assertEqual(sorted(rec["reminders_sent"]), [10, 30, 120, 1440])

    async def test_configured_offsets_and_event_filter(self):
        expires = time.time() + 3000
        R.USAGE_RESETS["a1b2c3d4e5f6"] = record(expires_at=expires)
        R.USAGE_RESETS["000000000001"] = record(rid="000000000001", status="applied", applied_at=time.time(),
                                                expires_at=expires)
        with Receiver() as receiver, patch.dict(R.WEBHOOK_DELIVERY, failures=0, failed_at=0):
            async with httpx.AsyncClient(trust_env=False) as client:
                with quiet_gateway({"url": receiver.url, "format": "json", "events": ["auth_failed"]}):
                    await self.deliver(client, expires - 600)
                self.assertEqual(receiver.requests, [])
                with quiet_gateway({"url": receiver.url, "format": "json"}, reset_reminders=[60, 5]):
                    await self.deliver(client, expires - 3000)
                    await self.deliver(client, expires - 600)
                    await self.deliver(client, expires - 240)
        self.assertEqual([p["offset_minutes"] for p in self.payloads(receiver)], [60, 5])

    async def test_a_failed_reminder_backs_off_and_a_later_offset_supersedes_it(self):
        expires = time.time() + 3600
        rec = R.USAGE_RESETS["a1b2c3d4e5f6"] = record(expires_at=expires, reminders_sent=[1440, 120])
        with Receiver() as receiver, quiet_gateway({"url": receiver.url, "format": "json"}), \
                patch.dict(R.WEBHOOK_DELIVERY, failures=0, failed_at=0), redirect_stderr(io.StringIO()):
            async with httpx.AsyncClient(trust_env=False) as client:
                receiver.status = 503
                await self.deliver(client, expires - 11 * 60)
                self.assertEqual(R.WEBHOOK_DELIVERY["failures"], 1)
                receiver.status = 204
                await self.deliver(client, expires - 11 * 60 + 30)  # within the 60 s backoff
                await self.deliver(client, expires - 9 * 60)
        self.assertEqual([p["offset_minutes"] for p in self.payloads(receiver)], [30, 10])
        self.assertEqual(receiver.requests[0][0].get("Content-Type"), "application/json")
        self.assertEqual(sorted(rec["reminders_sent"]), [10, 30, 120, 1440])

    async def test_a_long_past_expiry_stays_silent(self):
        now = time.time()
        rec = R.USAGE_RESETS["a1b2c3d4e5f6"] = record(expires_at=now - 2 * 86400)
        with Receiver() as receiver, quiet_gateway({"url": receiver.url, "format": "json"}), \
                patch.dict(R.WEBHOOK_DELIVERY, failures=0, failed_at=0):
            async with httpx.AsyncClient(trust_env=False) as client:
                await self.deliver(client, now)
        self.assertEqual(receiver.requests, [])
        self.assertEqual(rec["status"], "expired")

    async def test_a_reminder_due_during_the_startup_grace_is_sent_after_it(self):
        events = []
        R.USAGE_RESETS["a1b2c3d4e5f6"] = record(expires_at=time.time() + 300)

        async def sleep(seconds):
            events.append(("sleep", seconds))
            if len(events) > 2:
                raise asyncio.CancelledError

        async def post(_client, _webhook, payload):
            events.append(("post", payload["offset_minutes"]))

        class Client:
            def __init__(self, **_):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_):
                pass

        with quiet_gateway({"url": "https://hooks.example.test/fake", "format": "json"}), \
                patch.dict(R.WEBHOOK_DELIVERY, failures=0, failed_at=0), \
                patch.object(R, "OPEN_ALERTS_PATH", self.path.with_name("open_alerts.json")), \
                patch.object(R, "post_webhook", post), patch.object(R.httpx, "AsyncClient", Client), \
                patch.object(R.asyncio, "sleep", sleep):
            with self.assertRaises(asyncio.CancelledError):
                await R.webhook_loop()
        self.assertEqual(events[:2], [("sleep", R.WEBHOOK_STARTUP_GRACE_S), ("post", 10)])

    def test_reminder_offsets_are_validated(self):
        self.assertEqual(R.load_alert_config({})["reset_reminders"], [1440, 120, 30, 10])
        self.assertEqual(R.load_alert_config({"reset_reminders": [5, 60]})["reset_reminders"], [60, 5])
        for bad in ([0], [], "10", [1.5], [10, 10], [True]):
            with self.subTest(bad=bad), self.assertRaises(SystemExit):
                R.load_alert_config({"reset_reminders": bad})
        self.assertIn("reset_expiring", R.WEBHOOK_EVENTS)


if __name__ == "__main__":
    unittest.main()
