"""The panel PIN code: its hash, the 5-minute unlock, the throttle, and the panel writes it gates."""
import base64
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import Mock, patch

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import rotator as R

PIN = "246810"


def pin_hash(pin=PIN, iterations=1000, salt=b"fake-salt-16-byt"):
    digest = hashlib.pbkdf2_hmac("sha256", pin.encode(), salt, iterations)
    return f"pbkdf2_sha256${iterations}${base64.b64encode(salt).decode()}${base64.b64encode(digest).decode()}"


def stored(pin=PIN):
    """The parsed hash, with a low iteration count that only a test may use."""
    iterations, salt, digest = pin_hash(pin).split("$")[1:]
    return int(iterations), base64.b64decode(salt), base64.b64decode(digest)


JSON = {"content-type": "application/json"}


class Gateway(unittest.IsolatedAsyncioTestCase):
    pin = stored()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.audit = Path(self.tmp.name) / "audit.jsonl"
        self.state = {"active_account": "a", "events": [], "accounts": {"a": {}, "b": {}}}
        self.patches = [patch.multiple(
            R, PANEL_PIN=self.pin, UNLOCKS={}, PIN_THROTTLE=R.PinThrottle(),
            AUDIT_PATH=self.audit, STATE=self.state, ACCOUNTS={"a": {}, "b": {}}, PANEL_TAILNET=False,
            DEVICE_BY_KEY={"fake-key-1": "laptop", "fake-key-2": "desk"}, DEVICE_GRANTS={},
            DEVICE_PIN_OVERRIDES={}, PROVIDERS={}, HISTORY=[], save_state=Mock()),
            patch.dict(R.CFG, {"devices": {"laptop": "fake-key-1", "desk": "fake-key-2"}, "account_pins": {},
                               "api_key_pins": {}, "configured_accounts": {"a", "b"}})]
        for p in self.patches:
            p.start()
        self.clients = []

    async def asyncTearDown(self):
        for client in self.clients:
            await client.aclose()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    def client(self, key="fake-key-1", base="http://proxy", cookies=None, **headers):
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=R.app), base_url=base, cookies=cookies,
                                   headers=({"Authorization": f"Bearer {key}"} if key else {}) | headers)
        self.clients.append(client)
        return client

    async def unlock(self, client, pin=PIN, **headers):
        return await client.post("/rotate/unlock", content=json.dumps({"pin": pin}), headers=JSON | headers)

    def audit_rows(self):
        return [json.loads(line) for line in self.audit.read_text().splitlines()] if self.audit.exists() else []


class HashTests(unittest.TestCase):
    def test_parse_and_verify(self):
        parsed = R.parse_panel_pin_hash(pin_hash(iterations=R.PANEL_PIN_ITERATIONS_MIN))
        self.assertTrue(R.panel_pin_matches(PIN, parsed))
        self.assertFalse(R.panel_pin_matches("246811", parsed))
        with patch.object(R.hmac, "compare_digest", wraps=R.hmac.compare_digest) as compare:
            R.panel_pin_matches(PIN, parsed)
        compare.assert_called_once()

    def test_malformed_hashes_are_refused(self):
        good = pin_hash(iterations=R.PANEL_PIN_ITERATIONS_MIN)
        for bad in (None, 123456, "", PIN, good.replace("pbkdf2_sha256", "md5"), pin_hash(iterations=1000),
                    good.rsplit("$", 1)[0] + "$" + base64.b64encode(b"short").decode(), good + "$extra",
                    good.replace(good.split("$")[2], "not*base64")):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                R.parse_panel_pin_hash(bad)

    def test_gateway_refuses_a_malformed_configured_hash(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config, state = root / "config.json", root / "state.json"
            (root / "fake-account").write_text("fake")
            fake = {"accounts": [{"name": "fixture", "token_file": "fake-account"}], "devices": {"test": "fake"}}
            env = dict(os.environ, CLAUDE_ROTATE_CONFIG=str(config), CLAUDE_ROTATE_STATE=str(state),
                       CLAUDE_ROTATE_AUDIT=str(root / "audit.jsonl"))
            for value, valid in ((pin_hash(iterations=R.PANEL_PIN_ITERATIONS_MIN), True), ("fake", False)):
                with self.subTest(valid=valid):
                    config.write_text(json.dumps(fake | {"panel_pin_hash": value}))
                    result = subprocess.run([sys.executable, str(ROOT / "rotator.py"), "--check-config"], env=env,
                                            text=True, capture_output=True, timeout=10)
                    self.assertEqual(result.returncode, 0 if valid else 1, result.stderr)
                    if not valid:
                        self.assertIn("panel_pin_hash", result.stderr)


class UnlockTests(Gateway):
    async def test_unlock_sets_a_five_minute_cookie_bound_to_the_identity(self):
        laptop = self.client()
        before = time.time()
        r = await self.unlock(laptop)
        self.assertEqual(r.status_code, 200, r.text)
        cookie = r.headers["set-cookie"]
        for flag in ("HttpOnly", "SameSite=strict", "Path=/rotate", "Max-Age=300"):
            self.assertIn(flag, cookie)
        self.assertNotIn("Secure", cookie)
        token = laptop.cookies[R.UNLOCK_COOKIE]
        identity, until = R.UNLOCKS[token]
        self.assertEqual(identity, "device:laptop")
        self.assertAlmostEqual(until, before + 300, delta=2)
        self.assertEqual(self.audit_rows()[-1]["admin"], "panel_unlocked")

        auto = {"content": b'{"auto": true}', "headers": JSON}
        self.assertEqual((await laptop.post("/rotate/switch", **auto)).status_code, 200)
        self.assertEqual(R.UNLOCKS[token][1], until, "the unlock is fixed, not sliding")
        desk = self.client("fake-key-2", cookies={R.UNLOCK_COOKIE: token})
        r = await desk.post("/rotate/switch", **auto)
        self.assertEqual((r.status_code, r.json()["reason"]), (401, "locked"), "another identity cannot use it")
        R.UNLOCKS[token] = (identity, time.time() - 1)
        r = await laptop.post("/rotate/switch", **auto)
        self.assertEqual((r.status_code, r.json()["reason"]), (401, "locked"), "the unlock expires")

    async def test_switch_can_name_one_family_route(self):
        laptop = self.client()
        self.assertEqual((await self.unlock(laptop)).status_code, 200)
        post = lambda body: laptop.post("/rotate/switch", content=json.dumps(body).encode(), headers=JSON)
        manual = lambda: {f: R.family_route(f)["manual_account"] for f in R.MODEL_FAMILIES}
        self.assertEqual((await post({"auto": True})).status_code, 200)
        r = await post({"account": "b", "family": "fable"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(manual(), {"default": None, "fable": "b"}, "only the named route is picked")
        self.assertEqual(R.active_route_account("fable"), "b")
        r = await post({"account": "a", "family": "default"})
        self.assertEqual(manual(), {"default": "a", "fable": "b"})
        self.assertEqual((await post({"auto": True, "family": "fable"})).status_code, 200)
        self.assertEqual(manual(), {"default": "a", "fable": None}, "auto with a family frees that route only")
        self.assertEqual((await post({"account": "b"})).status_code, 200)
        self.assertEqual(manual(), {"default": "b", "fable": "b"}, "without a family both routes move, as before")
        self.assertEqual((await post({"account": "a", "family": "opus"})).status_code, 400)

    async def test_tailnet_identity_and_secure_cookie_over_https(self):
        R.PANEL_TAILNET = True
        alice = self.client(None, base="https://proxy", **{"tailscale-user-login": "alice@example.com"})
        r = await self.unlock(alice)
        self.assertIn("Secure", r.headers["set-cookie"])
        token = alice.cookies[R.UNLOCK_COOKIE]
        self.assertEqual(R.UNLOCKS[token][0], "tailnet:alice@example.com")
        served = self.client(None, **{"tailscale-user-login": "alice@example.com", "x-forwarded-proto": "https"})
        self.assertIn("Secure", (await self.unlock(served)).headers["set-cookie"])
        bob = self.client(None, cookies={R.UNLOCK_COOKIE: token}, **{"tailscale-user-login": "bob@example.com"})
        r = await bob.post("/rotate/switch", content=b'{"auto": true}', headers=JSON)
        self.assertEqual(r.status_code, 401)

    async def test_five_wrong_codes_lock_out_that_identity_for_15_minutes(self):
        laptop, desk = self.client(), self.client("fake-key-2")
        with redirect_stderr(io.StringIO()) as logs:
            codes = [(await self.unlock(laptop, "000000")).status_code for _ in range(4)]
            fifth = await self.unlock(laptop, "000000")
        self.assertEqual(codes, [401] * 4)
        self.assertEqual((fifth.status_code, fifth.json()["reason"]), (429, "throttled"))
        self.assertAlmostEqual(R.PIN_THROTTLE.locked["device:laptop"], time.time() + 900, delta=5)
        self.assertIn("panel PIN code", logs.getvalue())
        r = await self.unlock(laptop)
        self.assertEqual((r.status_code, r.json()["reason"]), (429, "throttled"), "even the right code")
        self.assertNotIn(R.UNLOCK_COOKIE, laptop.cookies)
        self.assertEqual((await self.unlock(desk)).status_code, 200, "another identity is not locked out")
        rows = [(row["admin"], row.get("scope")) for row in self.audit_rows()]
        self.assertEqual(rows, [("panel_unlock_failed", None)] * 5 + [("panel_pin_locked", "device:laptop"),
                                                                       ("panel_unlocked", None)])
        self.assertEqual(self.state["events"][-1]["type"], "panel_pin_locked")
        R.PIN_THROTTLE.locked["device:laptop"] = time.time() - 1  # the 15 minutes have passed
        self.assertEqual((await self.unlock(laptop)).status_code, 200)
        self.assertNotIn("device:laptop", R.PIN_THROTTLE.failures)

    async def test_wrong_codes_spread_over_identities_hit_a_global_ceiling(self):
        R.PANEL_TAILNET = True
        users = [self.client(None, **{"tailscale-user-login": f"user{n}@example.com"}) for n in range(6)]
        with redirect_stderr(io.StringIO()):
            for user in users[:4]:
                codes = [(await self.unlock(user, "000000")).status_code for _ in range(5)]
                self.assertEqual(codes[:4], [401] * 4)
            r = await self.unlock(users[4])
        self.assertEqual((r.status_code, r.json()["reason"]), (429, "throttled"), "20 wrong codes lock everyone out")
        self.assertAlmostEqual(R.PIN_THROTTLE.everyone_until, time.time() + 900, delta=5)
        self.assertEqual([row.get("scope") for row in self.audit_rows() if row["admin"] == "panel_pin_locked"][-1], "all")
        R.PIN_THROTTLE.everyone_until = time.time() - 1
        self.assertEqual((await self.unlock(users[5])).status_code, 200)

    def test_failures_older_than_15_minutes_do_not_count(self):
        throttle, now = R.PinThrottle(), time.time()
        for _ in range(4):
            self.assertIsNone(throttle.failed("device:laptop", now - 901))
        self.assertIsNone(throttle.failed("device:laptop", now))
        self.assertEqual(throttle.locked_until("device:laptop", now), 0)
        throttle = R.PinThrottle()
        throttle.failed("device:desk", now - 901)
        throttle.failed("tailnet:bob@example.com", now)
        self.assertEqual(set(throttle.failures), {"tailnet:bob@example.com"}, "stale identities are pruned")
        self.assertEqual(len(throttle.recent), 1)

    async def test_unlock_refusals(self):
        laptop = self.client()
        self.assertEqual((await self.unlock(self.client("unknown-key"))).status_code, 401)
        self.assertEqual((await self.unlock(laptop, **{"sec-fetch-site": "cross-site"})).status_code, 403)
        r = await laptop.post("/rotate/unlock", content=json.dumps({"pin": PIN}), headers={"content-type": "text/plain"})
        self.assertEqual(r.status_code, 403)
        for body in (b"[]", b'{"pin": 246810}', b"{"):
            r = await laptop.post("/rotate/unlock", content=body, headers=JSON)
            self.assertEqual(r.status_code, 400, body)
        self.assertEqual(R.PIN_THROTTLE.failures, {}, "malformed requests are not guesses")
        R.PANEL_PIN = None
        r = await self.unlock(laptop)
        self.assertEqual((r.status_code, r.json()["reason"]), (403, "no_pin"))
        self.assertIn("claude-rotate-admin set-panel-pin", r.json()["error"])


class PanelWriteTests(Gateway):
    writes = (("/rotate/switch", {"auto": True}),
              ("/rotate/device-pin", {"device": "laptop", "account_pin": None}))

    async def test_every_panel_write_needs_an_unlock(self):
        laptop = self.client()
        for path, body in self.writes:
            with self.subTest(path=path):
                r = await laptop.post(path, content=json.dumps(body), headers=JSON)
                self.assertEqual((r.status_code, r.json()["reason"]), (401, "locked"))
                self.assertIn("PIN code", r.json()["error"])
        self.assertEqual(R.DEVICE_PIN_OVERRIDES, {})
        await self.unlock(laptop)
        for path, body in self.writes:
            with self.subTest(path=path):
                r = await laptop.post(path, content=json.dumps(body), headers=JSON)
                self.assertEqual(r.status_code, 200, r.text)
                cross = await laptop.post(path, content=json.dumps(body), headers=JSON | {"sec-fetch-site": "cross-site"})
                self.assertEqual(cross.status_code, 403)
                self.assertEqual((await self.client("unknown").post(path, json=body)).status_code, 401)

    async def test_without_a_configured_pin_code_panel_writes_fail_closed(self):
        R.PANEL_PIN = None
        laptop = self.client()
        R.UNLOCKS["fake-token"] = ("device:laptop", time.time() + 300)
        laptop.cookies.set(R.UNLOCK_COOKIE, "fake-token")
        for path, body in self.writes:
            with self.subTest(path=path):
                r = await laptop.post(path, content=json.dumps(body), headers=JSON)
                self.assertEqual((r.status_code, r.json()["reason"]), (403, "no_pin"))
                self.assertIn("claude-rotate-admin set-panel-pin", r.json()["error"])
        self.assertEqual(R.DEVICE_PIN_OVERRIDES, {})
        status = (await laptop.get("/rotate/status")).json()
        self.assertIs(status["panel_pin_configured"], False)

    async def test_admin_records_stay_out_of_usage_figures(self):
        laptop = self.client()
        await self.unlock(laptop, "000000")
        await self.unlock(laptop)
        with patch.object(R, "_AUDIT_CACHE", {"offset": 0, "sig": b"", "records": R.deque()}):
            stats = R.aggregate_audit()
        self.assertEqual(stats["by_device"], {})
        records = [json.loads(line) for line in self.audit.read_text().splitlines()]
        cache = R.quota_rate.QuotaCache({"a"}, set(), {}, 5, "", 0)
        cache.now = time.time() + 60
        for record in records:
            cache.ingest_audit(record)
        self.assertIsNone(cache.earliest, "quota-rate audit coverage starts at a request, not an admin record")


if __name__ == "__main__":
    unittest.main()
