"""Controlled Claude probes and their effects on inference routing."""
import asyncio
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import rotator as R


class ProbeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        state = {"active_account": "a", "accounts": {}, "events": []}
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        patches = patch.multiple(R, STATE=state, ACCOUNTS={"a": {"token": "fake"}}, PROVIDERS={},
                                 DEVICE_BY_KEY={"fake-key": "device"}, DEVICE_GRANTS={},
                                 DEVICE_PIN_OVERRIDES={}, save_state=Mock(), REFRESH_IDLE_S=1800,
                                 _REFRESH_TRIED={}, _CONFIRM_NEXT={}, PROBE_TIMEOUT_S=0.1,
                                 AUDIT_PATH=Path(scratch.name) / "audit.jsonl")
        patches.start()
        self.addCleanup(patches.stop)
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=R.app), base_url="http://proxy",
                                       headers={"authorization": "Bearer fake-key"})
        self.addAsyncCleanup(self.client.aclose)

    def upstream(self, handler):
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://upstream")
        p = patch.object(R, "client", client)
        p.start()
        self.addCleanup(p.stop)
        self.addAsyncCleanup(client.aclose)

    async def infer(self):
        return await self.client.post("/v1/messages", json={"model": "claude-opus-5"})

    async def test_confirmation_does_not_delay_the_client_and_retries_a_transport_failure(self):
        R.STATE["accounts"]["a"] = {"auth_failures": 2}
        now = time.time()
        seen, release, retried = asyncio.Event(), asyncio.Event(), asyncio.Event()
        count = 0

        async def upstream(req):
            nonlocal count
            if json.loads(req.content)["model"] == R.REFRESH_MODEL:
                count += 1
                if count == 1:
                    seen.set()
                    await release.wait()
                    raise httpx.ReadError("fake transport failure")
                retried.set()
            return httpx.Response(401, json={})

        self.upstream(upstream)
        with patch.object(R.time, "time", return_value=now) as clock:
            first = asyncio.create_task(self.infer())
            try:
                await asyncio.wait_for(seen.wait(), 1)
                self.assertEqual((await asyncio.wait_for(asyncio.shield(first), 0.05)).status_code, 401)
            finally:
                release.set()
                await first
            while "a" in R._PROBING_ACCOUNTS:
                await asyncio.sleep(0)
            clock.return_value = now + 10
            self.assertEqual((await self.infer()).status_code, 401)
            await asyncio.wait_for(retried.wait(), 1)
            while "a" in R._PROBING_ACCOUNTS:
                await asyncio.sleep(0)
            self.assertTrue(R.STATE["accounts"]["a"]["auth_failed"])

    async def test_an_answered_confirmation_waits_the_normal_interval(self):
        R.STATE["accounts"]["a"] = {"auth_failures": 2}
        now = time.time()
        probes = 0

        async def upstream(req):
            nonlocal probes
            if json.loads(req.content)["model"] == R.REFRESH_MODEL:
                probes += 1
                return httpx.Response(200, json={})
            return httpx.Response(401, json={})  # e.g. a client without the oauth beta

        async def infer_and_settle():
            self.assertEqual((await self.infer()).status_code, 401)
            await asyncio.gather(*R._CONFIRM_TASKS.values())

        self.upstream(upstream)
        with patch.object(R.time, "time", return_value=now) as clock:
            await infer_and_settle()
            self.assertEqual(probes, 1)
            clock.return_value = now + 10
            for _ in range(3):
                await infer_and_settle()
            await R.refresh_idle_accounts()
            self.assertEqual(probes, 1, "no second confirmation within the normal interval")
            clock.return_value = now + R.AUTH_PROBE_S + 10
            await infer_and_settle()
            self.assertEqual(probes, 2)

    async def test_ordinary_idle_refresh_can_outlast_the_auth_deadline(self):
        async def upstream(_):
            await asyncio.sleep(0.03)
            return httpx.Response(200, headers={"anthropic-ratelimit-unified-7d-utilization": "0.42"})

        self.upstream(upstream)
        with patch.object(R, "PROBE_TIMEOUT_S", 0.01):
            await R.refresh_idle_accounts()
        self.assertEqual(R.STATE["accounts"]["a"]["util_7d"], 0.42)

    async def test_ordinary_idle_refresh_has_its_own_deadline(self):
        async def upstream(_):
            await asyncio.sleep(5)
            return httpx.Response(200)

        self.upstream(upstream)
        with patch.object(R, "REFRESH_PROBE_TIMEOUT_S", 0.05, create=True):
            await asyncio.wait_for(R.refresh_idle_accounts(), 1)
        self.assertNotIn("a", R._PROBING_ACCOUNTS)

    async def test_saves_run_while_a_probe_sweep_is_pending(self):
        started, cancelled = [], asyncio.Event()

        async def sweep():
            started.append(1)
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        sleeps = []

        async def sleep(_seconds):
            sleeps.append(1)
            if len(sleeps) == 2:
                raise asyncio.CancelledError

        steps = {name: Mock(__name__=name) for name in (
            "record_history", "record_runway", "flush_state", "save_rollup", "save_quotas",
            "save_quota_history", "save_ratelimit_headers", "save_storage_errors")}
        with patch.multiple(R, refresh_idle_accounts=sweep, LAST_LOOP_OK=None, REFRESH_SWEEP_WAIT_S=0.01,
                            create=True, **steps), patch.object(R.asyncio, "sleep", sleep):
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(R.refresh_loop(), 2)
            self.assertEqual(steps["flush_state"].call_count, 2)
            self.assertEqual(len(started), 1, "a pending sweep is not started again")
            self.assertIsNotNone(R.LAST_LOOP_OK)
            await asyncio.wait_for(cancelled.wait(), 1)

    async def test_metadata_success_leaves_auth_rejection_in_place_until_inference(self):
        info = {"auth_failed": True, "auth_failures": 3, "last_401_at": time.time() - 10}
        R.STATE["accounts"]["a"] = info
        self.upstream(lambda _: httpx.Response(200, json={}))
        self.assertEqual((await self.client.get("/v1/models")).status_code, 200)
        self.assertTrue(info.get("auth_failed"))
        self.assertEqual((await self.infer()).status_code, 200)
        self.assertFalse(info.get("auth_failed"))

    async def test_probe_cycle_waits_for_its_siblings_after_one_throws(self):
        R.ACCOUNTS["b"] = {}
        entered, release = asyncio.Event(), asyncio.Event()

        async def probe(name, **_):
            if name == "a":
                raise ValueError("fake probe failure")
            entered.set()
            await release.wait()

        with patch.object(R, "probe_account", probe):
            sweep = asyncio.create_task(R.refresh_idle_accounts())
            try:
                await asyncio.wait_for(entered.wait(), 1)
                await asyncio.sleep(0)
                await asyncio.sleep(0)
                self.assertFalse(sweep.done())
            finally:
                release.set()
                with self.assertRaises(ValueError):
                    await sweep


if __name__ == "__main__":
    unittest.main()
