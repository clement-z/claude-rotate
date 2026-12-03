"""Providers under a path prefix: which upstream a request reaches and with which
credential, what is stripped on the way in and out, which device may use what, and
the provider and grant config that refuses to start. Recording stand-ins replace
api.anthropic.com, a static-bearer upstream and api.openai.com; nothing leaves the
process. The file builds its own config before importing rotator.

  python3 tests/test_providers_routing.py
"""
import asyncio
import hashlib
import http.cookiejar
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

import httpx

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))

ACCOUNT_TOKEN, LAN_TOKEN = "fake-account-token", "fake-lan-token"
ACCESS, REFRESH = "fake-access-1", "fake-refresh-1"
SECRETS = [ACCOUNT_TOKEN, LAN_TOKEN, ACCESS, REFRESH]
KEY = {"claude": "fake-key-claude", "lanbox": "fake-key-lanbox", "oaibox": "fake-key-oaibox",
       "allbox": "fake-key-allbox", "tiny": "fk-tiny"}
LAN_SPEC = {"kind": "static-bearer", "upstream": "https://lan.example/api", "token_file": "tokens/lan.token"}
SANDBOX = "default-src 'none'; sandbox; frame-ancestors 'none'"


def fixture(cfg):
    d = Path(tempfile.mkdtemp())
    (d / "tokens").mkdir()
    (d / "tokens" / "acct.token").write_text(ACCOUNT_TOKEN + "\n")
    (d / "tokens" / "lan.token").write_text(LAN_TOKEN + "\n")
    (d / "credentials").mkdir()
    (d / "credentials" / "openai.json").write_text(json.dumps({
        "access_token": ACCESS, "refresh_token": REFRESH, "client_id": "fake-client",
        "expires_at": int(time.time()) + 10 * 365 * 86400}))
    (d / "config.json").write_text(json.dumps(
        {"accounts": [{"name": "acct", "token_file": "tokens/acct.token"}]} | cfg))
    return d


tmp = fixture({
    "devices": {"claude": KEY["claude"],
                "lanbox": {"key": KEY["lanbox"], "providers": ["lan"]},
                "oaibox": {"key": KEY["oaibox"], "providers": ["openai"]},
                "allbox": {"key": KEY["allbox"], "providers": ["anthropic", "lan", "openai"]},
                "tiny": KEY["tiny"]},
    "providers": {"lan": LAN_SPEC, "openai": {"kind": "openai-siwc"}}})
os.environ.update(CLAUDE_ROTATE_CONFIG=str(tmp / "config.json"),
                  CLAUDE_ROTATE_STATE=str(tmp / "state.json"),
                  CLAUDE_ROTATE_AUDIT=str(tmp / "audit.jsonl"))
import providers as P  # noqa: E402
import rotator as R  # noqa: E402

PASS = 0


def check(name, cond):
    global PASS
    print(("ok  " if cond else "FAIL") + " " + name)
    if not cond:
        sys.exit(1)
    PASS += 1


seen = {"anthropic": [], "lan": [], "openai": [], "auth": []}
reply = {}  # upstream -> callable(request) answering instead of 200 {"ok": true}


def stand_in(name):
    def handle(req):
        seen[name].append(req)
        if name in reply:
            return reply[name](req)
        return httpx.Response(200, json={"ok": True})
    return handle


LAN, OAI = R.PROVIDERS["lan"], R.PROVIDERS["openai"]
CLIENTS = {"anthropic": R.client, "lan": LAN.client, "openai": OAI.client, "auth": OAI.auth}
for _name, _client in CLIENTS.items():
    _client._transport = httpx.MockTransport(stand_in(_name))
check("every upstream client routes to its stand-in",
      all(isinstance(cl._transport, httpx.MockTransport) and all(t is None for t in cl._mounts.values())
          for cl in CLIENTS.values()))
check("both providers load ready under /lan and /openai",
      set(R.PREFIXES) == {"lan", "openai"} and LAN.down is None and OAI.down is None)


def snap():
    return {k: len(v) for k, v in seen.items()}


def calls(before):
    return {k: len(v) - before[k] for k, v in seen.items() if len(v) != before[k]}


def leaks(req, key):
    """The device key anywhere upstream, or a header that must not leave."""
    texts = [str(req.url)] + [f"{k}: {v}" for k, v in req.headers.multi_items()]
    return any(key in t for t in texts) or "x-api-key" in req.headers or "cookie" in req.headers


# Panel writes need an unlock by the panel PIN code; these tokens stand in for /rotate/unlock.
R.PANEL_PIN = (1000, b"fake-salt-16-byt", bytes(32))


def unlock(identity):
    token = "fake-unlock-" + identity.replace(":", "-").replace("@", "-")
    R.UNLOCKS[token] = (identity, time.time() + 3600)
    return {"cookie": f"{R.UNLOCK_COOKIE}={token}"}


async def ask(c, path, device=None, method="GET", headers=None, key=None, body=b""):
    key = key or (KEY[device] if device else None)
    hdrs = {"authorization": f"Bearer {key}"} if key else {}
    return await c.request(method, "http://proxy" + path, headers=hdrs | (headers or {}), content=body)


async def forwarding(c):
    host = {"anthropic": "api.anthropic.com", "lan": "lan.example", "openai": "api.openai.com"}
    token = {"anthropic": ACCOUNT_TOKEN, "lan": LAN_TOKEN, "openai": ACCESS}
    cases = [
        ("claude", "POST", "/v1/messages?beta=true", "bearer", "anthropic", b"/v1/messages?beta=true"),
        ("lanbox", "GET", f"/lan/v1/models?x=1&key={KEY['lanbox']}&y=a%20b", "x-api-key", "lan",
         b"/api/v1/models?x=1&y=a%20b"),
        ("oaibox", "POST", "/openai/v1/responses?stream=false", "bearer", "openai", b"/v1/responses?stream=false"),
        ("allbox", "POST", "/v1/messages", "bearer", "anthropic", b"/v1/messages"),
        ("allbox", "GET", f"/lan/chat?q=1&key={KEY['allbox']}", "query", "lan", b"/api/chat?q=1"),
        ("allbox", "POST", "/openai/v1/chat/completions", "bearer", "openai", b"/v1/chat/completions"),
    ]
    for dev, method, path, via, up, raw in cases:
        key = KEY[dev]
        hdrs = {"cookie": "c=1", "tailscale-user-login": "someone@example.com", "x-forwarded-for": "1.2.3.4"}
        if via == "bearer":
            hdrs |= {"authorization": f"Bearer {key}", "x-api-key": key}
        elif via == "x-api-key":
            hdrs["x-api-key"] = key
        before = snap()
        r = await c.request(method, "http://proxy" + path, headers=hdrs, content=b'{"model": "m"}')
        req = seen[up][-1] if seen[up] else None
        check(f"{dev} {method} {path.split('?')[0]} reaches {host[up]}{raw.decode()} with the {up} "
              "credential, no key, cookie or tailnet header",
              r.status_code == 200 and calls(before) == {up: 1}
              and (req.url.scheme, req.url.host, req.url.port) == ("https", host[up], None)
              and req.url.raw_path == raw and req.url.query == raw.partition(b"?")[2]
              and req.headers["authorization"] == f"Bearer {token[up]}" and not leaks(req, key)
              and "tailscale-user-login" not in req.headers and "x-forwarded-for" not in req.headers)


async def grants(c):
    for dev, path in (("claude", "/lan/x"), ("claude", "/openai/v1/models"),
                      ("lanbox", "/openai/v1/models"), ("oaibox", "/lan/x")):
        before = snap()
        r = await ask(c, path, dev)
        check(f"{dev} on {path}: 403 without an upstream call",
              r.status_code == 403 and r.json()["error"]["type"] == "permission_error" and calls(before) == {})
    for key, label in ((None, "no key"), ("fake-key-nobody", "an unknown key")):
        for method, path in (("GET", "/lan/x"), ("GET", "/openai/v1/models"), ("POST", "/v1/messages"),
                             ("GET", "/"), ("POST", "/v1/chat/completions")):
            before = snap()
            r = await ask(c, path, method=method, key=key, body=b"{}")
            check(f"{label} on {method} {path}: 401 without an upstream call",
                  r.status_code == 401 and calls(before) == {})
    for dev in ("lanbox", "oaibox"):
        for method, path in (("GET", "/"), ("POST", "/v1/messages"), ("POST", "/v1/chat/completions")):
            before = snap()
            body = json.dumps({"model": "m", "messages": [{"role": "user", "content": "hi"}]}).encode()
            r = await ask(c, path, dev, method=method, body=body)
            check(f"provider-only {dev} on {method} {path}: 403 without an upstream call",
                  r.status_code == 403 and calls(before) == {})
    body = json.dumps({"model": "m", "messages": [{"role": "user", "content": "hi"}]}).encode()
    for dev in ("claude", "allbox"):
        before = snap()
        r = await ask(c, "/v1/chat/completions", dev, method="POST", body=body)
        req = seen["anthropic"][-1]
        check(f"{dev} may use /v1/chat/completions on the Claude account",
              r.status_code == 200 and calls(before) == {"anthropic": 1} and req.url.raw_path == b"/v1/messages"
              and req.headers["authorization"] == f"Bearer {ACCOUNT_TOKEN}" and not leaks(req, KEY[dev]))
    before = snap()
    r = await ask(c, "/", "claude")
    check("a string-key device may use the bare root",
          r.status_code == 200 and calls(before) == {"anthropic": 1} and seen["anthropic"][-1].url.raw_path == b"/")
    for path in ("/LAN/x", "/lanx/x", "/Lan/x"):
        before = snap()
        r = await ask(c, path, "lanbox")
        check(f"{path} is not lan: lanbox gets 403, no upstream call", r.status_code == 403 and calls(before) == {})
        before = snap()
        r = await ask(c, path, "allbox")
        check(f"{path} is not lan: it goes to the Claude account as is",
              r.status_code == 200 and calls(before) == {"anthropic": 1}
              and seen["anthropic"][-1].url.raw_path == path.encode())
    before = snap()
    r = await ask(c, "/lan", "lanbox")
    check("/lan alone reaches the upstream's base path",
          r.status_code == 200 and calls(before) == {"lan": 1} and seen["lan"][-1].url.raw_path == b"/api/")


async def paths(c):
    for path, up, host, raw in (("/lan/a%3Fb%23c?q=1", "lan", "lan.example", b"/api/a%3Fb%23c?q=1"),
                                ("/openai/v1/a%3Fb%23c", "openai", "api.openai.com", b"/v1/a%3Fb%23c")):
        before = snap()
        r = await ask(c, path, "allbox")
        req = seen[up][-1]
        check(f"{path}: %3F and %23 stay encoded upstream",
              r.status_code == 200 and calls(before) == {up: 1} and req.url.host == host and req.url.raw_path == raw)
    for path in ("/lan/a%2Fb", "/lan/a%2fb", "/lan/a%5Cb", "/lan/%2e%2e/x", "/lan/%2E%2E", "/lan/%2E/x",
                 "/lan/.%2e/x", "/lan/%2e./x", "/openai/%2e%2e/v1/x", "/openai/v1%2Fx"):
        before = snap()
        r = await ask(c, path, "allbox")
        check(f"{path}: 400 without an upstream call",
              r.status_code == 400 and "dot segment" in r.json().get("detail", "") and calls(before) == {})
    for path, up, host, raw in (("/lan//x", "lan", "lan.example", b"/api//x"),
                                ("/lan//evil.example/x", "lan", "lan.example", b"/api//evil.example/x"),
                                ("/openai//evil.example/v1/x", "openai", "api.openai.com", b"//evil.example/v1/x")):
        before = snap()
        r = await ask(c, path, "allbox")
        req = seen[up][-1]
        check(f"{path} stays on {host}" + (" under /api" if up == "lan" else ""),
              r.status_code == 200 and calls(before) == {up: 1}
              and (req.url.scheme, req.url.host, req.url.port) == ("https", host, None) and req.url.raw_path == raw)
    # Under a base path, what a server behind the upstream could still turn into a dot
    # segment or a separator: more layers of encoding, or ";" parameters it strips.
    for path in ("/lan/%252e%252e/x", "/lan/%25252e%25252e/x", "/lan/a%252Fb", "/lan/a%255Cb",
                 "/lan/..;x/y", "/lan/%2e%2e;jsessionid=1/x", "/lan/.;a/x", "/lan/%252e%252e%253Bx/y"):
        before = snap()
        r = await ask(c, path, "allbox")
        check(f"{path}: 400 under lan's base path, without an upstream call",
              r.status_code == 400 and calls(before) == {})
    for path, up, raw in (("/lan/a;b/c", "lan", b"/api/a;b/c"), ("/lan/50%2525", "lan", b"/api/50%2525"),
                          ("/openai/v1/%252e%252e/x", "openai", b"/v1/%252e%252e/x"),
                          ("/openai/v1/..;x/y", "openai", b"/v1/..;x/y"),
                          ("/v1/files/%252e%252e", "anthropic", b"/v1/files/%252e%252e"),
                          ("/v1/files/..;x", "anthropic", b"/v1/files/..;x")):
        before = snap()
        r = await ask(c, path, "allbox")
        check(f"{path}: forwarded as sent (" + ("an ordinary ; or %25" if up == "lan" else "no base path") + ")",
              r.status_code == 200 and calls(before) == {up: 1} and seen[up][-1].url.raw_path == raw)
    lan = R.PROVIDERS["lan"]
    lan.upstream = "https://lan.example"
    try:
        before = snap()
        r = await ask(c, "/lan/%252e%252e/x", "allbox")
    finally:
        lan.upstream = LAN_SPEC["upstream"]
    check("a static provider at the root of its origin is not confined",
          r.status_code == 200 and calls(before) == {"lan": 1} and seen["lan"][-1].url.raw_path == b"/%252e%252e/x")

    before = snap()
    r = await ask(c, f"/lan/x?a=1&key={KEY['allbox']}&b=x%20y&key=other&k%65y={KEY['allbox']}&c=%2B+d", "allbox")
    req = seen["lan"][-1]
    check("lan: every key parameter is dropped, the rest keeps spelling and order",
          r.status_code == 200 and calls(before) == {"lan": 1} and req.url.raw_path == b"/api/x?a=1&b=x%20y&c=%2B+d"
          and not leaks(req, KEY["allbox"]))


async def cookies(c):
    for up, a, path in (("lan", "lanbox", "/lan/x"), ("openai", "oaibox", "/openai/v1/models"),
                        ("anthropic", "claude", "/v1/messages")):
        reply[up] = lambda req, up=up: httpx.Response(
            200, headers={"set-cookie": f"sid=from-{up}; Path=/"}, json={"ok": True})
        r1 = await ask(c, path, a)
        del reply[up]
        before = snap()
        r2 = await ask(c, path, "allbox")
        req = seen[up][-1]
        check(f"{up}: a cookie set on {a}'s call does not ride on allbox's",
              r1.status_code == r2.status_code == 200 and calls(before) == {up: 1}
              and "cookie" not in req.headers and not list(CLIENTS[up].cookies.jar))
        if up != "anthropic":
            check(f"{up}: the upstream's set-cookie does not reach the client", "set-cookie" not in r1.headers)


async def connection(c):
    for up, path in (("lan", "/lan/x"), ("openai", "/openai/v1/models"), ("anthropic", "/v1/messages")):
        reply[up] = lambda req: httpx.Response(
            200, headers={"connection": "X-Up, keep-alive", "x-up": "1", "x-other": "2"}, json={"ok": True})
        r = await ask(c, path, "allbox", headers={"connection": "X-Secret", "x-secret": "1", "x-keep": "1"})
        del reply[up]
        req = seen[up][-1]
        check(f"{up}: a header the request's Connection names is not forwarded",
              r.status_code == 200 and "x-secret" not in req.headers and req.headers.get("x-keep") == "1")
        check(f"{up}: a header the upstream's Connection names is not returned",
              "x-up" not in r.headers and r.headers.get("x-other") == "2")


async def csp(c):
    reply["lan"] = lambda req: httpx.Response(
        200, headers={"content-security-policy": "default-src *"}, text="<script>alert(1)</script>")
    r = await ask(c, "/lan/page", "allbox")
    del reply["lan"]
    check("lan: the upstream's CSP is replaced by the sandbox policy",
          r.status_code == 200 and r.headers.get_list("content-security-policy") == [SANDBOX]
          and r.headers["x-rotate-provider"] == "lan")
    reply["openai"] = lambda req: httpx.Response(
        200, headers={"content-type": "text/event-stream", "content-security-policy": "default-src *",
                      "set-cookie": "sid=x"},
        content=b'data: {"type":"response.completed","response":{"usage":{"input_tokens":1,"output_tokens":1}}}\n\n')
    r = await ask(c, "/openai/v1/responses", "allbox", method="POST", body=b'{"model": "m", "stream": true}')
    del reply["openai"]
    check("openai: a streamed answer carries the sandbox policy, the provider name and no cookie",
          r.status_code == 200 and r.headers.get_list("content-security-policy") == [SANDBOX]
          and r.headers["x-rotate-provider"] == "openai" and "set-cookie" not in r.headers
          and b"response.completed" in r.content)
    r = await ask(c, "/v1/messages", "allbox", method="POST")
    check("the Claude path names the account, not a provider",
          r.headers.get("x-rotate-account") == "acct" and "x-rotate-provider" not in r.headers)


async def panel(c):
    async def hit(path, key=None, login=None, query=False):
        method = "POST" if path == "/rotate/switch" else "GET"
        hdrs = {"content-type": "application/json"}
        if key and not query:
            hdrs["authorization"] = f"Bearer {key}"
        if login:
            hdrs["tailscale-user-login"] = login
        if method == "POST":
            device = next((d for d, k in KEY.items() if k == key), None)
            hdrs |= unlock(f"tailnet:{login}" if login else f"device:{device}")
        url = "http://proxy" + path + (f"?key={key}" if query else "")
        return (await c.request(method, url, headers=hdrs,
                                content=b'{"auto": true}' if method == "POST" else b"")).status_code

    for tailnet in (False, True):
        R.PANEL_TAILNET = tailnet
        mode = "tailnet on" if tailnet else "tailnet off"
        for path in ("/rotate/panel", "/rotate/status", "/rotate/stats", "/rotate/quota-history", "/rotate/quota-rate",
                     "/rotate/ratelimits", "/rotate/switch"):
            codes = [await hit(path, KEY[d]) for d in ("claude", "allbox", "lanbox", "oaibox")]
            check(f"{mode} {path}: a key with the anthropic grant opens it, a provider-only key does not",
                  codes == [200, 200, 401, 401])
            code = await hit(path, login="someone@example.com")
            check(f"{mode} {path}: Tailscale-User-Login alone " + ("opens it" if tailnet else "does not"),
                  code == (200 if tailnet else 401))
        codes = [await hit("/rotate/panel", KEY[d], query=True) for d in ("claude", "lanbox")]
        check(f"{mode} /rotate/panel?key=: the claude key opens it, lanbox's does not", codes == [200, 401])
    R.PANEL_TAILNET = False


async def quota_rate_worker(c):
    audit_path = tmp / "quota-rate-audit.jsonl"
    audit_path.write_text("".join(json.dumps({
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(time.time() - age)),
        "account": "acct", "path": "/v1/messages", "method": "POST", "model": "claude-opus-5",
        "util": {"7d": used}, "usage": {"output_tokens": 200_000},
    }) + "\n" for age, used in ((60, .1), (30, .2))))
    for n in (1, 2):  # rotations the reader lists; opening .1 fails below
        audit_path.with_name(f"{audit_path.name}.{n}").write_text("")
    bad_history = tmp / "unreadable-provider-history.json"
    bad_history.write_text("{broken")
    weekly_history = tmp / "quota-rate-weekly.json"
    now = time.time()
    weekly_history.write_text(json.dumps([
        {"ts": round(now - age), "seen_at": {"acct": now - age},
         "accounts": {"acct": [used, now + 360000]}}
        for age, used in ((7200, .00), (3600, .05))
    ]))
    archive_opens = []
    original_open = os.open

    def open_audit(path, *args, **kwargs):
        if path in (audit_path.name + ".1", audit_path.name + ".2"):
            archive_opens.append(path)
        if path == audit_path.name + ".1":
            raise PermissionError("mock unreadable audit rotation")
        return original_open(path, *args, **kwargs)

    loop = asyncio.get_running_loop()
    main_thread = threading.get_ident()
    resumed = asyncio.Event()
    stopped = asyncio.Event()
    threads = []
    original = R.compute_quota_rate

    def compute(stop):
        threads.append((threading.get_ident(), threading.current_thread().daemon))
        if len(threads) == 2:
            raise RuntimeError("mock quota scan failure")
        if len(threads) == 3:
            loop.call_soon_threadsafe(resumed.set)
            if not stop.wait(3):
                raise RuntimeError("test did not release the quota worker")
            loop.call_soon_threadsafe(stopped.set)
            raise R.quota_rate.ScanStopped
        return original(stop)

    billed = dict(R.CFG["accounts"][0], billing=[{"from": "2020-01-01", "plan": "max"}])
    with patch.dict(R.CFG, {"accounts": [billed]}), patch.multiple(
                        R, compute_quota_rate=compute, AUDIT_PATH=audit_path, STORAGE_ERRORS={},
                        HISTORY_PATH=weekly_history, QUOTA_HISTORY_PATH=bad_history,
                        QUOTA_RATE_REPORT=R.QUOTA_RATE_PENDING), patch.object(os, "open", side_effect=open_audit):
        response = await ask(c, "/rotate/quota-rate", "claude")
        check("quota-rate says computing before the first report", response.json()["status"] == "computing")
        R.finish_quota_rate(threading.Event(), None, RuntimeError("mock first scan failure"))
        failed = (await ask(c, "/rotate/quota-rate", "claude")).json()
        check("an unexpected first failure replaces the computing state with an error",
              failed["status"] == "ready" and failed["computed_at"] > 0 and "quota-rate" in failed["source_errors"])
        R.QUOTA_RATE_REPORT = R.QUOTA_RATE_PENDING
        R.STORAGE_ERRORS.clear()
        stop = R.start_quota_rate_worker(start_delay=0, interval=.01)
        try:
            await asyncio.wait_for(resumed.wait(), 3)
            response = await asyncio.wait_for(ask(c, "/rotate/quota-rate", "claude"), 1)
            report = response.json()
            row = next(row for row in report["summary"] if row["account"] == "acct")
            check("quota-rate scans off the event loop and serves the last result while the next scan waits",
                  len(threads) == 3 and all(t != main_thread and daemon for t, daemon in threads)
                  and response.status_code == 200 and report["status"] == "ready"
                  and response.headers["cache-control"] == "no-store" and report["computed_at"] > 0
                  and row["usd_per_percent"]["median"] == .5 and row["samples"] == 1)
            check("a failed quota-rate scan records a storage error and the loop retries",
                  R.STORAGE_ERRORS.get("quota_rate", {}).get("count") == 1)
            check("a damaged OpenAI history keeps the Claude summary and adds a source error",
                  report["source_errors"]["openai"] == [f"{bad_history.name} could not be read"]
                  and R.STORAGE_ERRORS.get("quota_rate_openai", {}).get("count") == 1)
            check("an unreadable rotation is reported and skipped, oldest first, and history pace stays",
                  archive_opens == [audit_path.name + ".2", audit_path.name + ".1"]
                  and report["source_errors"]["audit"] == [f"{audit_path.name}.1 could not be read"]
                  and 240 < row["time_left"]["pace_points_per_day"] < 243)
            check("the panel report uses the configured Claude billing price for quota value",
                  round(row["value_multiple"]["median"], 3) == 2.174
                  and next(row for row in report["summary"] if row["account"] == "openai")["value_multiple"] is None)
        finally:
            stop.set()
        await asyncio.wait_for(stopped.wait(), 1)
        check("stopping the quota worker leaves its last report intact",
              (await ask(c, "/rotate/quota-rate", "claude")).json() == report)


async def reporting(c):
    r = await ask(c, "/rotate/stats", "claude")
    devs = r.json()["devices"]
    check("stats: no key suffix for a key shorter than 8 characters", devs["tiny"].get("key_suffix") is None)
    check("stats: a longer key shows its last 4 characters and no key appears whole",
          devs["claude"]["key_suffix"] == "…" + KEY["claude"][-4:] and not any(k in r.text for k in KEY.values()))
    check("stats: each device lists its grants",
          devs["claude"]["providers"] == ["anthropic"] and devs["lanbox"]["providers"] == ["lan"]
          and devs["allbox"]["providers"] == ["anthropic", "lan", "openai"])
    check("stats: no token in the answer", not any(s in r.text for s in SECRETS))
    r = await ask(c, "/rotate/status", "claude")
    provs = r.json()["providers"]
    check("status lists both providers, ok",
          set(provs) == {"lan", "openai"} and all(p["state"] == "ok" for p in provs.values())
          and provs["lan"]["upstream"] == "https://lan.example/api" and provs["openai"]["prefix"] == "/openai")
    check("status: no token in the answer", not any(s in r.text for s in SECRETS))
    log = (tmp / "audit.jsonl").read_text()
    check("the audit log names the providers and holds no token or device key",
          '"provider": "lan"' in log and '"provider": "openai"' in log
          and not any(s in log for s in SECRETS + list(KEY.values())))


async def provider_billing(c):
    plan = "chatgpt-pro"
    bill = [{"from": "2026-11-01", "plan": plan}]
    specs = {
        "openai": {"kind": "openai-siwc", "billing": bill},
        "broken": {"kind": "openai-siwc", "billing": [{"from": "invalid", "plan": plan}]},
        "unknown": {"kind": "openai-siwc", "billing": [{"from": "2026-11-01", "plan": "unknown-plan"}]},
    }
    live = P.load_providers({"providers": specs}, tmp, tmp)
    now = time.time()
    capacity = R.weekly_outlook(now)["capacity"]
    try:
        with patch.dict(R.CFG, {"providers": specs, "plans": {plan: {"price": 50}}}), patch.multiple(
                R, PROVIDERS=live, PLANS=dict(R.PLANS), BILLING={}, PROVIDER_BILLING={}, BILLING_ERRORS=[]):
            R.BILLING = R.load_billing()
            provider = live["openai"]
            window = {"used_percent": 20, "window_minutes": 10080, "resets_at": now + 3600}
            provider.record_quotas({"codex": {"primary": window, "plan": "Pro"}}, "usage", now)
            provider.record_quotas({"codex": {"primary": window | {"window_minutes": 300},
                                             "secondary": window}}, "inference", now + 1)
            status = (await ask(c, "/rotate/status", "claude")).json()
            check("provider billing accepts a price-only plan and preserves the reported plan across headers",
                  status["providers"]["openai"]["billing"] ==
                  {"plan": plan, "price": 50, "reported_plan": "Pro", "plan_mismatch": False}
                  and set(R.PROVIDER_BILLING) == {"openai"} and provider.quotas["codex"]["plan_seen_at"] == now)
            check("OpenAI billing leaves Claude weekly capacity unchanged",
                  status["weekly"]["capacity"] == capacity and not R.BILLING)
            stamp = int(now) + 2
            provider.record_quotas({"codex": {"primary": window, "plan": "plus"}}, "usage", stamp + .1)
            stats = (await ask(c, "/rotate/stats", "claude")).json()
            check("provider subscriptions show reported plan mismatches and flag invalid billing in alerts",
                  stats["provider_billing"]["openai"]["plan_mismatch"]
                  and stats["provider_billing"]["openai"]["reported_plan"] == "plus"
                  and all(any(f"billing ignored: provider '{name}'" in alert["text"] for alert in stats["alerts"])
                          for name in ("broken", "unknown"))
                  and set(stats["provider_billing"]) == {"openai"})
            provider.record_quotas({"imagegen_premium": {"primary": window | {"window_minutes": 1440},
                                                        "plan": "pro"}}, "images", stamp + .2)
            provider.record_quotas({"codex": {"primary": window}}, "inference", stamp + .3)
            status = (await ask(c, "/rotate/status", "claude")).json()["providers"]["openai"]
            check("the newest plan observation wins across limits even after newer utilization-only data",
                  status["reported_plan"] == status["billing"]["reported_plan"] == "pro"
                  and not status["billing"]["plan_mismatch"]
                  and provider.quotas["codex"]["plan_seen_at"] == stamp + .1)
    finally:
        for provider in live.values():
            await provider.client.aclose()
            await provider.auth.aclose()


async def device_pins(c):
    accounts = dict(R.ACCOUNTS, backup={"name": "backup", "token": "fake-backup-token"})
    pins = {"claude": {"account": "backup", "mode": "strict"},
            "allbox": {"account": "backup", "mode": "fallback"}}
    model = b'{"model":"claude-fable-5","messages":[{"role":"user","content":"hi"}]}'
    reset = time.time() + 3600
    refusal = {"type": "error", "error": {"type": "rate_limit_error", "message": "Fable spent"}}
    denied = False

    def respond(req):
        backup = req.headers["authorization"] == "Bearer fake-backup-token"
        if backup:
            return httpx.Response(429 if denied else 200, json=refusal if denied else {"content": []},
                                  headers={"anthropic-ratelimit-unified-7d_oi-utilization": "1" if denied else ".99",
                                           "anthropic-ratelimit-unified-7d_oi-reset": str(reset), "retry-after": "5"})
        return httpx.Response(200, json={"content": []})

    async def dispatch(name, path="/v1/messages"):
        before = len(seen["anthropic"])
        response = await ask(c, path, name, method="POST", body=model)
        return response, [req.headers["authorization"] for req in seen["anthropic"][before:]]

    async def change(body, device="claude", **headers):
        return await ask(c, "/rotate/device-pin", device, method="POST", body=json.dumps(body).encode(),
                         headers={"content-type": "application/json"} | unlock(f"device:{device}") | headers)

    with patch.dict(R.CFG, {"account_pins": pins, "configured_accounts": {*accounts, "missing"}}), \
         patch.object(R, "ACCOUNTS", accounts), patch.object(R, "DEVICE_PIN_OVERRIDES", {}), \
         patch.object(R, "STATE", {"active_account": "acct", "accounts": {}, "events": []}), \
         patch.dict(reply, {"anthropic": respond}):
        default_auth, pinned_auth = f"Bearer {ACCOUNT_TOKEN}", "Bearer fake-backup-token"
        r = await ask(c, "/rotate/switch", "claude", method="POST", body=b'{"account":"acct"}',
                      headers={"content-type": "application/json"} | unlock("device:claude"))
        check("the legacy panel pick sets both eligible soft preferences",
              r.status_code == 200 and all(route["manual_account"] == "acct" for route in R.STATE["routes"].values()))
        for path in ("/v1/messages", "/v1/chat/completions"):
            denied = False
            r, sent = await dispatch("allbox", path)
            check(f"{path} fallback pin takes precedence over the panel pick and soft threshold",
                  r.status_code == 200 and sent == [pinned_auth])
            denied = True
            r, sent = await dispatch("claude", path)
            r2, sent2 = await dispatch("claude", path)
            check(f"{path} strict pin relays the first 429 even with a known hard block",
                  r.status_code == r2.status_code == 429 and sent == sent2 == [pinned_auth]
                  and r.headers.get("retry-after") == "5" and "Fable spent" in r.text)

            R.STATE["accounts"]["backup"]["claims"]["7d_oi"]["utilization"] = 0.99
            before = deepcopy(R.STATE["routes"])
            r, sent = await dispatch("allbox", path)
            free, free_sent = await dispatch("tiny", path)
            check(f"{path} fallback retries elsewhere after exhaustion and leaves both routes alone",
                  r.status_code == free.status_code == 200 and sent == [pinned_auth, default_auth]
                  and free_sent == [default_auth] and R.STATE["routes"] == before)

            R.STATE["accounts"]["backup"]["claims"]["7d_oi"]["reset"] = time.time() - 1
        R.family_route("fable").update(active_account="backup", last_switch_ts=time.time(), manual_account=None)
        r, sent = await dispatch("allbox")
        check("fallback leaves a shared route pointing at the now-blocked account",
              r.status_code == 200 and R.family_route("fable")["active_account"] == "backup"
              and sent == [pinned_auth, default_auth])
        R.STATE["accounts"]["backup"]["claims"]["7d_oi"]["reset"] = time.time() - 1
        r = await ask(c, "/rotate/switch", "claude", method="POST", body=b'{"account":"backup"}',
                      headers={"content-type": "application/json"} | unlock("device:claude"))
        assert r.status_code == 200
        r, sent = await dispatch("tiny")
        check("an automatic Fable exhaustion releases only the Fable panel preference",
              r.status_code == 200 and sent == [pinned_auth, default_auth]
              and R.family_route("fable")["manual_account"] is None
              and R.family_route("default")["manual_account"] == "backup")
        r = await ask(c, "/rotate/status", "claude")
        status = r.json()
        backup = status["accounts"]["backup"]
        fable = backup["claims"]["7d_oi"]
        check("status shows separate family routes and keeps the default projection",
              status["active_by_family"] == {"default": "backup", "fable": "acct"}
              and status["active_account"] == "backup"
              and status["manual_by_family"] == {"default": "backup", "fable": None})
        check("status shows the applicable blocked claim without a synthetic 5h",
              fable["label"] == "Fable 7d" and fable["families"] == ["fable"]
              and fable["utilization"] == fable["effective_utilization"] == 1
              and fable["reset"] == fable["blocked_until"] == reset and fable["seen_at"] > 0
              and fable["freshness"] == "current" and fable["block_reason"] == "exhausted"
              and backup["eligible_by_family"] == {"default": True, "fable": False}
              and "5h" not in backup["claims"] and "effective_util_5h" not in backup)
        check("status shows Claude device pins with source and lists unavailable targets",
              status["device_pins"]["claude"] == {"account_pin": pins["claude"], "source": "config"}
              and status["device_pins"]["tiny"] == {"account_pin": None, "source": "automatic"}
              and "oaibox" not in status["device_pins"] and status["pin_targets"]["missing"] is False
              and not any(k in r.text for k in KEY.values()))
        stats = (await ask(c, "/rotate/stats", "claude")).json()
        check("stats warns for a spent Fable 7d claim",
              any("backup Fable 7d window at 100%" in a["text"] for a in stats["alerts"]))
        R.STATE["accounts"]["backup"]["claims"]["7d_oi"]["reset"] = time.time() - 1
        r = await ask(c, "/rotate/status", "claude")
        expired = r.json()["accounts"]["backup"]["claims"]["7d_oi"]
        check("status keeps expired usage as evidence while the meter awaits a reading",
              expired["utilization"] == 1 and expired["effective_utilization"] is None
              and expired["freshness"] == "awaiting_reading" and expired["block_reason"] is None)

        pins["claude"] = {"account": "missing", "mode": "strict"}
        r, sent = await dispatch("claude")
        check("a strict pin to a configured account without an available token returns 503 without dispatch",
              r.status_code == 503 and "unavailable" in r.json()["detail"] and sent == [])
        pins["allbox"] = {"account": "missing", "mode": "fallback"}
        r, sent = await dispatch("allbox")
        check("fallback can use the automatic choice when the configured target is missing",
              r.status_code == 200 and sent == [default_auth])
        pins["claude"] = {"account": "backup", "mode": "strict"}
        accounts["backup"]["disabled"] = True
        r, sent = await dispatch("claude")
        check("a strict pin to a disabled account also returns 503 without dispatch",
              r.status_code == 503 and sent == [])

        snapshot = (tmp / "state.json").read_bytes()
        auto = {"device": "claude", "account_pin": None}
        cases = [(await change(auto, "oaibox"), 401),
                 (await change(auto, **{"sec-fetch-site": "cross-site"}), 403),
                 (await change(auto, **{"content-type": "text/plain"}), 403),
                 (await change(auto | {"device": "oaibox"}), 403),
                 (await change(auto | {"account_pin": {"account": "unknown", "mode": "strict"}}), 400),
                 (await change(auto | {"use_config": True}), 400)]
        check("unauthorized, cross-site, invalid and provider-only pin writes leave the override map empty",
              all(response.status_code == expected for response, expected in cases) and not R.DEVICE_PIN_OVERRIDES)
        locked = await ask(c, "/rotate/device-pin", "claude", method="POST", body=json.dumps(auto).encode(),
                           headers={"content-type": "application/json"})
        with patch.object(R, "PANEL_PIN", None):
            closed = await change(auto)
        check("a pin write needs an unlock, and a configured panel PIN code",
              (locked.status_code, locked.json()["reason"]) == (401, "locked")
              and (closed.status_code, closed.json()["reason"]) == (403, "no_pin") and not R.DEVICE_PIN_OVERRIDES)
        gate = R.RequestAdmission(R.app, limit=1)
        gate.active = 1
        salt = b"fake-salt-16-byt"
        real_pin = (1000, salt, hashlib.pbkdf2_hmac("sha256", b"246810", salt, 1000))
        claude_auth = {"authorization": f"Bearer {KEY['claude']}"}
        with patch.object(R, "PANEL_PIN", real_pin):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=gate), base_url="http://proxy",
                                         headers=claude_auth) as gated:
                unlocked = await gated.post("/rotate/unlock", json={"pin": "246810"})
                r = await gated.post("/rotate/device-pin", json=auto)
                resets = [await gated.post("/rotate/resets", json={"target": "unknown"}),
                          await gated.post("/rotate/resets/applied", json={"id": "000000000000", "confirm": True}),
                          await gated.post("/rotate/resets/delete", json={"id": "000000000000", "confirm": True})]
        check("Auto until restart has a runtime source and works at full proxy admission",
              unlocked.status_code == 200 and r.status_code == 200
              and r.json() == {"device": "claude", "account_pin": None, "source": "runtime"} and gate.active == 1)
        check("the usage reset writes pass full proxy admission",
              [response.status_code for response in resets] == [400, 404, 404])
        status = (await ask(c, "/rotate/status", "claude")).json()
        check("status shows runtime Auto in place of a configured pin",
              status["device_pins"]["claude"] == {"account_pin": None, "source": "runtime"})
        check("a runtime pin override never writes the state file", (tmp / "state.json").read_bytes() == snapshot)
        r, sent = await dispatch("claude")
        check("runtime Auto overrides the configured strict pin", r.status_code == 200 and sent == [default_auth])
        with patch.object(R, "DEVICE_PIN_OVERRIDES", {}):
            check("a fresh override map restores config pin precedence after restart",
                  R.device_pin("claude") == (pins["claude"], "config"))
        r = await change({"device": "claude", "account_pin": {"account": "acct", "mode": "strict"}})
        check("an explicit session pin wins over the configured target",
              r.status_code == 200 and r.json()["account_pin"]["account"] == "acct" and r.json()["source"] == "runtime")
        r = await change({"device": "claude", "use_config": True})
        check("Use config clears the override and differs from runtime Auto",
              r.status_code == 200 and r.json()["account_pin"] == pins["claude"] and r.json()["source"] == "config"
              and "claude" not in R.DEVICE_PIN_OVERRIDES)


async def connection_lines(c):
    # RFC 9110 section 5.3: Connection sent on two lines is one list.
    reply["lan"] = lambda req: httpx.Response(
        200, headers=[("connection", "keep-alive"), ("connection", "x-up"), ("x-up", "1")], json={"ok": True})
    r = await ask(c, "/lan/x", "allbox")
    del reply["lan"]
    check("lan: a header named on the upstream's second Connection line is not returned",
          r.status_code == 200 and "x-up" not in r.headers)
    forwarded = []
    for up, path in (("lan", "/lan/x"), ("anthropic", "/v1/messages")):
        count = len(seen[up])
        r = await c.get("http://proxy" + path, headers=[
            ("authorization", f"Bearer {KEY['allbox']}"), ("connection", "keep-alive"),
            ("connection", "x-secret"), ("x-secret", "1")])
        forwarded.append((r.status_code, len(seen[up]) - count, "x-secret" in seen[up][-1].headers))
    check("lan and Claude path: a header named on the request's second Connection line is not forwarded",
          forwarded == [(200, 1, False), (200, 1, False)])


async def main():
    jar = http.cookiejar.CookieJar(policy=http.cookiejar.DefaultCookiePolicy(allowed_domains=[]))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=R.app), base_url="http://proxy",
                                 cookies=jar) as c:
        await forwarding(c)
        await grants(c)
        await paths(c)
        await cookies(c)
        await connection(c)
        await csp(c)
        await panel(c)
        await quota_rate_worker(c)
        await reporting(c)
        await provider_billing(c)
        check("no refresh was attempted", seen["auth"] == [])
        await connection_lines(c)
        await device_pins(c)


def load_with(devices, **overrides):
    d = fixture({"devices": devices} | overrides)
    old = R.CONFIG_PATH
    R.CONFIG_PATH = d / "config.json"
    try:
        return R.load_config()
    finally:
        R.CONFIG_PATH = old


def providers_with(specs):
    d = fixture({"devices": {}})
    return P.load_providers({"providers": specs}, d, d)


def refuses(load, arg, word):
    try:
        load(arg)
    except SystemExit as exc:
        return word in str(exc)
    return False


cfg = load_with({"x": {"key": "fake-key-x", "providers": ["lan"]}, "y": "fake-key-y"})
check("an object device entry boots with its grant",
      cfg["devices"] == {"x": "fake-key-x", "y": "fake-key-y"} and cfg["device_grants"] == {"x": ["lan"]})
pin = {"account": "missing", "mode": "strict"}
cfg = load_with({"x": {"key": "fake-key-x", "account_pin": pin}}, accounts=[
    {"name": "acct", "token_file": "tokens/acct.token"}, {"name": "missing", "token_file": "tokens/not-present.token"}])
check("a valid pin-only object grants Claude even when the pinned configured token is missing",
      cfg["account_pins"] == {"x": pin} and cfg["device_grants"] == {"x": ["anthropic"]}
      and {acct["name"] for acct in cfg["accounts"]} == {"acct"})
for label, entry, word in (
        ("an object without providers", {"key": "fake-key-x"}, "providers"),
        ("an empty providers list", {"key": "fake-key-x", "providers": []}, "providers"),
        ("a non-string provider", {"key": "fake-key-x", "providers": ["lan", 1]}, "providers"),
        ("providers as a string", {"key": "fake-key-x", "providers": "lan"}, "providers"),
        ("a misspelt \"provider\"", {"key": "fake-key-x", "provider": ["lan"]}, "providers"),
        ("an extra key", {"key": "fake-key-x", "providers": ["lan"], "note": "x"}, "providers"),
        ("a pin to an unknown account", {"key": "fake-key-x", "account_pin": pin}, "account_pin"),
        ("unknown pin mode", {"key": "fake-key-x", "account_pin": {"account": "acct", "mode": "soft"}}, "account_pin"),
        ("provider-only pin", {"key": "fake-key-x", "providers": ["lan"],
                               "account_pin": {"account": "acct", "mode": "strict"}}, "anthropic grant"),
        ("an object without a key", {"providers": ["lan"]}, "device keys")):
    check(f"device entry refused: {label}", refuses(load_with, {"x": entry}, word))
check("device entry refused: a key shared by an object and a string",
      refuses(load_with, {"x": {"key": "fake-key-x", "providers": ["lan"]}, "y": "fake-key-x"}, "unique"))


def import_with(devices):
    d = fixture({"devices": devices, "providers": {"lan": LAN_SPEC}})
    env = {**os.environ, "CLAUDE_ROTATE_CONFIG": str(d / "config.json"),
           "CLAUDE_ROTATE_STATE": str(d / "state.json"), "CLAUDE_ROTATE_AUDIT": str(d / "audit.jsonl")}
    return subprocess.run([sys.executable, "-c", "import rotator"], cwd=HERE, env=env,
                          text=True, capture_output=True, timeout=120)


child = import_with({"x": {"key": "fake-key-x", "providers": ["anthropic", "lan"]}})
check("a grant naming configured providers starts", child.returncode == 0)
child = import_with({"x": {"key": "fake-key-x", "providers": ["lan", "nope"]}})
check("a grant naming an unknown provider refuses startup",
      child.returncode != 0 and "providers contains an unknown provider" in child.stderr)

table = providers_with({"lan": LAN_SPEC, "openai": {"kind": "openai-siwc"}})
check("a valid provider table loads",
      {n: p.prefix for n, p in table.items()} == {"lan": "/lan", "openai": "/openai"} and table["lan"].down is None)
without_token = {k: v for k, v in LAN_SPEC.items() if k != "token_file"}
cases = [("a provider named anthropic", {"anthropic": {"kind": "openai-siwc"}}, "provider name"),
         ("an unknown kind", {"lan": LAN_SPEC | {"kind": "bearer"}}, "kind"),
         ("a name that is a reserved prefix", {"docs": {"kind": "openai-siwc"}}, "prefix"),
         ("a duplicate prefix", {"lan": LAN_SPEC, "lan2": LAN_SPEC | {"prefix": "/lan"}}, "prefix"),
         ("a prefix of two segments", {"lan": LAN_SPEC | {"prefix": "/lan/x"}}, "prefix"),
         ("static-bearer with an extra key", {"lan": LAN_SPEC | {"headers": {}}}, "unknown key"),
         ("upstream with user info", {"lan": LAN_SPEC | {"upstream": "https://u:p@lan.example/api"}}, "upstream"),
         ("upstream with a query", {"lan": LAN_SPEC | {"upstream": "https://lan.example/api?x=1"}}, "upstream"),
         ("upstream with a fragment", {"lan": LAN_SPEC | {"upstream": "https://lan.example/api#x"}}, "upstream"),
         ("upstream not http(s)", {"lan": LAN_SPEC | {"upstream": "ftp://lan.example/api"}}, "upstream"),
         ("upstream without a host", {"lan": LAN_SPEC | {"upstream": "https://:8080/api"}}, "upstream"),
         ("upstream with a nonnumeric port", {"lan": LAN_SPEC | {"upstream": "https://lan.example:abc/api"}}, "upstream"),
         ("upstream with port 0", {"lan": LAN_SPEC | {"upstream": "https://lan.example:0/api"}}, "upstream"),
         ("upstream with port 65536", {"lan": LAN_SPEC | {"upstream": "https://lan.example:65536/api"}}, "upstream"),
         ("static-bearer without token_file", {"lan": without_token}, "token_file"),
         ("static-bearer with a blank token_file", {"lan": LAN_SPEC | {"token_file": " "}}, "token_file")]
cases += [(f"reserved prefix {p}", {"lan": LAN_SPEC | {"prefix": p}}, "prefix")
          for p in ("/v1", "/api", "/rotate", "/docs", "/redoc", "/anthropic")]
cases += [(f"openai-siwc with {k}", {"openai": {"kind": "openai-siwc", k: "https://evil.example"}}, "unknown key")
          for k in ("upstream", "auth_url")]
cases += [("openai-siwc with credential_file, from an earlier build",
           {"openai": {"kind": "openai-siwc", "credential_file": "tokens/openai.json"}}, "credentials/<provider-name>.json")]
cases += [(f"openai-siwc with weight {w!r}", {"openai": {"kind": "openai-siwc", "weight": w}}, "weight must be a number > 0")
          for w in (0, -1, "1", True, None, float("nan"), float("inf"), [1])]
cases += [("static-bearer with a weight", {"lan": LAN_SPEC | {"weight": 1}}, "unknown key")]
for label, specs, word in cases:
    check(f"provider refused: {label}", refuses(providers_with, specs, word))
weights = providers_with({"pro": {"kind": "openai-siwc", "weight": 0.9}, "plain": {"kind": "openai-siwc"}})
check("an openai-siwc weight is reported in its status, 1 by default",
      weights["pro"].status()["weight"] == 0.9 and weights["plain"].status()["weight"] == 1)

variant = {"slug": "astra-team", "base": "gpt-6.2-astra", "context_window": 700000, "display_suffix": " (Team)"}
for label, value, message in (
        ("not an array", None, "must be an array"),
        ("missing fields", [{"slug": "astra-team"}], "must contain"),
        ("unknown field", [variant | {"display_name": "Team"}], "must contain"),
        ("bad slug", [variant | {"slug": "has space"}], "slug and base"),
        ("bad base", [variant | {"base": []}], "slug and base"),
        ("zero window", [variant | {"context_window": 0}], "positive integer or 'max'"),
        ("boolean window", [variant | {"context_window": True}], "positive integer or 'max'"),
        ("unknown window keyword", [variant | {"context_window": "maximum"}], "positive integer or 'max'"),
        ("blank suffix", [variant | {"display_suffix": " "}], "display_suffix"),
        ("duplicate slug", [variant, variant], "duplicate slug"),
        ("self alias", [variant | {"base": "astra-team"}], "must be upstream models"),
        ("chained alias", [variant | {"base": "other"}, variant | {"slug": "other"}], "must be upstream models"),
):
    check(f"model_variants rejects {label}", refuses(providers_with, {
        "openai": {"kind": "openai-siwc", "model_variants": value}}, message))
check("static-bearer rejects model_variants", refuses(providers_with,
      {"lan": LAN_SPEC | {"model_variants": []}}, "unknown key"))

asyncio.run(main())
print(f"\nall {PASS} checks passed")
