"""Runway per provider and model family: burn rate, reset handling, device shares and alerts."""
from collections import deque
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import rotator as R

WEEK = 7 * 86400


def reading(utilization, reset):
    return {"utilization": utilization, "reset": reset}


class RunwayTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.now = time.time()
        self.state = {"active_account": "a", "events": [], "accounts": {
            "a": {"claims": {"7d": reading(0.2, self.now + WEEK / 2), "7d_oi": reading(0.5, self.now + 3600)}},
            "b": {"claims": {"7d": reading(0.5, self.now + WEEK / 3)}},
        }}
        codex = Mock(spec=R.providers.OpenAISiwc)
        codex.quotas = {"codex": {
            "primary": {"used_percent": 10, "window_minutes": 300, "resets_at": self.now + 3600},
            "secondary": {"used_percent": 40, "window_minutes": 10080, "resets_at": self.now + 2 * 86400}}}
        codex.status.return_value = {"state": "ok"}
        self.codex = codex
        patches = patch.multiple(R, STATE=self.state, ACCOUNTS={"a": {}, "b": {}}, PROVIDERS={"chatgpt": codex},
                                 RUNWAY_SAMPLES=deque(), RUNWAY_SEEN={}, RUNWAY_SPENT={}, RUNWAY_BURNS=deque())
        patches.start()
        self.addCleanup(patches.stop)

    def set_util(self, account, claim, utilization, reset=None):
        current = self.state["accounts"][account]["claims"][claim]
        self.state["accounts"][account]["claims"][claim] = reading(utilization, reset or current["reset"])

    def test_burn_rate_minutes_left_and_next_reset(self):
        R.record_runway(self.now)
        self.assertIn("collecting", R.runway_report(self.now + 300)["anthropic"]["default"]["note"])
        self.set_util("a", "7d", 0.3)
        self.set_util("a", "7d_oi", 0.6)
        self.codex.quotas["codex"]["secondary"]["used_percent"] = 46
        R.record_runway(self.now + 1200)
        report = R.runway_report(self.now + 1200)
        default = report["anthropic"]["default"]
        # 10 % of one weekly quota in 20 minutes; 70 % + 50 % left.
        self.assertEqual(default["rate_per_hour"], 30.0)
        self.assertEqual(default["left_percent"], 120.0)
        self.assertEqual(default["minutes_left"], 240)
        self.assertEqual(default["next_reset"], self.now + WEEK / 3)
        self.assertEqual(default["accounts"], 2)
        fable = report["anthropic"]["fable"]
        # b has no Fable reading yet: its allowance counts as full and unknown, so 7d binds.
        self.assertEqual((fable["claim"], fable["minutes_left"]), ("7d", 240))
        self.assertEqual(fable["claims"]["7d_oi"]["minutes_left"], 280)
        self.assertEqual(fable["claims"]["7d_oi"]["unknown_accounts"], 1)
        self.assertEqual(fable["claims"]["7d_oi"]["next_reset"], self.now + 3600)
        codex = report["chatgpt"]["codex"]
        self.assertEqual((codex["minutes_left"], codex["next_reset"], codex["window_minutes"]),
                         (180, self.now + 2 * 86400, 10080))

    def test_each_family_reports_its_binding_claim(self):
        accounts = self.state["accounts"]
        accounts["a"]["claims"].update({"7d_oi": reading(0.1, self.now + 86400), "5h": reading(0.5, self.now + 3 * 3600)})
        accounts["b"]["claims"]["5h"] = reading(0.2, self.now + 3 * 3600)
        R.record_runway(self.now)
        self.set_util("a", "7d", 0.3)
        self.set_util("a", "7d_oi", 0.12)
        self.set_util("a", "5h", 0.7)
        R.record_runway(self.now + 1200)
        claude = R.runway_report(self.now + 1200)["anthropic"]
        # 5h: 20 % in 20 minutes with 110 % left; 7d: 240 minutes; 7d_oi: 6 %/h with 188 % left.
        self.assertEqual((claude["default"]["claim"], claude["default"]["minutes_left"]), ("5h", 110))
        self.assertEqual(claude["default"]["next_reset"], self.now + 3 * 3600)
        self.assertEqual(set(claude["default"]["claims"]), {"7d", "5h"})
        # The 5h window stops Fable too.
        self.assertEqual((claude["fable"]["claim"], claude["fable"]["minutes_left"]), ("5h", 110))
        self.assertEqual(claude["fable"]["claims"]["7d_oi"]["minutes_left"], 1880)  # b's allowance unknown
        self.assertEqual(set(claude["fable"]["claims"]), {"7d_oi", "7d", "5h"})

    def test_a_claim_that_resets_first_does_not_bind(self):
        accounts = self.state["accounts"]
        accounts["a"]["claims"]["5h"] = reading(0.5, self.now + 1800)
        accounts["b"]["claims"]["5h"] = reading(0.2, self.now + 1800)
        accounts["b"]["claims"]["7d_oi"] = reading(0.5, self.now + 86400)
        R.record_runway(self.now)
        self.set_util("a", "7d", 0.3)
        self.set_util("a", "5h", 0.7)
        R.record_runway(self.now + 1200)
        with patch.object(R, "api_cost", side_effect=[1.0, 1.0]):
            R.note_burn({"device": "laptop", "model": "claude-opus-5"}, self.now + 1200)
            R.note_burn({"device": "ci", "model": "claude-fable-5"}, self.now + 1200)
        default = R.runway_report(self.now + 1200)["anthropic"]["default"]
        # 5h runs out in 110 minutes but resets in 10: the weekly claim binds.
        self.assertTrue(default["claims"]["5h"]["relieved"])
        self.assertEqual((default["claim"], default["minutes_left"], default["relieved"]), ("7d", 240, False))
        self.assertEqual(default["devices"], {"laptop": 0.5, "ci": 0.5})

        def low(threshold):
            with patch.multiple(R, ALERT_CFG={"runway_low_minutes": threshold, "missing_quota_headers_after": 5},
                                STORAGE_ERRORS={}, LAST_LOOP_OK=self.now + 1200):
                return {key: value for key, value in R.webhook_alerts(self.now + 1200).items()
                        if key[0] == "runway_low"}

        alerts = low(300)
        self.assertEqual(set(alerts), {("runway_low", "anthropic/default"), ("runway_low", "anthropic/fable")})
        self.assertEqual(alerts["runway_low", "anthropic/default"]["claim"], "7d")
        self.assertEqual(low(200), {})

    def test_when_every_claim_resets_first_the_soonest_is_reported_relieved(self):
        for name in ("a", "b"):
            claims = self.state["accounts"][name]["claims"]
            claims["7d"] = reading(claims["7d"]["utilization"], self.now + 3600)
            claims["5h"] = reading(0.5 if name == "a" else 0.2, self.now + 1800)
        R.record_runway(self.now)
        self.set_util("a", "7d", 0.3)
        self.set_util("a", "5h", 0.7)
        R.record_runway(self.now + 1200)
        default = R.runway_report(self.now + 1200)["anthropic"]["default"]
        self.assertEqual((default["claim"], default["minutes_left"], default["relieved"]), ("5h", 110, True))

    def test_a_new_window_counts_its_usage_and_a_rejected_token_leaves_the_pool(self):
        R.record_runway(self.now)
        self.set_util("b", "7d", 0.05, self.now + WEEK)  # b's week reset and it spent 5 % since
        R.record_runway(self.now + 1200)
        default = R.runway_report(self.now + 1200)["anthropic"]["default"]
        self.assertEqual(default["rate_per_hour"], 15.0)
        self.state["accounts"]["b"]["auth_failed"] = True
        default = R.runway_report(self.now + 1200)["anthropic"]["default"]
        self.assertEqual((default["accounts"], default["left_percent"]), (1, 80.0))

    def test_a_rise_after_a_stale_reading_is_not_charged_to_the_window(self):
        for seen_at, rate in ((self.now - 3600, 0.0), (self.now - 60, 30.0)):
            with self.subTest(seen_at=seen_at):
                R.RUNWAY_SAMPLES.clear(), R.RUNWAY_SEEN.clear(), R.RUNWAY_SPENT.clear()
                self.state["accounts"]["a"]["claims"]["7d"] = reading(0.2, self.now + WEEK / 2) | {"seen_at": seen_at}
                R.record_runway(self.now)
                # Usage outside the gateway, seen once traffic returns.
                self.state["accounts"]["a"]["claims"]["7d"] = reading(0.3, self.now + WEEK / 2) | {
                    "seen_at": self.now + 1200}
                R.record_runway(self.now + 1200)
                self.assertEqual(R.runway_report(self.now + 1200)["anthropic"]["default"]["rate_per_hour"], rate)

    def test_no_burn_and_no_readings(self):
        R.record_runway(self.now)
        report = R.runway_report(self.now + 1200)
        self.assertIsNone(report["anthropic"]["default"]["minutes_left"])
        self.assertIn("no measurable burn", report["anthropic"]["default"]["note"])
        self.state["accounts"] = {}
        report = R.runway_report(self.now + 1200)
        self.assertEqual(report["anthropic"]["default"]["accounts"], 2)
        self.assertIn("no quota readings", report["anthropic"]["default"]["note"])

    def test_device_shares_follow_cost_within_the_window(self):
        records = [({"device": "laptop", "model": "claude-opus-5"}, 3.0),
                   ({"device": "ci", "model": "claude-opus-5"}, 1.0),
                   ({"device": "ci", "model": "claude-fable-5"}, 2.0),
                   ({"device": "laptop", "provider": "chatgpt", "model": "gpt-5"}, 0.0)]
        with patch.object(R, "api_cost", side_effect=[cost for _, cost in records]):
            for rec, _ in records:
                R.note_burn(rec, self.now)
        # A request paid with an API key spends no subscription quota.
        R.note_burn({"device": "keyed", "provider": "chatgpt", "model": "gpt-5", "api_key_set": "work"}, self.now)
        R.RUNWAY_BURNS.appendleft((self.now - 2000, ("anthropic", "default"), "old", 50.0))
        self.state["accounts"]["b"]["claims"]["7d_oi"] = reading(0.9, self.now + 3600)
        report = R.runway_report(self.now)
        # The default family binds on 7d, which every Claude request spends; Fable on 7d_oi.
        self.assertEqual(report["anthropic"]["default"]["claim"], "7d")
        self.assertEqual(report["anthropic"]["default"]["devices"], {"laptop": 0.5, "ci": 0.5})
        self.assertEqual(report["anthropic"]["fable"]["claim"], "7d_oi")
        self.assertEqual(report["anthropic"]["fable"]["devices"], {"ci": 1.0})
        self.assertEqual(report["chatgpt"]["codex"]["devices"], {"laptop": 1.0})  # no cost: by request count

    def test_runway_low_alert_respects_threshold_and_an_earlier_reset(self):
        self.set_util("a", "7d_oi", 0.5, self.now + 86400)
        self.state["accounts"]["b"]["claims"]["7d_oi"] = reading(1.0, self.now + 86400)
        R.record_runway(self.now)
        self.set_util("a", "7d", 0.3)
        self.set_util("a", "7d_oi", 0.6)
        R.record_runway(self.now + 1200)

        def alerts():
            with patch.multiple(R, ALERT_CFG={"runway_low_minutes": 100, "missing_quota_headers_after": 5},
                                STORAGE_ERRORS={}, LAST_LOOP_OK=self.now + 1200):
                return {key: value for key, value in R.webhook_alerts(self.now + 1200).items()
                        if key[0] == "runway_low"}

        # Fable has 80 minutes left and resets tomorrow; default has 240 minutes.
        low = alerts()
        self.assertEqual(set(low), {("runway_low", "anthropic/fable")})
        self.assertEqual((low["runway_low", "anthropic/fable"]["minutes_left"],
                          low["runway_low", "anthropic/fable"]["family"]), (80, "fable"))
        self.set_util("a", "7d_oi", 0.6, self.now + 3600)  # a reset in 40 minutes comes first
        self.assertEqual(alerts(), {})

    def test_runway_low_waits_while_a_member_is_unknown(self):
        self.set_util("a", "7d_oi", 0.5, self.now + 86400)
        R.record_runway(self.now)
        self.set_util("a", "7d_oi", 0.9)  # 40 % in 20 minutes on the one account with a reading
        R.record_runway(self.now + 1200)

        def low():
            with patch.multiple(R, ALERT_CFG={"runway_low_minutes": 100, "missing_quota_headers_after": 5},
                                STORAGE_ERRORS={}, LAST_LOOP_OK=self.now + 1200):
                return {key for key in R.webhook_alerts(self.now + 1200) if key[0] == "runway_low"}

        fable = R.runway_report(self.now + 1200)["anthropic"]["fable"]
        self.assertEqual((fable["claim"], fable["minutes_left"], fable["unknown_accounts"]), ("7d_oi", 55, 1))
        self.assertEqual(low(), set())
        self.state["accounts"]["b"]["claims"]["7d_oi"] = reading(0.9, self.now + 86400)
        self.assertEqual(low(), {("runway_low", "anthropic/fable")})

    def test_runway_low_has_hysteresis_and_survives_idle(self):
        key = ("runway_low", "anthropic/fable")

        def low(minutes, opened, reset=None):
            reset = reset or self.now + 86400
            entry = {"minutes_left": minutes, "next_reset": reset, "unknown_accounts": 0,
                     "relieved": minutes is not None and reset <= self.now + minutes * 60}
            with patch.object(R, "runway_report", return_value={"anthropic": {"fable": entry}}), \
                    patch.multiple(R, ALERT_CFG={"runway_low_minutes": 100, "missing_quota_headers_after": 5},
                                   STORAGE_ERRORS={}, LAST_LOOP_OK=self.now):
                return key in R.webhook_alerts(self.now, opened={key: {}} if opened else {})

        self.assertEqual([low(80, False), low(120, False)], [True, False])
        # Open: clears above 150 minutes or when a reset comes first, not while idle or collecting.
        self.assertEqual([low(120, True), low(149, True), low(None, True), low(160, True)], [True, True, True, False])
        self.assertFalse(low(50, True, reset=self.now + 600))

    def test_an_account_that_cannot_serve_the_family_is_not_unknown(self):
        self.set_util("a", "7d_oi", 0.5, self.now + 86400)
        # b has no Fable reading and is blocked for Fable until a quota reset tomorrow.
        self.state["accounts"]["b"]["blocks_by_family"] = {
            "fable": {"until": self.now + 86400, "reason": "rejected", "quota": True}}
        R.record_runway(self.now)
        self.set_util("a", "7d_oi", 0.9)
        R.record_runway(self.now + 1200)
        oi = R.runway_report(self.now + 1200)["anthropic"]["fable"]["claims"]["7d_oi"]
        self.assertEqual((oi["unknown_accounts"], oi["left_percent"], oi["minutes_left"]), (0, 10.0, 5))
        with patch.multiple(R, ALERT_CFG={"runway_low_minutes": 100, "missing_quota_headers_after": 5},
                            STORAGE_ERRORS={}, LAST_LOOP_OK=self.now + 1200):
            self.assertIn(("runway_low", "anthropic/fable"), R.webhook_alerts(self.now + 1200))
        # A five-minute block after a burst or an unexplained rejection does not settle it.
        for reason in ("repeated_429", "rejected"):
            self.state["accounts"]["b"]["blocks_by_family"] = {"fable": {"until": self.now + 1500, "reason": reason}}
            oi = R.runway_report(self.now + 1200)["anthropic"]["fable"]["claims"]["7d_oi"]
            self.assertEqual(oi["unknown_accounts"], 1, reason)

    def test_an_open_runway_low_clears_after_its_reset_or_a_refill_while_idle(self):
        key = ("runway_low", "anthropic/fable")

        def still_open(recorded, left, minutes=None):
            claim = {"minutes_left": minutes, "next_reset": self.now + 86400, "left_percent": left, "relieved": False}
            entry = claim | {"claim": "7d_oi", "claims": {"7d_oi": claim}}
            with patch.object(R, "runway_report", return_value={"anthropic": {"fable": entry}}), \
                    patch.multiple(R, ALERT_CFG={"runway_low_minutes": 100, "missing_quota_headers_after": 5},
                                   STORAGE_ERRORS={}, LAST_LOOP_OK=self.now):
                return key in R.webhook_alerts(self.now, opened={key: recorded})

        opened_at = {"claim": "7d_oi", "next_reset": self.now + 600, "left_percent": 10.0, "minutes_left": 20}
        self.assertTrue(still_open(opened_at, 10.0), "idle alone keeps it open")
        self.assertFalse(still_open(opened_at | {"next_reset": self.now - 1}, 10.0), "its reset has passed")
        self.assertFalse(still_open(opened_at, 60.0), "more quota left than when it opened")
        self.assertTrue(still_open({"minutes_left": 20}, 60.0), "an alert from before this record keeps the old rule")
        # Under burn the estimate decides: one account's 5h window reset, but the claim still
        # runs out within the threshold.
        on_5h = {"claim": "5h", "next_reset": self.now - 1, "left_percent": 10.0, "minutes_left": 20}
        claim = {"minutes_left": 50, "next_reset": self.now + 3 * 3600, "left_percent": 60.0, "relieved": False}
        entry = claim | {"claim": "5h", "claims": {"5h": claim}}
        with patch.object(R, "runway_report", return_value={"anthropic": {"fable": entry}}), \
                patch.multiple(R, ALERT_CFG={"runway_low_minutes": 100, "missing_quota_headers_after": 5},
                               STORAGE_ERRORS={}, LAST_LOOP_OK=self.now):
            self.assertIn(key, R.webhook_alerts(self.now, opened={key: on_5h}))

    def test_an_opening_runway_low_records_its_claim_reset_and_quota_left(self):
        self.set_util("a", "7d_oi", 0.5, self.now + 86400)
        self.state["accounts"]["b"]["claims"]["7d_oi"] = reading(1.0, self.now + 86400)
        R.record_runway(self.now)
        self.set_util("a", "7d_oi", 0.6)
        R.record_runway(self.now + 1200)
        with patch.multiple(R, ALERT_CFG={"runway_low_minutes": 100, "missing_quota_headers_after": 5},
                            STORAGE_ERRORS={}, LAST_LOOP_OK=self.now + 1200):
            details = R.webhook_alerts(self.now + 1200)["runway_low", "anthropic/fable"]
        self.assertEqual((details["claim"], details["next_reset"], details["left_percent"]),
                         ("7d_oi", self.now + 86400, 40.0))

    async def test_status_reports_runway(self):
        R.record_runway(self.now)
        with patch.multiple(R, DEVICE_BY_KEY={"fake-key": "fixture"}, DEVICE_GRANTS={}, DEVICE_PIN_OVERRIDES={},
                            HISTORY=[], save_state=Mock()):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=R.app), base_url="http://proxy",
                                         headers={"Authorization": "Bearer fake-key"}) as client:
                status = (await client.get("/rotate/status")).json()
        self.assertEqual(set(status["runway"]), {"anthropic", "chatgpt"})
        self.assertEqual(set(status["runway"]["anthropic"]), {"default", "fable"})


class RunwayConfigTests(unittest.TestCase):
    def test_threshold_must_be_a_positive_integer(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "fake-account").write_text("fake")
            config = root / "config.json"
            env = dict(os.environ, CLAUDE_ROTATE_CONFIG=str(config), CLAUDE_ROTATE_STATE=str(root / "state.json"),
                       CLAUDE_ROTATE_AUDIT=str(root / "audit.jsonl"))
            base = {"accounts": [{"name": "fixture", "token_file": "fake-account"}], "devices": {"test": "fake"}}
            for value, ok in ((30, True), (0, False), ("60", False), (True, False)):
                with self.subTest(value=value):
                    config.write_text(json.dumps(base | {"alerts": {"runway_low_minutes": value}}))
                    result = subprocess.run([sys.executable, str(ROOT / "rotator.py"), "--check-config"], env=env,
                                            capture_output=True, text=True, timeout=10)
                    self.assertEqual(result.returncode, 0 if ok else 1, result.stderr)
                    if not ok:
                        self.assertIn("runway_low_minutes", result.stderr)


if __name__ == "__main__":
    unittest.main()
