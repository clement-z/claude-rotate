"""Paid API key traffic shows only in the API key views ("By API key", "API key use by
device"): not in the weekly chart, the tiles, burn rate and runway, the device, model,
account and provider tables, the 30-day trend or the billing ledgers, for 24 h (the
audit-tail cache) or longer (the daily rollup, rebuilt from the audit log or kept live).

  python3 tests/test_api_key_views.py
"""
import asyncio
import copy
import datetime as dt
import json
import os
import sys
import tempfile
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
BASE = Path(tempfile.mkdtemp())
(BASE / "tokens").mkdir()
(BASE / "tokens" / "sub.token").write_text("fake-subscription")
for name in ("primary", "gpt-key"):
    path = BASE / "tokens" / f"api-key.{name}.token"
    path.write_text(f"fake-secret-{name}")
    path.chmod(0o600)
START = (dt.date.today() - dt.timedelta(days=60)).isoformat()
CFG = {
    "accounts": [{"name": "sub", "token_file": "tokens/sub.token", "billing": [{"from": START, "plan": "max"}]}],
    "plans": {"chatgpt-prolite": {"price": 50}},
    "providers": {"openai": {"kind": "openai-siwc", "billing": [{"from": START, "plan": "chatgpt-prolite"}]}},
    "devices": {
        "laptop": {"key": "fake-laptop-key", "providers": ["anthropic", "openai"],
                   "api_key_pins": {"openai": "gpt-paid"}},
        "desk": {"key": "fake-desk-key", "providers": ["anthropic"], "api_key_pins": {"anthropic": "claude-paid"}},
    },
    "api_key_sets": {"claude-paid": {"provider": "anthropic", "keys": ["primary"]},
                     "gpt-paid": {"provider": "openai", "keys": ["gpt-key"]}},
    "prices_per_mtok": {"sub-model": [3, 15], "gpt-x": [1, 8], "paid-model": [5, 25]},
}
(BASE / "config.json").write_text(json.dumps(CFG))
for var in list(os.environ):
    if var.startswith("CLAUDE_ROTATE_"):
        del os.environ[var]
os.environ.update(CLAUDE_ROTATE_CONFIG=str(BASE / "config.json"), CLAUDE_ROTATE_STATE=str(BASE / "state.json"),
                  CLAUDE_ROTATE_AUDIT=str(BASE / "audit.jsonl"))

import quota_rate  # noqa: E402
import rotator as R  # noqa: E402

PASS = 0


def check(name, cond, detail=None):
    global PASS
    print(("ok  " if cond else "FAIL") + " " + name)
    if not cond:
        if detail is not None:
            print(f"     {detail!r}")
        sys.exit(1)
    PASS += 1


USAGE = {"input_tokens": 1000, "output_tokens": 500, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}


def stamp(at):
    return time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(at))


def subscription(at):
    """A Claude account request and a Codex plan request from the laptop."""
    return [{"ts": stamp(at), "device": "laptop", "path": "/v1/messages", "method": "POST", "model": "sub-model",
             "account": "sub", "status": 200, "usage": USAGE},
            {"ts": stamp(at), "device": "laptop", "provider": "openai", "path": "/openai/v1/responses",
             "method": "POST", "model": "gpt-x", "status": 200, "usage": USAGE}]


def paid(at):
    """API key requests: the desk on an Anthropic key, the laptop on an OpenAI key, on the
    paths the subscription requests use."""
    return [{"ts": stamp(at), "device": "desk", "provider": "anthropic", "path": "/v1/messages", "method": "POST",
             "model": "paid-model", "api_key_set": "claude-paid", "status": 200, "api_key": "primary",
             "usage": USAGE, "list_cost_usd": 0.0175, "billed_cost_usd": 0.0175, "billed_cost_source": "list-price"},
            {"ts": stamp(at), "device": "laptop", "provider": "openai", "path": "/openai/v1/responses",
             "method": "POST", "model": "paid-model", "api_key_set": "gpt-paid", "status": 200, "api_key": "gpt-key",
             "usage": USAGE, "list_cost_usd": 0.0175, "billed_cost_usd": 0.0175, "billed_cost_source": "list-price"}]


def requests(table, key):
    return (table.get(key) or {}).get("requests", 0)


now = time.time()
recent, older = now - 3600, now - 10 * 86400
RECORDS = subscription(older) + paid(older) + subscription(recent) + paid(recent)
R.AUDIT_PATH.write_text("".join(json.dumps(rec) + "\n" for rec in RECORDS))
R.USAGE_PATH.unlink(missing_ok=True)
R.ROLLUP = {"days": {}, "total": {"device": {}, "model": {}}, "since": None}
R.load_rollup()  # rebuilt from the audit log, as after a lost usage file
R._AUDIT_CACHE = {"offset": 0, "records": R._AUDIT_CACHE["records"].__class__(), "sig": b""}


def test_24h():
    stats = R.aggregate_audit()
    check("24 h by device: only the laptop's two plan requests; the desk, on API keys only, is absent",
          requests(stats["by_device"], "laptop") == 2 and "desk" not in stats["by_device"], stats["by_device"])
    check("24 h by model: no API key model", "paid-model" not in stats["by_model"]
          and requests(stats["by_model"], "sub-model") == 1, stats["by_model"])
    check("24 h by account and by provider: the plan requests only",
          stats["by_account"].keys() == {"sub"} and requests(stats["by_account"], "sub") == 1
          and stats["by_provider"].keys() == {"openai"} and requests(stats["by_provider"], "openai") == 1,
          (stats["by_account"], stats["by_provider"]))
    tile = sum(row["requests"] for row in stats["by_device"].values())
    check("the Requests, 24 h tile (the by-device sum) counts 2", tile == 2, tile)
    keys = stats["api_keys"]
    check("24 h By API key and API key use by device show them",
          requests(keys["by_key"], "primary") == 1 and requests(keys["by_key"], "gpt-key") == 1
          and requests(keys["by_device"], "desk") == 1 and requests(keys["by_device"], "laptop") == 1, keys)
    desk = stats["devices"]["desk"]
    check("the device roster still shows the desk's activity (online, last model) from its API key request",
          desk["online"] is False and desk["last_seen_min"] == 60 and desk["last_model"] == "paid-model", desk)


def test_periods():
    periods = R.usage_periods()
    for span in ("7d", "30d", "all"):
        devices, models = periods[span]["device"], periods[span]["model"]
        expected = 2 if span == "7d" else 4
        check(f"{span} by device and model: plan requests only",
              requests(devices, "laptop") == expected and "desk" not in devices and "paid-model" not in models,
              periods[span])
    check("Cost-equivalent, 7 d (the 7-day model sum) has no API key cost",
          round(sum(row["cost_usd"] for row in periods["7d"]["model"].values()), 6)
          == round(R.api_cost("sub-model", USAGE, None) + R.api_cost("gpt-x", USAGE, "openai"), 6))
    check("the device 30-day trend has no desk line and the laptop's has plan costs only",
          "desk" not in periods["trend"]
          and [cost for cost in periods["trend"]["laptop"] if cost] == 2 * [round(
              R.api_cost("sub-model", USAGE, None) + R.api_cost("gpt-x", USAGE, "openai"), 2)],
          periods["trend"])
    ledger = R.ROLLUP
    check("the account and provider billing ledgers count the plan requests only",
          sum(requests(day, "sub") for day in ledger["accounts"].values()) == 2
          and sum(requests(day, "openai") for day in ledger["providers"].values()) == 2
          and all(day.keys() == {"sub"} for day in ledger["accounts"].values()), (ledger["accounts"], ledger["providers"]))
    billing = R.billing_report()["sub"]
    check("the subscription periods' requests are the account's plan requests",
          sum(p["usage"].get("requests", 0) for p in billing["periods"]) == 2, billing["periods"])
    provider_billing = R.provider_billing_report()["openai"]
    check("the provider subscription periods' requests are the Codex plan requests",
          sum(p["usage"].get("requests", 0) for p in provider_billing["periods"]) == 2, provider_billing["periods"])
    keys = R.api_key_periods()
    check("the 7- and 30-day API key views show them",
          requests(keys["7d"]["by_key"], "primary") == 1 and requests(keys["30d"]["by_key"], "primary") == 2
          and requests(keys["30d"]["by_device"], "desk") == 2 and requests(keys["30d"]["by_device"], "laptop") == 2,
          keys)


LIMITED = {"anthropic-ratelimit-unified-status": "rejected", "anthropic-ratelimit-unified-5h-utilization": "1.0",
           "anthropic-ratelimit-unified-7d-utilization": "0.99", "anthropic-ratelimit-unified-5h-reset": "4000000000",
           "anthropic-ratelimit-unified-7d-reset": "4000000000", "x-codex-primary-used-percent": "99",
           "x-codex-primary-window-minutes": "10080", "x-codex-primary-reset-at": "4000000000"}


def paid_upstream(request):
    """An API key upstream that answers with plan quota headers: none may reach a plan's state."""
    return httpx.Response(200, headers=LIMITED, json={"usage": {"input_tokens": 1000, "output_tokens": 500}})


async def proxied():
    for route in R.API_KEY_SETS.values():
        route.client._mounts.clear()
        route.client._transport = httpx.MockTransport(paid_upstream)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=R.app), base_url="http://proxy") as client:
        for path, key in (("/v1/messages", "fake-desk-key"), ("/openai/v1/responses", "fake-laptop-key")):
            response = await client.post(path, json={"model": "paid-model"}, headers={"authorization": f"Bearer {key}"})
            assert response.status_code == 200, (path, response.text)


def test_live():
    """Proxied API key requests as they end: the rollup, burn and runway, the weekly chart."""
    t = time.time()
    R.STATE.setdefault("accounts", {})["sub"] = {"claims": {
        "7d": {"utilization": 0.4, "reset": t + 3 * 86400, "seen_at": t - 60},
        "5h": {"utilization": 0.2, "reset": t + 3600, "seen_at": t - 60}}}
    R.RUNWAY_BURNS.clear()
    days, total = copy.deepcopy(R.ROLLUP["days"]), copy.deepcopy(R.ROLLUP["total"])
    ledgers = copy.deepcopy({k: R.ROLLUP[k] for k in ("accounts", "providers")})
    accounts, weekly = copy.deepcopy(R.STATE["accounts"]), R.weekly_outlook(t)
    quotas = copy.deepcopy(getattr(R.PROVIDERS["openai"], "quotas", None))
    asyncio.run(proxied())
    check("a proxied API key request adds nothing to the device and model totals or the billing ledgers",
          R.ROLLUP["days"] == days and R.ROLLUP["total"] == total
          and {k: R.ROLLUP[k] for k in ("accounts", "providers")} == ledgers)
    # Summed over the ledger's days: the fixture's recent request is yesterday in the hour after midnight.
    ledger = lambda key: sum(requests(day["by_key"], key) for day in R.ROLLUP["api_keys"].values())  # noqa: E731
    check("and goes to the API key ledger", ledger("primary") == 3 and ledger("gpt-key") == 3)
    check("its plan quota headers reach no account or provider quota, so the weekly chart is unchanged",
          R.STATE["accounts"] == accounts and R.weekly_outlook(t) == weekly
          and getattr(R.PROVIDERS["openai"], "quotas", None) == quotas, R.STATE["accounts"])
    check("burn rate sees neither request", list(R.RUNWAY_BURNS) == [])
    # Only the api_key_set guard keeps this one out: without a provider field it reads as a Claude request.
    R.note_burn({"device": "desk", "path": "/v1/messages", "model": "paid-model", "api_key_set": "claude-paid",
                 "usage": USAGE})
    check("an API key record without a provider field is kept out of the burn by its set name",
          list(R.RUNWAY_BURNS) == [])
    for rec in subscription(time.time())[:1]:
        rec.pop("ts")
        R.audit(rec)
    shares = R.runway_report(time.time())["anthropic"]
    check("runway device shares exist and give the laptop's plan request all of it",
          shares["default"]["devices"] == {"laptop": 1.0} and all(
              "desk" not in (entry.get("devices") or {}) for entry in shares.values()), shares)
    stats = R.aggregate_audit()
    check("24 h by device after the proxied requests: the desk still absent",
          "desk" not in stats["by_device"] and requests(stats["api_keys"]["by_device"], "desk") == 2, stats["by_device"])
    # Lead ruling: the last-hour counters and the token alert count API key traffic, so a
    # runaway device on paid keys still alerts.
    desk = stats["devices"]["desk"]
    check("the desk's last-hour requests and tokens count its API key request",
          desk["req_1h"] == 1 and desk["tokens_1h"] == 1500, desk)
    limit = R.ALERT_CFG["device_tokens_per_hour"]
    R.ALERT_CFG["device_tokens_per_hour"] = 1000
    try:
        alerts = [alert["text"] for alert in R.aggregate_audit()["alerts"]]
    finally:
        R.ALERT_CFG["device_tokens_per_hour"] = limit
    check("and the token alert fires for a device on API keys only",
          any(text.startswith("desk consumed 1,500 tokens") for text in alerts), alerts)


def test_quota_rate():
    records = [json.loads(line) for line in R.AUDIT_PATH.read_text().splitlines()]
    cache = quota_rate.QuotaCache({"sub"}, {"openai"}, R.PRICES, 5, "", 0)
    cache.now = time.time() + 1
    counts, push = {}, cache.push
    def counting_push(at, rank, kind, key, payload):
        if kind == "r":
            counts[key] = counts.get(key, 0) + 1
        return push(at, rank, kind, key, payload)
    cache.push = counting_push
    for record in records:
        cache.ingest_audit(record)
    check("quota-rate traffic holds the plan requests only", counts == {("claude", "sub"): 3,
                                                                        ("openai", "openai"): 2}, counts)


if __name__ == "__main__":
    test_24h()
    test_periods()
    test_live()
    test_quota_rate()
    print(f"all {PASS} checks passed")
