"""Gateway health and alert delivery against disposable state."""
import asyncio
import http.server
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr
from unittest.mock import AsyncMock, Mock, patch

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import rotator as R


class HealthTests(unittest.IsolatedAsyncioTestCase):
    async def test_failed_steps_leave_the_loop_running_and_other_steps_run(self):
        ticks = []

        async def sleep(_seconds):
            ticks.append(getattr(R, "LAST_LOOP_OK", None))
            if len(ticks) == 2:
                raise asyncio.CancelledError

        with patch.multiple(R, LAST_LOOP_OK=None, refresh_idle_accounts=AsyncMock(side_effect=[RuntimeError(), None]),
                            record_history=Mock(__name__="record_history", side_effect=[ValueError(), None]), save_rollup=Mock(),
                            save_quotas=Mock(), save_quota_history=Mock(), save_ratelimit_headers=Mock(),
                            save_storage_errors=Mock(), flush_state=Mock(), create=True), patch.object(R.asyncio, "sleep", sleep), \
                redirect_stderr(io.StringIO()) as logs:
            with self.assertRaises(asyncio.CancelledError):
                await R.refresh_loop()
            self.assertEqual(R.save_rollup.call_count, 2)
            self.assertEqual(R.save_quota_history.call_count, 2)
        self.assertIsNone(ticks[0])
        self.assertIsNotNone(ticks[1])
        self.assertIn("refresh_idle_accounts", logs.getvalue())
        self.assertIn("record_history", logs.getvalue())

    async def test_lifespan_logs_a_dead_refresh_task(self):
        async def dead_loop():
            raise RuntimeError("private exception details")

        async def idle(_):
            await asyncio.Event().wait()

        with patch.multiple(R, refresh_loop=dead_loop, REFRESH_LOOP_DEAD=False, start_quota_rate_worker=Mock(),
                            save_rollup=Mock(), save_quotas=Mock(), save_quota_history=Mock(),
                            save_ratelimit_headers=Mock(), save_storage_errors=Mock(), flush_state=Mock(), create=True), \
                patch.object(R.providers, "maintain_loop", idle), redirect_stderr(io.StringIO()) as logs:
            async with R.lifespan(None):
                await asyncio.sleep(0)
                await asyncio.sleep(0)
                self.assertTrue(R.REFRESH_LOOP_DEAD)
        self.assertIn("refresh loop stopped", logs.getvalue())
        self.assertIn("RuntimeError", logs.getvalue())
        self.assertNotIn("private exception details", logs.getvalue())

    async def test_status_reports_quota_and_header_health(self):
        now = int(time.time())
        state = {"active_account": "a", "events": [], "accounts": {
            "a": {"claims": {"7d_oi": {"utilization": 1, "reset": now + 900}}},
            "b": {"auth_failed": True, "auth_failures": 4},
        }}
        with patch.multiple(R, STATE=state, ACCOUNTS={"a": {}, "b": {}}, DEVICE_BY_KEY={"fake-key": "fixture"},
                            DEVICE_GRANTS={}, PROVIDERS={}, DEVICE_PIN_OVERRIDES={}, LAST_LOOP_OK=now-10,
                            HISTORY=[], save_state=Mock(), create=True):
            for family in (None, "default", "default"):
                await R.note_response("a", httpx.Headers(), 200, family=family, policy="strict")
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=R.app), base_url="http://proxy",
                                         headers={"Authorization": "Bearer fake-key"}) as client:
                result = (await client.get("/rotate/status")).json()
                self.assertEqual(result["last_loop_ok"], now - 10)
                self.assertEqual(result["quota_by_family"], {
                    "default": {"all_accounts_spent": False, "earliest_relief": None},
                    "fable": {"all_accounts_spent": True, "earliest_relief": now + 900},
                })
                self.assertEqual(result["accounts"]["a"]["answers_without_quota_headers"], 2)
                self.assertIsNone(result["accounts"]["a"]["last_quota_header_at"])
                self.assertEqual(result["accounts"]["b"]["auth_failures"], 4)
                await R.note_response("a", httpx.Headers({"anthropic-ratelimit-unified-7d-utilization": "0.3"}),
                                      200, policy="strict", received_at=now)
                latest = (await client.get("/rotate/status")).json()["accounts"]["a"]
                self.assertEqual(latest["answers_without_quota_headers"], 0)
                self.assertEqual(latest["last_quota_header_at"], now)

    def test_only_quota_exhaustion_counts_as_spent(self):
        now = time.time()
        short = {"a": {"blocks_by_family": {"default": {"until": now + 300, "reason": "repeated_429"}}},
                 "b": {"blocks_by_family": {"default": {"until": now + 300, "reason": "rejected"}}}}
        spent = {"a": {"claims": {"5h": {"utilization": 1, "reset": now + 3600}}},
                 "b": {"blocks_by_family": {"default": {"until": now + 7200, "reason": "rejected", "quota": True}}}}
        for accounts, expected in ((short, False), (spent, True)):
            with self.subTest(expected=expected), patch.multiple(
                    R, STATE={"accounts": accounts, "events": []}, ACCOUNTS={"a": {}, "b": {}}):
                health = R.quota_health(now)["default"]
                self.assertIs(health["all_accounts_spent"], expected)
                self.assertEqual(health["earliest_relief"], now + 3600 if expected else None)

    async def test_a_rejection_with_a_reset_is_recorded_as_quota(self):
        now = time.time()
        state = {"active_account": "a", "events": [], "accounts": {"a": {}}}
        headers = httpx.Headers({"anthropic-ratelimit-unified-status": "rejected",
                                 "anthropic-ratelimit-unified-representative-claim": "seven_day_oi",
                                 "anthropic-ratelimit-unified-reset": str(int(now) + 7200)})
        with patch.multiple(R, STATE=state, ACCOUNTS={"a": {}}, save_state=Mock(), HISTORY=[], create=True):
            await R.note_response("a", headers, 429, family="fable", received_at=now)
            await R.note_response("a", httpx.Headers({"anthropic-ratelimit-unified-status": "rejected"}),
                                  429, family="default", received_at=now)
            blocks = state["accounts"]["a"]["blocks_by_family"]
            self.assertTrue(blocks["fable"].get("quota"))
            self.assertNotIn("quota", blocks["default"])

    def test_storage_errors_expire_after_a_week(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "storage_errors.json"
            now = time.time()
            old = {"count": 1, "last_failure": now - 8 * 86400, "last_warning": now - 8 * 86400}
            new = {"count": 2, "last_failure": now - 60, "last_warning": now - 60}
            with patch.multiple(R, STORAGE_ERRORS={"old_op": dict(old), "new_op": dict(new)},
                                STORAGE_ERRORS_DIRTY=False, STORAGE_ERRORS_PATH=path):
                R.save_storage_errors()
                self.assertEqual(set(R.STORAGE_ERRORS), {"new_op"})
                self.assertEqual(set(json.loads(path.read_text())), {"new_op"})
            path.write_text(json.dumps({"old_op": old, "new_op": new}))
            with patch.multiple(R, STORAGE_ERRORS={}, STORAGE_ERRORS_PATH=path):
                R.load_storage_errors()
                self.assertEqual(set(R.STORAGE_ERRORS), {"new_op"})

    def test_recent_storage_errors_are_bounded_and_survive_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state.json"
            with patch.multiple(R, STORAGE_ERRORS={}, STORAGE_ERRORS_DIRTY=False,
                                STORAGE_ERRORS_PATH=Path(tmp) / "storage_errors.json", create=True), \
                    redirect_stderr(io.StringIO()):
                base = int(time.time()) - 100
                for i in range(40):
                    with patch.object(R.time, "time", return_value=base + i):
                        R.storage_error(f"example_{i}", OSError())
                R.save_storage_errors()
                R.STORAGE_ERRORS.clear()
            result = subprocess.run(
                [sys.executable, "-c",
                 "import rotator as r; assert len(r.STORAGE_ERRORS) == 32;"
                 f"assert r.STORAGE_ERRORS['example_39']['last_failure'] == {base + 39};"
                 "assert 'example_0' not in r.STORAGE_ERRORS"],
                cwd=ROOT, env=dict(os.environ, CLAUDE_ROTATE_STATE=str(state),
                                   CLAUDE_ROTATE_AUDIT=str(state.with_suffix(".log"))),
                capture_output=True, text=True, timeout=10,
            )
            self.assertEqual(result.returncode, 0, result.stderr)


class Receiver:
    def __enter__(self):
        self.requests = []
        self.status = 204
        receiver = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                receiver.requests.append((dict(self.headers), body))
                self.send_response(receiver.status)
                self.end_headers()

            def log_message(self, *_):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_port}/alerts"
        return self

    def __exit__(self, *_):
        self.server.shutdown()
        self.thread.join()
        self.server.server_close()


class WebhookTests(unittest.IsolatedAsyncioTestCase):
    async def test_json_start_clear_dedupe_and_throttle(self):
        now = time.time()
        state = {"accounts": {
            "a": {"claims": {"7d": {"utilization": 1, "reset": now + 900}}, "answers_without_quota_headers": 5},
            "b": {"auth_failed": True, "auth_failures": 4},
        }}
        provider = Mock()
        provider.status.return_value = {"state": "down", "reason": "fake-private-upstream-error",
                                        "client_id": "fake-private-id"}
        errors = {"state_write": {"count": 1, "last_failure": now - 5}}
        with Receiver() as receiver, patch.multiple(
                R, STATE=state, ACCOUNTS={"a": {"token": "fake-private-token"}, "b": {}},
                PROVIDERS={"fixture": provider}, STORAGE_ERRORS=errors, LAST_LOOP_OK=now - 200,
                ALERT_CFG={"webhook": {"url": receiver.url, "format": "json"}, "missing_quota_headers_after": 5}):
            opened, attempts = {}, {}
            async with httpx.AsyncClient(trust_env=False) as client:
                await R.deliver_webhook_alerts(client, opened, attempts, now)
                await R.deliver_webhook_alerts(client, opened, attempts, now + 1)
                records = [json.loads(body) for _, body in receiver.requests]
                self.assertEqual(len(records), 7)
                self.assertEqual({row["event"] for row in records},
                                 {"family_spent", "auth_failed", "provider_down", "refresh_loop",
                                  "storage_error", "quota_headers_missing"})
                self.assertEqual({row["family"] for row in records if row["event"] == "family_spent"},
                                 {"fable", "default"})
                self.assertEqual({row["state"] for row in records}, {"active"})
                self.assertNotIn("fake-private", repr(records))
                state["accounts"] = {}
                provider.status.return_value = {"state": "ok"}
                R.LAST_LOOP_OK = now + 301
                await R.deliver_webhook_alerts(client, opened, attempts, now + 301)
                self.assertEqual(len(receiver.requests), 7)
                with patch.object(R, "WEBHOOK_MIN_INTERVAL_S", 0):
                    await R.deliver_webhook_alerts(client, opened, attempts, now + 302)
                    await R.deliver_webhook_alerts(client, opened, attempts, now + 303)
                cleared = [json.loads(body) for _, body in receiver.requests[7:]]
                self.assertEqual(len(cleared), 7)
                self.assertEqual({row["state"] for row in cleared}, {"cleared"})

    async def test_api_key_sets_alert_when_down_degraded_or_rejected(self):
        def key_set(state, unavailable=(), rejected=()):
            route = Mock()
            route.status.return_value = {"provider": "anthropic", "keys": ["one", "two"], "state": state,
                                         "unavailable": list(unavailable), "rejected": list(rejected)}
            return route

        sets = {"down": key_set("down", ["one", "two"]), "degraded": key_set("degraded", ["two"]),
                "rejected": key_set("ok", rejected=["one", "two"]),
                "rejected-usable": key_set("degraded", ["two"], ["one"]),
                "partly": key_set("ok", rejected=["one"])}
        with patch.multiple(R, STATE={"accounts": {}}, ACCOUNTS={}, PROVIDERS={}, API_KEY_SETS=sets,
                            STORAGE_ERRORS={}, REFRESH_LOOP_DEAD=False, LAST_LOOP_OK=time.time()):
            alerts = R.webhook_alerts(time.time())
        found = {subject: details for (event, subject), details in alerts.items() if event == "api_key_set_failing"}
        self.assertEqual(set(found), {"down", "degraded", "rejected", "rejected-usable", "partly"})
        self.assertIn("Some keys", found["partly"]["detail"])
        self.assertEqual(found["rejected"]["api_key_set"], "rejected")
        self.assertIn("401 or 402", found["rejected"]["detail"])
        self.assertIn("api_key_set_failing", R.WEBHOOK_EVENTS)

    async def test_ntfy_event_filter_and_failed_delivery_retry(self):
        with Receiver() as receiver, patch.multiple(
                R, STATE={"accounts": {"a": {"auth_failed": True, "answers_without_quota_headers": 5}}},
                ACCOUNTS={"a": {}}, PROVIDERS={}, STORAGE_ERRORS={}, REFRESH_LOOP_DEAD=True,
                ALERT_CFG={"webhook": {"url": receiver.url, "format": "ntfy", "events": ["auth_failed"]},
                           "missing_quota_headers_after": 5}), redirect_stderr(io.StringIO()) as logs, \
                patch.dict(R.WEBHOOK_DELIVERY, failures=0, failed_at=0):
            async with httpx.AsyncClient(trust_env=False) as client:
                opened, attempts = {}, {}
                now = time.time()
                receiver.status = 503
                await R.deliver_webhook_alerts(client, opened, attempts, now)
                receiver.status = 204
                await R.deliver_webhook_alerts(client, opened, attempts, now + 1)
                self.assertEqual(len(receiver.requests), 1)
                self.assertFalse(opened)
                with patch.object(R, "WEBHOOK_MIN_INTERVAL_S", 0):
                    await R.deliver_webhook_alerts(client, opened, attempts, now + 2)
                    self.assertEqual(len(receiver.requests), 1)  # the first backoff is 60 s
                    await R.deliver_webhook_alerts(client, opened, attempts, now + 61)
                self.assertEqual(len(receiver.requests), 2)
                headers, body = receiver.requests[-1]
                self.assertEqual(headers["Content-Type"], "text/plain; charset=utf-8")
                self.assertIn("auth failed", headers["Title"])
                self.assertEqual(headers["Priority"], "4")
                self.assertEqual(headers["Tags"], "warning")
                self.assertIn(b"account a", body)
                self.assertNotIn(receiver.url, logs.getvalue())

    async def test_a_dead_webhook_backs_off_and_logs_state_changes(self):
        with Receiver() as receiver, patch.multiple(
                R, STATE={"accounts": {"a": {"auth_failed": True}}}, ACCOUNTS={"a": {}}, PROVIDERS={},
                STORAGE_ERRORS={}, REFRESH_LOOP_DEAD=False, LAST_LOOP_OK=time.time() + 3600, WEBHOOK_MIN_INTERVAL_S=0,
                ALERT_CFG={"webhook": {"url": receiver.url, "format": "json"}, "missing_quota_headers_after": 5}), \
                patch.dict(R.WEBHOOK_DELIVERY, failures=0, failed_at=0), redirect_stderr(io.StringIO()) as logs:
            async with httpx.AsyncClient(trust_env=False) as client:
                opened, attempts = {}, {}
                now = time.time()
                receiver.status = 503
                sent = []
                for offset in (0, 59, 61, 61 + 119, 61 + 121, 181 + 241, 181 + 900, 181 + 900 + 899, 181 + 1801):
                    before = len(receiver.requests)
                    await R.deliver_webhook_alerts(client, opened, attempts, now + offset)
                    sent.append(len(receiver.requests) - before)
                self.assertEqual(sent, [1, 0, 1, 0, 1, 1, 1, 0, 1])  # 60 s doubling to at most 15 min
                self.assertEqual(logs.getvalue().count("webhook delivery failing"), 1)
                receiver.status = 204
                await R.deliver_webhook_alerts(client, opened, attempts, now + 181 + 1801 + 900)
                self.assertTrue(opened)
                self.assertEqual(logs.getvalue().count("webhook delivery recovered"), 1)
                self.assertEqual(R.WEBHOOK_DELIVERY["failures"], 0)

    async def test_stored_details_cannot_replace_payload_fields(self):
        stored = {"account": "a", "detail": "fake", "event": "forged", "state": "forged", "time": 1}
        with Receiver() as receiver, patch.multiple(
                R, STATE={"accounts": {}}, ACCOUNTS={"a": {}}, PROVIDERS={}, STORAGE_ERRORS={},
                REFRESH_LOOP_DEAD=False, LAST_LOOP_OK=time.time() + 3600,
                ALERT_CFG={"webhook": {"url": receiver.url, "format": "json"}, "missing_quota_headers_after": 5}), \
                patch.dict(R.WEBHOOK_DELIVERY, failures=0, failed_at=0):
            opened, now = {("auth_failed", "a"): stored}, time.time()
            async with httpx.AsyncClient(trust_env=False) as client:
                await R.deliver_webhook_alerts(client, opened, {}, now)
            record = json.loads(receiver.requests[0][1])
            self.assertEqual((record["event"], record["state"], record["time"]), ("auth_failed", "cleared", now))

    async def test_a_cleared_runway_alert_carries_current_figures(self):
        now = time.time()
        stored = {"provider": "anthropic", "family": "fable", "minutes_left": 80, "next_reset": now + 60,
                  "detail": "fake"}
        current = {"anthropic": {"fable": {"minutes_left": 200, "next_reset": now + 7200, "unknown_accounts": 0}}}
        with Receiver() as receiver, patch.multiple(
                R, STATE={"accounts": {}}, ACCOUNTS={"a": {}}, PROVIDERS={}, STORAGE_ERRORS={},
                REFRESH_LOOP_DEAD=False, LAST_LOOP_OK=now + 3600,
                ALERT_CFG={"webhook": {"url": receiver.url, "format": "json"}, "missing_quota_headers_after": 5,
                           "runway_low_minutes": 60}), \
                patch.object(R, "runway_report", return_value=current), \
                patch.dict(R.WEBHOOK_DELIVERY, failures=0, failed_at=0):
            async with httpx.AsyncClient(trust_env=False) as client:
                await R.deliver_webhook_alerts(client, {("runway_low", "anthropic/fable"): stored}, {}, now)
            record = json.loads(receiver.requests[0][1])
        self.assertEqual((record["state"], record["minutes_left"], record["next_reset"]), ("cleared", 200, now + 7200))

    async def test_a_cleared_runway_alert_reports_the_claim_it_opened_on(self):
        now = time.time()
        stored = {"provider": "anthropic", "family": "fable", "claim": "5h", "minutes_left": 80,
                  "next_reset": now + 60, "left_percent": 10.0, "detail": "fake"}
        five_hour = {"minutes_left": 300, "next_reset": now + 3 * 3600, "left_percent": 80.0, "relieved": False}
        current = {"anthropic": {"fable": {"minutes_left": 200, "next_reset": now + 7200, "claim": "7d",
                                           "claims": {"5h": five_hour}, "relieved": False}}}
        with Receiver() as receiver, patch.multiple(
                R, STATE={"accounts": {}}, ACCOUNTS={"a": {}}, PROVIDERS={}, STORAGE_ERRORS={},
                REFRESH_LOOP_DEAD=False, LAST_LOOP_OK=now + 3600,
                ALERT_CFG={"webhook": {"url": receiver.url, "format": "json"}, "missing_quota_headers_after": 5,
                           "runway_low_minutes": 60}), \
                patch.object(R, "runway_report", return_value=current), \
                patch.dict(R.WEBHOOK_DELIVERY, failures=0, failed_at=0):
            async with httpx.AsyncClient(trust_env=False) as client:
                await R.deliver_webhook_alerts(client, {("runway_low", "anthropic/fable"): stored}, {}, now)
            record = json.loads(receiver.requests[0][1])
        self.assertEqual((record["state"], record["claim"], record["minutes_left"], record["next_reset"]),
                         ("cleared", "5h", 300, now + 3 * 3600))

    async def test_first_evaluation_waits_for_provider_maintenance(self):
        events = []

        async def sleep(seconds):
            events.append(("sleep", seconds))
            if len(events) > 2:
                raise asyncio.CancelledError

        async def deliver(*_):
            events.append(("deliver",))

        class Client:  # A real client would import anyio's backend while sleep is patched.
            def __init__(self, **_):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_):
                pass

        with patch.object(R, "deliver_webhook_alerts", deliver), patch.object(R.httpx, "AsyncClient", Client), \
                patch.object(R.asyncio, "sleep", sleep):
            with self.assertRaises(asyncio.CancelledError):
                await R.webhook_loop()
        self.assertEqual(events[0], ("sleep", R.WEBHOOK_STARTUP_GRACE_S))
        self.assertGreaterEqual(R.WEBHOOK_STARTUP_GRACE_S, 120)
        self.assertEqual(events[1], ("deliver",))

    async def test_open_alerts_survive_a_restart(self):
        key, details = ("auth_failed", "a"), {"account": "a", "detail": "fake detail"}
        runs = []

        async def deliver(_client, opened, _attempts, _now):
            runs[-1].append(dict(opened))
            opened[key] = details

        async def sleep(_):
            if runs[-1]:
                raise asyncio.CancelledError

        class Client:
            def __init__(self, **_):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_):
                pass

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "open_alerts.json"
            with patch.object(R, "OPEN_ALERTS_PATH", path, create=True), patch.object(R, "deliver_webhook_alerts", deliver), \
                    patch.object(R.httpx, "AsyncClient", Client), patch.object(R.asyncio, "sleep", sleep):
                for _ in range(2):  # the second run is the restart
                    runs.append([])
                    with self.assertRaises(asyncio.CancelledError):
                        await R.webhook_loop()
            self.assertEqual(runs, [[{}], [{key: details}]])
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            for raw in ("{broken", '[{"event": "other", "subject": "", "details": {}}]', '[{"event": "auth_failed"}]'):
                path.write_text(raw)
                with patch.object(R, "OPEN_ALERTS_PATH", path), redirect_stderr(io.StringIO()):
                    self.assertEqual(R.load_open_alerts(), {})

    def test_gateway_validates_webhook_before_opening_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / "config.json"
            state = root / "state.json"
            state.mkdir()
            (root / "fake-account").write_text("fake")
            fake = {"accounts": [{"name": "fixture", "token_file": "fake-account"}], "devices": {"test": "fake"}}
            env = dict(os.environ, CLAUDE_ROTATE_CONFIG=str(config), CLAUDE_ROTATE_STATE=str(state),
                       CLAUDE_ROTATE_AUDIT=str(root / "audit.jsonl"))
            url = "https://hooks.example.test/alerts"
            good = {"url": url, "format": "json"}
            for edits, valid in (({}, True), ({"format": "ntfy", "events": ["family_spent"]}, True),
                                 ({"url": "file:///tmp/fake"}, False), ({"format": "xml"}, False),
                                 ({"events": ["other"]}, False), ({"url": "https://hooks.example.test/#topic"}, False),
                                 ({"password": "fake"}, False)):
                with self.subTest(edits=edits):
                    config.write_text(json.dumps(fake | {"alerts": {"webhook": good | edits}}))
                    result = subprocess.run([sys.executable, str(ROOT / "rotator.py"), "--check-config"], env=env,
                                            text=True, capture_output=True, timeout=10)
                    self.assertEqual(result.returncode, 0 if valid else 1, result.stderr)
                    if not valid:
                        self.assertIn("alerts.webhook", result.stderr)
                        self.assertNotIn("https://", result.stderr)


if __name__ == "__main__":
    unittest.main()
