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
from test_panel_pin import JSON, Gateway  # noqa: E402
import providers as P  # noqa: E402


def record(rid="a1b2c3d4e5f6", target="acct-1", kind="claude", type_="weekly", expires_at=None, **fields):
    now = time.time()
    return {"id": rid, "target": target, "kind": kind, "type": type_,
            "expires_at": now + 7200 if expires_at is None else expires_at, "note": None,
            "created_at": now - 60, "status": "pending", "applied_at": None, "reminders_sent": []} | fields


class Files(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "usage_resets.json"
        self.patches = patch.multiple(R, USAGE_RESETS_PATH=self.path, USAGE_RESETS={}, USAGE_RESETS_DIRTY=False, USAGE_RESETS_UNSAVED=False,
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
        unapplied = record(rid="000000000001", status="applied", applied_at=None)
        self.path.write_text(json.dumps({"version": 1, "resets": [good, bad, unapplied]}))
        with redirect_stderr(io.StringIO()):
            self.assertEqual(R.load_usage_resets(), {good["id"]: good})
        R.USAGE_RESETS.update(R.load_usage_resets())
        R.usage_resets_view(time.time())  # a hand-edited file cannot break /rotate/status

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
        await R.webhook_cycle(client, {}, {}, at)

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

    async def test_a_failing_alert_evaluation_does_not_stop_reminders(self):
        expires = time.time() + 300
        R.USAGE_RESETS["a1b2c3d4e5f6"] = record(expires_at=expires)
        with Receiver() as receiver, quiet_gateway({"url": receiver.url, "format": "json"}), \
                patch.dict(R.WEBHOOK_DELIVERY, failures=0, failed_at=0), \
                patch.object(R, "webhook_alerts", Mock(side_effect=RuntimeError("fake"))), \
                redirect_stderr(io.StringIO()) as logs:
            async with httpx.AsyncClient(trust_env=False) as client:
                await self.deliver(client, expires - 240)
        self.assertEqual([p["offset_minutes"] for p in self.payloads(receiver)], [10])
        self.assertIn("webhook evaluation failed", logs.getvalue())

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


class ResetApiTests(Gateway):
    def setUp(self):
        super().setUp()
        self.path = Path(self.tmp.name) / "usage_resets.json"
        self.codex = Mock(kind="openai-siwc", refresh_usage=AsyncMock(return_value=True), quota_history=None)
        self.codex.status.return_value = {"kind": "openai-siwc", "state": "ok", "quotas": {}}
        self.probe = AsyncMock()
        extra = patch.multiple(R, USAGE_RESETS_PATH=self.path, USAGE_RESETS={}, USAGE_RESETS_DIRTY=False, USAGE_RESETS_UNSAVED=False,
                               USAGE_RESETS_BLOCKED=False, PROVIDERS={"chatgpt": self.codex},
                               probe_account=self.probe)
        extra.start()
        self.patches.append(extra)

    async def unlocked(self):
        client = self.client()
        self.assertEqual((await self.unlock(client)).status_code, 200)
        return client

    async def post(self, client, path, body, **headers):
        return await client.post(path, content=json.dumps(body), headers=JSON | headers)

    async def add(self, client, **fields):
        body = {"target": "a", "type": "fable", "expires_at": time.time() + 3600} | fields
        return await self.post(client, "/rotate/resets", body)

    async def settle(self):
        await asyncio.gather(*R._RESET_TASKS)

    async def test_add_persists_lists_and_audits(self):
        client = await self.unlocked()
        expires = time.time() + 3600
        r = await self.add(client, expires_at=expires, note="fake note")
        self.assertEqual(r.status_code, 200, r.text)
        rec = r.json()["reset"]
        self.assertEqual({k: rec[k] for k in ("target", "kind", "type", "expires_at", "note", "status")},
                         {"target": "a", "kind": "claude", "type": "fable", "expires_at": expires,
                          "note": "fake note", "status": "pending"})
        self.assertEqual(list(R.load_usage_resets()), [rec["id"]])
        listed = (await client.get("/rotate/status")).json()["usage_resets"]
        self.assertEqual([r["id"] for r in listed], [rec["id"]])
        row = self.audit_rows()[-1]
        self.assertEqual((row["admin"], row["reset_id"], row["identity"]), ("usage_reset_added", rec["id"], "device:laptop"))
        r = await self.add(client, target="chatgpt", type="weekly")
        self.assertEqual((r.status_code, r.json()["reset"]["kind"]), (200, "openai-siwc"))

    async def test_status_and_add_say_whether_reminders_can_be_delivered(self):
        client = await self.unlocked()
        hook = {"url": "https://hooks.example.test/fake", "format": "ntfy"}
        for alerts, enabled in (({}, False), ({"webhook": hook}, True),
                                ({"webhook": hook | {"events": ["auth_failed"]}}, False),
                                ({"webhook": hook | {"events": ["reset_expiring"]}}, True)):
            with self.subTest(alerts=alerts), patch.object(R, "ALERT_CFG", {"missing_quota_headers_after": 5} | alerts):
                status = (await client.get("/rotate/status")).json()
                self.assertIs(status["reset_reminders_enabled"], enabled)
                self.assertIs((await self.add(client)).json()["reset_reminders_enabled"], enabled)

    async def test_add_validation(self):
        client = await self.unlocked()
        now = time.time()
        for fields in ({"target": "unknown"}, {"target": "chatgpt"}, {"type": "monthly"},
                       {"expires_at": now - 1}, {"expires_at": now + 400 * 86400}, {"expires_at": "tomorrow"},
                       {"expires_at": True}, {"note": "x" * 201}, {"note": "bad\u0007note"}, {"extra": 1}):
            with self.subTest(fields=fields):
                self.assertEqual((await self.add(client, **fields)).status_code, 400)
        self.assertEqual(R.USAGE_RESETS, {})

    async def test_write_refusals(self):
        R.USAGE_RESETS["a1b2c3d4e5f6"] = record(target="a", type_="fable")
        laptop = self.client()
        writes = (("/rotate/resets", {"target": "a", "type": "5h", "expires_at": time.time() + 600}),
                  ("/rotate/resets/applied", {"id": "a1b2c3d4e5f6", "confirm": True}),
                  ("/rotate/resets/delete", {"id": "a1b2c3d4e5f6", "confirm": True}))
        for path, body in writes:
            with self.subTest(path=path):
                r = await self.post(laptop, path, body)
                self.assertEqual((r.status_code, r.json()["reason"]), (401, "locked"))
                r = await self.post(laptop, path, body, **{"sec-fetch-site": "cross-site"})
                self.assertEqual(r.status_code, 403)
                with patch.object(R, "PANEL_PIN", None):
                    r = await self.post(laptop, path, body)
                self.assertEqual((r.status_code, r.json()["reason"]), (403, "no_pin"))
        await self.unlock(laptop)
        for path, _ in writes[1:]:
            for confirm in ({}, {"confirm": "yes"}, {"confirm": False}):
                with self.subTest(path=path, confirm=confirm):
                    r = await self.post(laptop, path, {"id": "a1b2c3d4e5f6"} | confirm)
                    self.assertEqual((r.status_code, r.json()["reason"]), (400, "confirm"))
            r = await self.post(laptop, path, {"id": "000000000000", "confirm": True})
            self.assertEqual(r.status_code, 404)
        self.assertEqual(R.USAGE_RESETS["a1b2c3d4e5f6"]["status"], "pending")
        self.probe.assert_not_called()

    async def test_writes_report_a_failed_save(self):
        R.USAGE_RESETS["a1b2c3d4e5f6"] = record(target="a", type_="5h")
        R.USAGE_RESETS["b1b2c3d4e5f6"] = record(rid="b1b2c3d4e5f6", target="a", type_="5h")
        client = await self.unlocked()
        with patch.object(R.providers, "write_private", side_effect=OSError(28, "fake full disk")), \
                redirect_stderr(io.StringIO()):
            answers = [await self.add(client),
                       await self.post(client, "/rotate/resets/applied", {"id": "a1b2c3d4e5f6", "confirm": True})]
        with patch.object(R, "USAGE_RESETS_BLOCKED", True):
            answers.append(await self.post(client, "/rotate/resets/delete", {"id": "b1b2c3d4e5f6", "confirm": True}))
        for r in answers:
            self.assertEqual((r.status_code, r.json()["reason"]), (500, "storage"), r.text)
            self.assertTrue(r.json()["error"].startswith("Recorded in memory, not saved: "))
            self.assertIn(r.json()["storage_error"], r.json()["error"])
            self.assertTrue(r.json()["error"].endswith("lost if the gateway restarts."))
        self.assertIn(answers[0].json()["reset"]["id"], R.USAGE_RESETS)
        self.assertIn("read", answers[2].json()["storage_error"], "a blocked file has its own reason")
        await self.settle()

    async def test_status_flags_changes_that_exist_only_in_memory(self):
        client = await self.unlocked()
        async def unsaved():
            return (await client.get("/rotate/status")).json()["usage_resets_unsaved"]
        self.assertIs(await unsaved(), False)
        with patch.object(R.providers, "write_private", side_effect=OSError(28, "fake full disk")), \
                redirect_stderr(io.StringIO()):
            await self.add(client)
            self.assertIs(await unsaved(), True)
            R.maintain_usage_resets(time.time())  # the minute retry fails too
            self.assertIs(await unsaved(), True)
        R.maintain_usage_resets(time.time())
        self.assertIs(await unsaved(), False, "the retry saved it")
        with patch.object(R, "USAGE_RESETS_BLOCKED", True):
            self.assertIs(await unsaved(), False, "a blocked file alone loses nothing")
            await self.add(client)
            R.maintain_usage_resets(time.time())
            self.assertIs(await unsaved(), True, "blocked: no retry can save it")

    async def test_a_dirty_flag_set_elsewhere_does_not_fail_a_saved_write(self):
        client = await self.unlocked()
        with patch.object(R, "save_usage_resets", Mock(return_value=True)):
            R.USAGE_RESETS_DIRTY = True  # as a status sweep may leave it during the request
            self.assertEqual((await self.add(client)).status_code, 200)

    async def test_delete(self):
        R.USAGE_RESETS["a1b2c3d4e5f6"] = record(target="a")
        client = await self.unlocked()
        r = await self.post(client, "/rotate/resets/delete", {"id": "a1b2c3d4e5f6", "confirm": True})
        self.assertEqual(r.status_code, 200)
        self.assertEqual((R.USAGE_RESETS, R.load_usage_resets()), ({}, {}))
        self.assertEqual(self.audit_rows()[-1]["admin"], "usage_reset_deleted")

    async def test_applying_a_fable_reset_lifts_a_block_held_by_a_7d_oi_reading(self):
        now = time.time()
        later = now + 5 * 86400
        self.state["accounts"]["a"] = {
            "claims": {"7d_oi": {"utilization": 1, "reset": later, "status": "rejected", "seen_at": now - 60},
                       "7d": {"utilization": 0.5, "reset": later, "seen_at": now - 60}},
            "blocks_by_family": {"fable": {"until": later, "reason": "rejected", "quota": True}}}
        self.state["accounts"]["b"] = {"auth_failed": True}
        self.assertFalse(R.usable("a", "fable"))
        R.USAGE_RESETS["a1b2c3d4e5f6"] = record(target="a", type_="fable")
        client = await self.unlocked()
        r = await self.post(client, "/rotate/resets/applied", {"id": "a1b2c3d4e5f6", "confirm": True})
        self.assertEqual(r.status_code, 200, r.text)
        await self.settle()
        self.assertTrue(R.usable("a", "fable"))
        self.assertEqual(R.select_account("fable", time.time()), "a")
        info = self.state["accounts"]["a"]
        self.assertEqual(set(info["claims"]), {"7d"}, "the 7d reading stays")
        self.assertNotIn("fable", info["blocks_by_family"])
        self.probe.assert_awaited_once_with("a")
        rec = R.load_usage_resets()["a1b2c3d4e5f6"]
        self.assertEqual(rec["status"], "applied")
        self.assertAlmostEqual(rec["applied_at"], time.time(), delta=5)
        self.assertEqual(self.audit_rows()[-1]["admin"], "usage_reset_applied")
        again = await self.post(client, "/rotate/resets/applied", {"id": "a1b2c3d4e5f6", "confirm": True})
        self.assertEqual(again.status_code, 409)

    async def test_each_type_clears_its_own_claims_and_blocks(self):
        now = time.time()
        later = now + 86400
        full = {"utilization": 1, "reset": later}
        for type_, claims, blocks in (("5h", {"7d", "7d_oi"}, {"default", "fable"}),
                                      ("weekly", {"5h", "7d_oi"}, {"fable"}),
                                      ("fable", {"5h", "7d"}, {"default"})):
            with self.subTest(type=type_):
                self.state["accounts"]["a"] = {
                    "claims": {claim: dict(full) for claim in ("5h", "7d", "7d_oi")},
                    "util_5h": 1, "util_7d": 1,
                    "blocks_by_family": {f: {"until": later, "reason": "rejected", "quota": True}
                                         for f in ("default", "fable")}}
                R.USAGE_RESETS["a1b2c3d4e5f6"] = record(target="a", type_=type_,
                                                        expires_at=now - 60, status="expired")
                client = await self.unlocked()
                r = await self.post(client, "/rotate/resets/applied", {"id": "a1b2c3d4e5f6", "confirm": True})
                self.assertEqual(r.status_code, 200, "an expired reset can still be marked applied")
                info = self.state["accounts"]["a"]
                self.assertEqual(set(info["claims"]), claims)
                self.assertEqual(set(info["blocks_by_family"]), blocks)
                self.assertEqual("util_5h" in info, "5h" in claims, "the legacy fields follow")
        await self.settle()

    async def test_a_weekly_reset_leaves_a_fable_block_held_by_the_7d_oi_claim(self):
        later = time.time() + 86400
        recheck = {"until": later, "reason": "rejected"}
        claim_block = recheck | {"quota": True}  # set only from a 7d_oi claim's reset
        for oi, fable_block, kept in ((0.4, recheck, False), (0.4, claim_block, True), (1, recheck, True)):
            with self.subTest(oi=oi, fable_block=fable_block):
                self.state["accounts"]["a"] = {
                    "claims": {"7d": {"utilization": 1, "reset": later}, "7d_oi": {"utilization": oi, "reset": later}},
                    "blocks_by_family": {"default": dict(claim_block), "fable": dict(fable_block)}}
                R.USAGE_RESETS["a1b2c3d4e5f6"] = record(target="a", type_="weekly")
                client = await self.unlocked()
                r = await self.post(client, "/rotate/resets/applied", {"id": "a1b2c3d4e5f6", "confirm": True})
                self.assertEqual(r.status_code, 200)
                self.assertEqual(set(self.state["accounts"]["a"]["blocks_by_family"]), {"fable"} if kept else set())
                self.assertIs(R.usable("a", "fable"), not kept)
        await self.settle()

    async def test_applying_a_codex_reset_refreshes_its_usage(self):
        R.USAGE_RESETS["a1b2c3d4e5f6"] = record(target="chatgpt", kind="openai-siwc", type_="weekly")
        client = await self.unlocked()
        r = await self.post(client, "/rotate/resets/applied", {"id": "a1b2c3d4e5f6", "confirm": True})
        self.assertEqual(r.status_code, 200, r.text)
        await self.settle()
        self.codex.refresh_usage.assert_awaited_once_with()
        self.probe.assert_not_called()


class ProviderRefreshTests(unittest.IsolatedAsyncioTestCase):
    async def test_refresh_usage_reads_the_plan_usage_now(self):
        figures = {"codex": {"primary": {"used_percent": 0, "window_minutes": 10080, "resets_at": 0}}}
        seen = []
        images = Mock(usage_at=time.time())

        async def usage():
            seen.append(images.usage_at)
            return figures

        images.usage = usage
        provider = Mock(images=images)
        self.assertTrue(await P.OpenAISiwc.refresh_usage(provider))
        self.assertEqual(seen, [0.0], "the five-minute poll interval does not hold it back")
        provider.record_quotas.assert_called_once()
        self.assertEqual(provider.record_quotas.call_args.args[:2], (figures, "usage"))
        self.assertFalse(await P.OpenAISiwc.refresh_usage(Mock(images=None)))


if __name__ == "__main__":
    unittest.main()
