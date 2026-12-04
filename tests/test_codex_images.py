"""Codex's image and search requests under an openai-siwc provider with "images": true
(rotator.codex_proxy, providers.CodexLogin): which requests go to the ChatGPT backend
and which stay on the Sign in with ChatGPT route, the backend's header allowlist and
the actor header dropped on every route, image answers relayed or replaced, the Codex
login's refresh, refusals and status, request sizes, the large-body budget and the
image line, and the quota headers in /rotate/status and /rotate/stats. Every upstream
is an httpx.MockTransport; the config, tokens and both logins are fake files in a
temporary directory, and the JWTs are made here.

  python3 tests/test_codex_images.py
"""
import asyncio
import base64
import gzip
import hashlib
import io
import json
import os
import stat
import sys
import tempfile
import threading
import time
import tracemalloc
import zlib
from contextlib import suppress
from pathlib import Path
from unittest.mock import patch

import httpx

PASS = 0


def check(name, cond):
    global PASS
    print(("ok  " if cond else "FAIL") + " " + name)
    if not cond:
        sys.exit(1)
    PASS += 1


async def no_network(self, request):
    raise AssertionError(f"real network request to {request.url.host}")


httpx.AsyncHTTPTransport.handle_async_request = no_network


def b64(obj):
    return base64.urlsafe_b64encode(json.dumps(obj).encode()).rstrip(b"=").decode()


def jwt(**claims):
    """JWT-shaped, unsigned: the gateway reads only the exp claim, unverified."""
    return f"{b64({'alg': 'RS256', 'typ': 'JWT'})}.{b64(claims)}.fake-signature"


SECRETS = set()  # every fake secret handed out, for the leak checks
CODEX_SECRETS = set()  # the Codex login's tokens, which only the backend may see


def secret(value, codex=False):
    SECRETS.add(value)
    if codex:
        CODEX_SECRETS.add(value)
    return value


NOW = int(time.time())
DESK, LANONLY = secret("dev-desk-fake-key"), secret("dev-lanonly-fake-key")
SIWC = {name: (secret(f"fake-siwc-{name}-access"), secret(f"fake-siwc-{name}-refresh"))
        for name in ("openai", "plain", "draw")}
LAN_TOKEN, CLAUDE_TOKEN = secret("fake-lan-token"), secret("fake-claude-a")
CX_CLIENT, CX_ACCOUNT = "app_fake_codex_client", "fake-chatgpt-account-0001"
BACKEND = "https://chatgpt.com/backend-api/codex/images/"
TOKEN_URL = "https://auth.openai.com/oauth/token"


def codex_record(n, expires_in=3600):
    """The record install-credential --images writes."""
    exp = int(time.time()) + expires_in
    return {"access_token": secret(jwt(exp=exp, sub="fake-user", n=n), True),
            "refresh_token": secret(f"fake-cx-refresh-{n}", True), "client_id": CX_CLIENT,
            "account_id": CX_ACCOUNT, "expires_at": exp, "source": "codex login",
            "saved_at": "2026-11-25T10:00:00+00:00", "refresh_saved_at": int(time.time())}


tmp = Path(tempfile.mkdtemp())
(tmp / "tokens").mkdir()
(tmp / "tokens" / "a.token").write_text(CLAUDE_TOKEN + "\n")
(tmp / "lan.token").write_text(LAN_TOKEN + "\n")
CREDS = tmp / "credentials"
CREDS.mkdir(mode=0o700)
for _name, (_access, _refresh) in SIWC.items():
    (CREDS / f"{_name}.json").write_text(json.dumps({
        "access_token": _access, "refresh_token": _refresh, "client_id": "fake-siwc-client",
        "expires_at": NOW + 30 * 86400}))
CX_PATH = CREDS / "openai.codex.json"  # "draw" has images on and no login
CX_PATH.write_text(json.dumps(codex_record(1)))
(tmp / "config.json").write_text(json.dumps({
    "accounts": [{"name": "a", "token_file": "tokens/a.token"}],
    "devices": {"desk": {"key": DESK, "providers": ["anthropic", "lan", "openai", "plain", "draw"]},
                "lanonly": {"key": LANONLY, "providers": ["lan"]}},
    "providers": {"lan": {"kind": "static-bearer", "upstream": "http://lan.test/base", "token_file": "lan.token"},
                  "openai": {"kind": "openai-siwc", "images": True},
                  "plain": {"kind": "openai-siwc", "model_variants": []},
                  "draw": {"kind": "openai-siwc", "images": True, "model_variants": [
                      {"slug": "astra-team", "base": "gpt-6.2-astra", "context_window": 700000,
                       "display_suffix": " (Team)"}]}},
    "max_concurrent_requests": 32, "refresh_idle_s": 0, "hold_max_s": 0, "memory_shed_percent": 0}))
for _var in list(os.environ):
    if _var.startswith("CLAUDE_ROTATE_") or _var.lower().endswith("_proxy"):
        del os.environ[_var]
os.environ.update(CLAUDE_ROTATE_CONFIG=str(tmp / "config.json"),
                  CLAUDE_ROTATE_STATE=str(tmp / "state.json"),
                  CLAUDE_ROTATE_AUDIT=str(tmp / "audit.jsonl"))

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import providers as P  # noqa: E402
import rotator as R  # noqa: E402


class Upstream:
    """Records each request and answers with self.answer(request), sync or async."""

    def __init__(self, answer):
        self.calls, self.answer = [], answer

    async def __call__(self, request):
        self.calls.append(request)
        response = self.answer(request)
        return await response if asyncio.iscoroutine(response) else response


class Body(httpx.AsyncByteStream):
    """An upstream body in these chunks; an exception among them is raised there and an
    asyncio.Event is waited on."""

    def __init__(self, *items):
        self.items, self.closed = items, False
        self.reading = asyncio.Event()

    async def __aiter__(self):
        self.reading.set()
        for item in self.items:
            if isinstance(item, BaseException):
                raise item
            if isinstance(item, asyncio.Event):
                await item.wait()
            else:
                yield item

    async def aclose(self):
        self.closed = True


def js(obj):
    return json.dumps(obj).encode()


IMAGE = js({"created": 1764000000, "data": [{"b64_json": "aGVsbG8gZm94"}], "usage": {"total_tokens": 0}})
CLAUDE_ANSWER = {"id": "msg_1", "type": "message", "role": "assistant", "model": "claude-x",
                 "content": [{"type": "text", "text": "hi"}], "stop_reason": "end_turn",
                 "usage": {"input_tokens": 7, "output_tokens": 3, "cache_read_input_tokens": 0,
                           "cache_creation_input_tokens": 0}}


def image_ok(request):
    return httpx.Response(200, headers={"content-type": "application/json"}, content=IMAGE)


def ok(request):
    return httpx.Response(200, json={"ok": True})


def unexpected_refresh(request):
    return httpx.Response(500, json={"error": "unexpected refresh"})


def mock(client, upstream):
    client._mounts = {}
    client._transport = httpx.MockTransport(upstream)


claude = Upstream(lambda request: httpx.Response(200, json=CLAUDE_ANSWER))
lan = Upstream(ok)
siwc = {name: Upstream(ok) for name in SIWC}  # api.openai.com, one stand-in per provider
siwc_auth = Upstream(unexpected_refresh)  # auth.openai.com for the providers' own credentials
backend = Upstream(image_ok)  # chatgpt.com/backend-api/codex
cx_auth = Upstream(unexpected_refresh)  # auth.openai.com for the Codex logins
OAI, PLAIN, DRAW = R.PROVIDERS["openai"], R.PROVIDERS["plain"], R.PROVIDERS["draw"]
mock(R.client, claude)
mock(R.PROVIDERS["lan"].client, lan)
for _name in SIWC:
    mock(R.PROVIDERS[_name].client, siwc[_name])
    mock(R.PROVIDERS[_name].auth, siwc_auth)
for _prov in (OAI, DRAW):
    mock(_prov.images.client, backend)
    mock(_prov.images.auth, cx_auth)


def new_login(rec):
    """A restart of OAI's images login on this record file."""
    CX_PATH.write_text(json.dumps(rec))
    login = P.CodexLogin("openai", tmp)
    mock(login.client, backend)
    mock(login.auth, cx_auth)
    OAI.images = login
    return login


C = None  # client into the app, made in main()


def rows():
    try:
        return [json.loads(line) for line in R.AUDIT_PATH.read_text().splitlines()]
    except FileNotFoundError:
        return []


def one(new):
    return new[0] if len(new) == 1 else {}


def gate():
    if R.app.middleware_stack is None:
        R.app.middleware_stack = R.app.build_middleware_stack()
    node = R.app.middleware_stack
    while not isinstance(node, R.RequestAdmission):
        node = node.app
    return node


def idle():
    """Image slots, waiters, large-body bytes and admission slots all back to 0."""
    return (R.IMAGE_LINE.active, R.IMAGE_LINE.waiting, R.LARGE_BODIES.held, gate().active) == (0, 0, 0, 0)


async def call(method, path, content=None, headers=None, key=DESK):
    """(response, audit records the request added)."""
    before = len(rows())
    r = await asyncio.wait_for(C.request(method, path, content=content,
                                         headers={"authorization": f"Bearer {key}"} | (headers or {})), 10)
    return r, rows()[before:]


async def direct(method, path, body=b"", gone=None, cut_after_body=False, sent=None, reads=None, headers=None,
                 key=DESK, partial=False):
    """Run the app with a hand-made receive and send, as Uvicorn would (ASGI spec 2.3).
    receive hands over the body, then blocks until `gone` is set and reports a
    disconnect; cut_after_body sets `gone` at the first nonempty response chunk.
    Returns (response start message, response body); `sent` collects the messages,
    `reads` one entry per receive() call; `partial` hands over half the body, then stalls."""
    gone = gone or asyncio.Event()
    sent, delivered = [] if sent is None else sent, False

    async def receive():
        nonlocal delivered
        if reads is not None:
            reads.append(1)
        if not delivered:
            delivered = True
            if partial:
                return {"type": "http.request", "body": body[:len(body) // 2], "more_body": True}
            return {"type": "http.request", "body": body, "more_body": False}
        await gone.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)
        if cut_after_body and message["type"] == "http.response.body" and message.get("body"):
            gone.set()

    extra = headers
    headers = [(b"host", b"proxy"), (b"authorization", f"Bearer {key}".encode())]
    if body and extra is None:
        headers += [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]
    headers += extra or []
    scope = {"type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"}, "http_version": "1.1",
             "method": method, "scheme": "http", "path": path, "raw_path": path.encode(),
             "query_string": b"", "root_path": "", "headers": headers,
             "client": ("127.0.0.1", 40000), "server": ("proxy", 80)}
    await asyncio.wait_for(R.app(scope, receive, send), 10)
    start = next((m for m in sent if m["type"] == "http.response.start"), {})
    return start, b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")


async def until(cond, timeout=5.0):
    deadline = time.monotonic() + timeout
    while not cond():
        if time.monotonic() > deadline:
            return False
        await asyncio.sleep(0.005)
    return True


def leaks(request, values):
    """Whether any of these strings is in the request's headers or body."""
    blob = b"\n".join(v for _, v in request.headers.raw) + b"\n" + request.content
    return any(v.encode() in blob for v in values)


# What Codex sends with an image request, plus what must not pass.
HDRS = {"content-type": "application/json", "originator": "codex_cli_rs",
        "user-agent": "codex_cli_rs/0.172.0 (fake)", "x-codex-image-turn-id": "fake-turn-1",
        "x-openai-actor-authorization": "claude-rotate",
        "x-codex-turn-metadata": '{"repository":"fake-secret-repo"}', "cookie": "session=fake-cookie",
        "x-unlisted": "fake-unlisted", "accept": "application/x-from-client",
        "chatgpt-account-id": "fake-client-account"}
FROM_CLIENT = ("content-type", "originator", "user-agent", "x-codex-image-turn-id")
MAY_REACH = set(FROM_CLIENT) | {"authorization", "chatgpt-account-id", "accept-encoding",  # the gateway's
                                "host", "accept", "connection", "content-length"}  # httpx's own
NEVER = ("x-openai-actor-authorization", "x-codex-turn-metadata", "cookie", "x-unlisted")
# Non-ASCII and odd spacing, so a re-encoded body would show.
PROMPT = '{"model":"gpt-image-2",  "prompt":"a red fox, «renard» — \U0001f98a","size":"1024x1024"}'.encode()


async def history_checks():
    for history in R.quota_histories().values():
        history.series.clear()
    start = int(time.time()) // 300 * 300 + 10
    now = start
    reset = start + 3600
    poll = {"plan_type": "prolite", "rate_limit": {
        "primary_window": {"used_percent": 95, "limit_window_seconds": 18000, "reset_at": reset},
        "secondary_window": {"used_percent": 34, "limit_window_seconds": 604800, "reset_at": reset}},
        "additional_rate_limits": [{"metered_feature": "old-limit", "rate_limit": {
            "primary_window": {"used_percent": 0, "limit_window_seconds": 86400}}}]}
    status = 200
    image_used = 12

    def backend_answer(request):
        if request.url.path == "/backend-api/wham/usage":
            return httpx.Response(status, json=poll)
        return httpx.Response(200, headers={
            "content-type": "application/json", "x-codex-active-limit": "imagegen_premium",
            "x-codex-primary-used-percent": str(image_used), "x-codex-primary-window-minutes": "1440"},
            content=IMAGE)

    def points(provider, limit, minutes):
        return next((s["points"] for s in provider.quota_history.snapshot(now)
                     if (s["limit"], s["minutes"]) == (limit, minutes)), [])

    with patch.object(time, "time", lambda: now):
        backend.answer, OAI.images.usage_at = backend_answer, 0
        await OAI.maintain()
        now += 1
        await OAI.maintain()
        check("a skipped poll makes no observation, and a successful zero is recorded",
              points(OAI, "codex", 300) == [[start, 95, reset, "usage"]]
              and points(OAI, "old_limit", 1440) == [[start, 0, None, "usage"]])
        now += 299
        windows = poll["rate_limit"]
        windows["primary_window"], windows["secondary_window"] = windows["secondary_window"], windows["primary_window"]
        del poll["additional_rate_limits"]
        await OAI.maintain()
        check("unchanged polls survive a primary/secondary swap, and omitted limits retain history",
              points(OAI, "codex", 300) == [[start, 95, reset, "usage"], [now, 95, reset, "usage"]]
              and len(points(OAI, "codex", 10080)) == 2
              and points(OAI, "old_limit", 1440) == [[start, 0, None, "usage"]])
        siwc["openai"].answer = lambda request: httpx.Response(200, headers={
            "x-codex-secondary-used-percent": "88", "x-codex-secondary-window-minutes": "10080"}, json={"ok": True})
        now += 1
        await call("POST", "/openai/v1/responses", content=js({"model": "gpt-5.1-codex"}))
        check("a later header reading wins when a usage poll shares its bucket",
              points(OAI, "codex", 10080) == [[start, 34, reset, "usage"], [now, 88, None, "inference"]])
        now += 299
        status = 503
        before = OAI.quota_history.snapshot(now)
        await OAI.maintain()
        check("a failed poll makes no observation", OAI.quota_history.snapshot(now) == before)

        await call("POST", "/openai/v1/images/generations", content=PROMPT)
        now += 1.25
        image_used = 0
        await call("POST", "/openai/v1/images/generations", content=PROMPT)
        check("an image burst keeps the last reading in its UTC bucket with its receipt time",
              points(OAI, "imagegen_premium", 1440) == [[now, 0, None, "images"]])
        siwc["plain"].answer = lambda request: httpx.Response(200, headers={
            "x-codex-secondary-used-percent": "80", "x-codex-secondary-window-minutes": "300",
            "x-codex-primary-used-percent": "32"}, json={"ok": True})
        await call("POST", "/plain/v1/responses", content=js({"model": "gpt-5.1-codex"}))
        check("inference captures a secondary window on a second provider and skips unknown durations",
              PLAIN.quota_history.snapshot(now) == [
                  {"limit": "codex", "minutes": 300, "points": [[now, 80, None, "inference"]]}]
              and len(points(OAI, "codex", 300)) == 2)
        await call("POST", "/openai/v1/responses", content=js({"model": "gpt-5.1-codex"}))
        headers = {"authorization": f"Bearer {DESK}"}
        meters = (await C.get("/rotate/status", headers=headers)).json()["providers"]["openai"]["quotas"]["codex"]
        check("a weekly-only header keeps the 5h meter and its original receipt time even after a slot swap",
              meters["secondary"] == {"window_minutes": 300, "used_percent": 95, "resets_at": reset,
                                      "seen_at": start + 300}
              and meters["primary"] == {"window_minutes": 10080, "used_percent": 88, "resets_at": None,
                                        "seen_at": int(now)}
              and meters["plan"] == "prolite")
        alerts = (await C.get("/rotate/stats", headers=headers)).json()["alerts"]
        check("the 5h warning survives and only the weekly history gets a new observation",
              any(a["text"].startswith("provider openai: quota codex at 95%") for a in alerts)
              and points(OAI, "codex", 300) == [[start, 95, reset, "usage"], [start + 300, 95, reset, "usage"]]
              and points(OAI, "codex", 10080)[-1] == [now, 88, None, "inference"]
              and len(points(OAI, "codex", 10080)) == 3)
        saved = R.quota_history_snapshot(now)
        admission = gate()
        admission.active = admission.limit
        try:
            reply = await C.get("/rotate/quota-history", headers={"authorization": f"Bearer {DESK}"})
        finally:
            admission.active = 0
        check("the uncached history endpoint serves observations even at proxy capacity",
              reply.status_code == 200 and reply.headers["cache-control"] == "no-store"
              and reply.json()["as_of"] == now
              and {n: [{k: e[k] for k in ("limit", "minutes", "points")} for e in series]
                   for n, series in reply.json()["providers"].items()} == saved)
        served = {(e["limit"], e["minutes"]): e for e in reply.json()["providers"]["openai"]}
        check("the Codex weekly entry adds a projection, eta and note; other entries do not",
              served["codex", 10080] | R.codex_projection(served["codex", 10080]["points"], now, 10080)
              == served["codex", 10080] and "projection" in served["codex", 10080]
              and all("projection" not in e for key, e in served.items() if key != ("codex", 10080)))
        day = 86400
        synthetic = [[now - 4 * day, 5, now + day, "usage"], [now - 3 * day, 10, now + day, "usage"],
                     [now - day / 2, 20, now + day, "usage"], [now - 600, 30, now + day, "usage"]]
        silent = [[now - 5 * day, 40, now + day, "usage"], [now - 4 * day, 100, now + day, "usage"]]  # at its limit, no reading for 4 days
        outlook = {"series": [[now - 3 * day, 5, 100], [now - 2 * day, 5, 100], [now - day / 2, 6, 100], [now, 7, 100]],
                   "projection": [[now, 7, 100], [now + day, 9, 100]]}
        with patch.object(R, "quota_history_snapshot", lambda t: {
                "openai": [{"limit": "codex", "minutes": 10080, "points": [list(p) for p in synthetic]}],
                "quiet": [{"limit": "codex", "minutes": 10080, "points": [list(p) for p in silent]}]}), \
                patch.object(R, "weekly_outlook", lambda t: {k: list(v) for k, v in outlook.items()}):
            get = lambda path: C.get(path, headers={"authorization": f"Bearer {DESK}"})
            full, trimmed = (await get("/rotate/quota-history")).json(), (await get("/rotate/quota-history?days=1")).json()
            entry = trimmed["providers"]["openai"][0]
            check("?days=N serves the last N days of quota history and the newest reading before them, "
                  "the projection still from all of it",
                  full["providers"]["openai"][0]["points"] == synthetic and entry["points"] == synthetic[1:]
                  and entry["projection"] == R.codex_projection(synthetic, now, 10080)["projection"])
            quiet = trimmed["providers"]["quiet"][0]
            check("a series with no reading in the range keeps its last one and its projection",
                  quiet["points"] == silent[1:] and quiet["projection"]
                  and quiet["projection"] == R.codex_projection(silent, now, 10080)["projection"])
            status_full, status_day = (await get("/rotate/status")).json(), (await get("/rotate/status?days=1")).json()
            year = (await get("/rotate/status?days=365")).json()["weekly"]
            check("?days=N trims the weekly series in status and keeps the projection",
                  status_full["weekly"].pop("history_from") and status_full["weekly"] == outlook
                  and status_day["weekly"]["series"] == outlook["series"][1:]
                  and year.pop("history_from") and year.pop("archive_step") and year.pop("archive_until") and year == outlook
                  and status_day["weekly"]["projection"] == outlook["projection"])
            for bad in ("0", "366", "x", "1.5", "-1", "", "\u0661", "9" * 5000):
                replies = [await get(f"/rotate/{path}?days={bad}") for path in ("status", "quota-history")]
                check(f"days={bad[:8]!r} is refused", all(r.status_code == 400 and "days" in r.json()["error"] for r in replies))
        body = (await C.get("/rotate/status", headers={"authorization": f"Bearer {DESK}"})).json()
        check("status still serves latest figures without including quota history",
              body["providers"]["openai"]["quotas"] == OAI.quotas
              and "quota_history" not in body["providers"]["openai"] and "quota_history" not in body)
        path = R.QUOTA_HISTORY_PATH
        with patch.object(Path, "replace", side_effect=OSError("temporary disk error")):
            R.save_quota_history(now)
        check("a failed history write surfaces an error and keeps dirty observations",
              R.STORAGE_ERRORS["quota_history_write"]["count"] == 1 and OAI.quota_history.dirty
              and not path.exists() and not list(tmp.glob(".provider_quota_history.*.tmp")))
        R.save_quota_history(now)
        mtime = path.stat().st_mtime_ns
        R.save_quota_history(now)
        check("the next write retries successfully and clean history is left alone",
              json.loads(path.read_text()) == {"version": 1, "providers": saved}
              and stat.S_IMODE(path.stat().st_mode) == 0o600 and path.stat().st_mtime_ns == mtime)
        for p in (OAI, PLAIN, DRAW):
            p.quota_history = P.QuotaHistory()
        R.QUOTAS_PATH.write_text(json.dumps(R.quota_figures()))
        OAI.quotas = {}
        R.load_quotas()
        check("loading the populated latest cache restores meters and their timestamps without history points",
              OAI.quotas.get("codex") == meters and not R.quota_history_snapshot(now))
        R.load_quota_history()
        check("restart restores observations exactly", R.quota_history_snapshot(now) == saved)

        for malformed in ("{not json", '{"version":2,"providers":{}}'):
            for p in (OAI, PLAIN, DRAW):
                p.quota_history = P.QuotaHistory()
            path.write_text(malformed)
            R.load_quota_history()
            check("bad JSON or unsupported version starts with empty history", not R.quota_history_snapshot(now))
        good = [start, 11, None, "usage"]
        valid = {"limit": "codex", "minutes": 300, "points": [
            [start + 300, 20, reset, "usage"], [start + 290, 12, None, "images"], good,
            [now + 1, 50, None, "usage"], [now - 32*86400, 70, None, "usage"], [now, 101, None, "usage"],
            [now, float("nan"), None, "usage"], [now, 10, False, "usage"], [now, 10, None, {}], "bad"]}
        path.write_text(json.dumps({"version": 1, "providers": {
            "openai": [valid, {"limit": "<invalid>", "minutes": 300, "points": [good]}, None],
            "lan": [valid], "removed": [valid]}}))
        R.load_quota_history()
        check("mixed history loads only configured OpenAI series and valid, sorted, deduplicated points",
              R.quota_history_snapshot(now) == {"openai": [{"limit": "codex", "minutes": 300, "points": [
                  [now - 32*86400, 70, None, "usage"], good, [start + 300, 20, reset, "usage"]]}]})
        R.save_quota_history(now)
        check("a loaded reading older than the live window goes to the archive at the next save",
              R.quota_history_snapshot(now)["openai"][0]["points"] == [good, [start + 300, 20, reset, "usage"]]
              and [r for r in R.QUOTA_ARCHIVE.window(now - 40 * 86400, now)[0] if r[0] == "openai"] == [
                  ["openai", "codex", 300, [now - 32*86400, 70, None, "usage"]]])
        archived = R.QUOTA_ARCHIVE.window(now - 40 * 86400, now + 1)[0]
        check("the saved history of providers no longer configured goes to the archive, not away",
              {r[0] for r in archived} == {"openai", "lan", "removed"} and not R.QUOTA_ORPHANS
              and [r[3] for r in archived if r[0] == "removed"] == sorted(
                  [r[3] for r in archived if r[0] == "removed"]) and len([r for r in archived if r[0] == "removed"]) >= 2
              and set(json.loads(R.QUOTA_HISTORY_PATH.read_text())["providers"]) == {"openai"})
        OAI.record_quotas({"short": {"primary": {"window_minutes": 0, "used_percent": 10, "resets_at": reset}},
                           "overflow": {"primary": {"window_minutes": 300, "used_percent": 101, "resets_at": reset}}},
                          "usage", now)
        check("nonpositive durations and out-of-range usage update latest figures only",
              set(OAI.quotas) >= {"short", "overflow"} and len(OAI.quota_history.series) == 1)

        for i in range(17):
            now += 1
            OAI.record_quotas({f"limit_{i}": {"primary": {"window_minutes": 60, "used_percent": 20,
                                                        "resets_at": None}}}, "inference", now)
        series = OAI.quota_history.series
        check("a provider keeps its 16 newest series",
              set(series) == {(f"limit_{i}", 60) for i in range(1, 17)})
        async with R.lifespan(R.app):
            pass
        check("orderly shutdown flushes pending observations",
              json.loads(path.read_text())["providers"] == R.quota_history_snapshot(now))
        # A later clock for this check only: past 30 days the fixture's refresh token has expired.
        R.save_quota_history(now + (P.HISTORY_DAYS + 1) * 86400 + 1)
        check("idle maintenance moves expired observations from memory and disk to the archive",
              not OAI.quota_history.series and not json.loads(path.read_text())["providers"])

        poll = {"additional_rate_limits": [
            {"metered_feature": f"limit_{i:02d}", "rate_limit": {
                "primary_window": {"used_percent": 10, "limit_window_seconds": 3600}}}
            for i in range(17)]}
        status = 200
        with patch.object(OAI.images, "_remaining", return_value=86400):
            for _ in range(20):
                now += P.USAGE_POLL_S
                await OAI.maintain()
        series = OAI.quota_history.snapshot(now)
        check("twenty identical polls with seventeen windows retain twenty points in the same sixteen series",
              [s["limit"] for s in series] == [f"limit_{i:02d}" for i in range(1, 17)]
              and all(len(s["points"]) == 20 for s in series))

        now += P.USAGE_POLL_S
        weekly_seen, weekly_reset = now, int(now) + 3600
        poll = {"rate_limit": {"primary_window": {
            "used_percent": 95, "limit_window_seconds": 604800, "reset_at": weekly_reset}}}
        with patch.object(OAI.images, "_remaining", return_value=86400):
            await OAI.maintain()
        siwc["openai"].answer = lambda request: httpx.Response(200, headers={
            "x-codex-primary-used-percent": "4", "x-codex-primary-window-minutes": "300"}, json={"ok": True})
        now += 1
        await call("POST", "/openai/v1/responses", content=js({"model": "gpt-5.1-codex"}))
        meters = (await C.get("/rotate/status", headers=headers)).json()["providers"]["openai"]["quotas"]["codex"]
        alerts = (await C.get("/rotate/stats", headers=headers)).json()["alerts"]
        check("a new duration uses the empty slot and keeps the weekly meter and warning",
              meters["primary"] == {"window_minutes": 10080, "used_percent": 95, "resets_at": weekly_reset,
                                    "seen_at": int(weekly_seen)}
              and meters["secondary"] == {"window_minutes": 300, "used_percent": 4, "resets_at": None,
                                          "seen_at": int(now)}
              and any(a["text"].startswith("provider openai: quota codex at 95%") for a in alerts)
              and points(OAI, "codex", 10080) == [[weekly_seen, 95, weekly_reset, "usage"]]
              and points(OAI, "codex", 300) == [[now, 4, None, "inference"]])


async def search_checks():
    path = "/openai/v1/alpha/search"
    image_path = "/openai/v1/images/generations"
    url = P.CODEX_BACKEND + "/alpha/search"
    query, result = "fake-private-search-query", "fake-private-search-result"
    body = js({"id": "fake-search", "model": "gpt-5.1-codex", "input": [
        {"type": "message", "role": "user", "content": [{"type": "input_text", "text": query}]}],
        "commands": {"search_query": [{"q": query}]}})
    answer = js({"output": result, "results": []})
    login = new_login(codex_record(14))
    OAI.quota_history.prune(time.time())
    quota_reset = int(time.time()) + 600
    backend.answer = lambda request: httpx.Response(200, headers={
        "content-type": "application/json", "set-cookie": "session=fake",
        "x-codex-active-limit": "search_tool", "x-codex-primary-used-percent": "19",
        "x-codex-primary-window-minutes": "300", "x-codex-primary-reset-at": str(quota_reset)},
        stream=Body(answer))
    with patch.object(R.IMAGE_LINE, "enter", side_effect=AssertionError("search entered the image queue")), \
         patch.object(R.LARGE_BODIES, "take", side_effect=AssertionError("search took an image body slot")):
        r, new = await call("POST", path + "?ignore=fake", content=body, headers=HDRS)
    sent = backend.calls[-1]
    allowed = {"content-type", "originator", "user-agent", "x-codex-turn-metadata", "accept"}
    check("search sends the original JSON to the pinned backend with the Codex login and only its allowed headers",
          r.status_code == 200 and r.content == answer and str(sent.url) == url and sent.method == "POST"
          and sent.content == body and all(sent.headers.get(k) == HDRS[k] for k in allowed)
          and set(sent.headers) <= allowed | (MAY_REACH - set(FROM_CLIENT))
          and sent.headers["authorization"] == f"Bearer {login.rec['access_token']}"
          and sent.headers["chatgpt-account-id"] == CX_ACCOUNT and not leaks(sent, [DESK])
          and r.headers["x-rotate-provider"] == "openai" and "set-cookie" not in r.headers)
    rec = one(new)
    check("search audit records status, response bytes and duration without the query, metadata or result",
          rec.get("route") == "codex-search" and rec.get("status") == 200 and rec.get("bytes") == len(answer)
          and rec.get("path") == path and type(rec.get("duration_s")) in (int, float)
          and not any(s in json.dumps(new) for s in (query, result, "fake-secret-repo")))
    history = OAI.quota_history.snapshot(time.time())
    check("search quota headers update the meters and enter history as inference",
          OAI.quotas.get("search_tool", {}).get("primary", {}).get("used_percent") == 19
          and any(s["limit"] == "search_tool" and s["minutes"] == 300
                  and s["points"][-1][1:] == [19, quota_reset, "inference"] for s in history))
    nb = len(backend.calls)
    r, new = await call("POST", "/plain/v1/alpha/search", content=body, headers=HDRS)
    sent = siwc["plain"].calls[-1]
    check("search without images enabled still uses Sign in with ChatGPT",
          r.status_code == 200 and len(backend.calls) == nb and "route" not in one(new)
          and str(sent.url) == P.SIWC_API + "/v1/alpha/search"
          and sent.headers["authorization"] == f"Bearer {SIWC['plain'][0]}"
          and "x-openai-actor-authorization" not in sent.headers)

    nc = len(siwc["draw"].calls)
    DRAW.images.path.write_text("{}")
    invalid = P.CodexLogin("draw", tmp)
    with patch.object(Path, "read_text", side_effect=PermissionError):
        unreadable = P.CodexLogin("draw", tmp)
    for failed_login, reason in ((DRAW.images, "no credential"), (invalid, "lacks a token"),
                                 (unreadable, "is unreadable")):
        with patch.object(DRAW, "images", failed_login):
            r, new = await call("POST", "/draw/v1/alpha/search", content=body)
        check(f"images-enabled search returns 503 without switching upstream ({reason})",
              r.status_code == 503 and reason in r.json()["error"]["message"]
              and len(backend.calls) == nb and len(siwc["draw"].calls) == nc
              and one(new).get("route") == "codex-search" and one(new).get("status") == 503)
    with patch.object(R, "MAX_REQUEST_BYTES", len(body) - 1), patch.object(R, "MAX_IMAGE_REQUEST_BYTES", len(body)):
        r, _ = await call("POST", path, content=body, headers=HDRS)
    check("search over max_request_bytes gets 413 before the backend call",
          r.status_code == 413 and len(backend.calls) == nb)
    stream = Body(answer[:-1], answer[-1:])
    backend.answer = lambda request: httpx.Response(
        200, headers={"content-type": "application/json"}, stream=stream)
    with patch.object(R, "MAX_SEARCH_RESPONSE_BYTES", len(answer) - 1):
        r, new = await call("POST", path, content=body, headers=HDRS)
    check("an oversized search answer without Content-Length is closed and replaced with JSON 502",
          stream.closed and r.status_code == 502 and r.json()["error"]["type"] == "api_error"
          and "upstream response too large" in r.text and result not in r.text
          and one(new).get("status") == 502 and one(new).get("upstream_status") == 200 and one(new).get("bytes") == 0)

    gone = asyncio.Event()
    stream = Body(answer[:8], asyncio.Event())
    backend.answer = lambda request: httpx.Response(200, stream=stream)
    before = len(rows())
    task = asyncio.create_task(direct("POST", path, body, gone=gone))
    await asyncio.wait_for(stream.reading.wait(), 2)
    gone.set()
    head, _ = await asyncio.wait_for(task, 2)
    rec = one(rows()[before:])
    check("disconnecting during buffered search closes the upstream and releases admission with 499",
          head.get("status") == 499 and stream.closed and idle()
          and rec.get("route") == "codex-search" and rec.get("status") == 499 and rec.get("bytes") == 0)

    page = Body(b"<html>fake backend challenge</html>")
    backend.answer = lambda request: httpx.Response(403, headers={"content-type": "text/html"}, stream=page)
    r, new = await call("POST", path, content=body)
    check("an HTML search error becomes short JSON with the original status",
          page.closed and r.status_code == 403 and r.json()["error"]["type"] == "api_error"
          and "fake backend challenge" not in r.text and one(new).get("upstream_content_type") == "text/html")

    backend.answer = image_ok
    for route, nominated in ((path, "x-codex-turn-metadata"), (image_path, "x-codex-image-turn-id")):
        headers = list((HDRS | {"authorization": f"Bearer {DESK}"}).items())
        headers += [("connection", "accept"), ("connection", f" {nominated.upper()}")]
        r = await C.post(route, content=body if route == path else PROMPT, headers=headers)
        check(f"{route} filters allowed headers named on a second Connection line",
              r.status_code == 200 and nominated not in backend.calls[-1].headers
              and backend.calls[-1].headers.get("accept") != HDRS["accept"])
    await call("POST", image_path, content=PROMPT)
    image_status = login.last_answer
    na = len(cx_auth.calls)
    for field, route in (("type", path), ("code", image_path)):
        refusal = js({"error": {field: "rejected_by_hardened_oauth_boundary", "message": "fake: refused"}})
        backend.answer = lambda request: httpx.Response(401, content=refusal)
        r, new = await call("POST", route, content=body if route == path else PROMPT)
        check(f"a refused operation in error.{field} is relayed and audited without touching the login",
              r.status_code == 401 and r.content == refusal and len(cx_auth.calls) == na
              and not login.down and not login.lost and not login.unsaved
              and one(new).get("upstream_error") == "rejected_by_hardened_oauth_boundary"
              and one(new).get("refresh_after_401") == "skipped: operation refused"
              and (route != path or login.last_answer == image_status))
    backend.answer = image_ok
    r, _ = await call("POST", image_path, content=PROMPT)
    check("images still work after a search operation refusal", r.status_code == 200 and r.content == IMAGE)

    def expired(request):
        return httpx.Response(401, json={"error": {"type": "invalid_request_error", "code": "token_expired"}})

    access = secret("fake-cx-search-refreshed", True)
    backend.answer = lambda request: (httpx.Response(200, json={"output": result})
                                      if request.headers["authorization"] == f"Bearer {access}" else expired(request))
    cx_auth.answer = lambda request: httpx.Response(200, json={
        "access_token": access, "refresh_token": secret("fake-cx-search-rotation", True)})
    nb = len(backend.calls)
    r, new = await call("POST", path, content=body)
    check("a genuine search 401 refreshes and replays the same request once on success",
          r.status_code == 200 and r.json()["output"] == result and len(cx_auth.calls) == na + 1
          and len(backend.calls) == nb + 2 and all(req.content == body for req in backend.calls[nb:])
          and one(new).get("retries") == 1 and one(new).get("upstream_error") == "invalid_request_error")

    na = len(cx_auth.calls)
    login.refreshed_at = 0
    refusal = js({"error": {"code": "rejected_by_hardened_oauth_boundary"}})
    access = secret("fake-cx-search-replayed", True)
    backend.answer = lambda request: (httpx.Response(401, content=refusal)
                                      if request.headers["authorization"] == f"Bearer {access}" else expired(request))
    cx_auth.answer = lambda request: httpx.Response(200, json={
        "access_token": access, "refresh_token": secret("fake-cx-search-replay-rotation", True)})
    nb = len(backend.calls)
    r, new = await call("POST", path, content=body)
    check("the replay's refusal replaces the initial 401 classification and is relayed without Content-Type",
          r.status_code == 401 and r.content == refusal and len(cx_auth.calls) == na + 1
          and len(backend.calls) == nb + 2 and login.down is None
          and one(new).get("retries") == 1 and one(new).get("refresh_after_401") == "attempted"
          and one(new).get("upstream_error") == "rejected_by_hardened_oauth_boundary")

    partial = b'{"error":'
    stream = Body(partial, asyncio.Event())

    def slow_401(request):
        return httpx.Response(401, stream=stream, headers={
            "content-type": "application/json", "content-length": str(len(partial) + 4)})

    na = len(cx_auth.calls)
    login.refreshed_at = 0
    access = secret("fake-cx-search-slow-401", True)
    backend.answer = lambda request: (slow_401(request)
                                      if request.headers["authorization"] == f"Bearer {access}" else expired(request))
    cx_auth.answer = lambda request: httpx.Response(200, json={
        "access_token": access, "refresh_token": secret("fake-cx-search-slow-rotation", True)})
    with patch.object(P, "PEEK_TIMEOUT_S", 0.02):
        r, new = await asyncio.wait_for(call("POST", path, content=body), 2)
    rec = one(new)
    check("a stalled replay 401 on search closes by the peek deadline and relays the partial body",
          r.status_code == 401 and r.content == partial and stream.closed and idle()
          and r.headers.get("content-length") == str(len(partial))
          and rec.get("retries") == 1 and "upstream_error" not in rec and len(cx_auth.calls) == na + 1)

    stream = Body(partial, asyncio.Event())
    na = len(siwc_auth.calls)
    with patch.object(P, "PEEK_TIMEOUT_S", 0.02), patch.object(PLAIN, "refreshed_at", time.time()), \
         patch.object(siwc["plain"], "answer", slow_401):
        r, new = await asyncio.wait_for(call("POST", "/plain/v1/alpha/search", content=body), 2)
    rec = one(new)
    check("a stalled initial 401 on Sign in with ChatGPT closes by the peek deadline with no extra refresh",
          r.status_code == 401 and r.content == partial and stream.closed and idle()
          and "upstream_error" not in rec and len(siwc_auth.calls) == na
          and rec.get("refresh_after_401", "").startswith("held back"))

    stream = Body(b"x" * (P.PEEK_MAX + 1), asyncio.Event())
    backend.answer = lambda request: httpx.Response(401, stream=stream)
    refreshing = asyncio.Event()

    async def blocked_refresh(*args, **kwargs):
        refreshing.set()
        await asyncio.Event().wait()

    with patch.object(login, "refresh", side_effect=blocked_refresh):
        task = asyncio.create_task(direct("POST", path, body))
        await asyncio.wait_for(refreshing.wait(), 2)
        was_open = not stream.closed
        task.cancel()
        with suppress(asyncio.CancelledError):
            await asyncio.wait_for(task, 2)
    check("cancelling during refresh closes the retained 401 and releases admission",
          was_open and stream.closed and task.cancelled() and idle())

    na = len(cx_auth.calls)
    login.refreshed_at = 0
    backend.answer = expired
    cx_auth.answer = lambda request: httpx.Response(401, json={"error": "invalid_grant"})
    r, new = await call("POST", path, content=body)
    check("a genuine search 401 follows image auth rules and audits why refresh failed",
          r.status_code == 503 and len(cx_auth.calls) == na + 1 and login.down is not None
          and one(new).get("refresh_after_401") == "attempted"
          and one(new).get("upstream_status") == 401 and one(new).get("upstream_error") == "invalid_request_error")
    nb = len(backend.calls)
    r, _ = await call("POST", image_path, content=PROMPT)
    check("a permanent token-endpoint refusal takes the shared login down for images too",
          r.status_code == 503 and len(backend.calls) == nb and idle())
    nc = len(siwc["openai"].calls)
    r, _ = await call("POST", path, content=body)
    check("search with a refused login still returns its 503 reason without switching upstream",
          r.status_code == 503 and "invalid_grant" in r.json()["error"]["message"]
          and len(backend.calls) == nb and len(siwc["openai"].calls) == nc)
    check("no search query, result or forwarded metadata appears in the audit",
          not any(s in R.AUDIT_PATH.read_text() for s in (query, result, "fake-secret-repo")))


async def variant_catalog():
    astra = {"slug": "gpt-6.2-astra", "display_name": "Astra", "context_window": 272000,
             "max_context_window": 872000, "visibility": "list", "input_modalities": ["text", "image"]}
    sol = astra | {"slug": "gpt-6.2-sol", "display_name": "Sol", "context_window": 500000}
    headers = {"etag": '"upstream"', "content-type": "application/json"}
    for entries, sized, variants in (
        ([astra, sol], True, [
            (astra, "600k", 632000), (astra, "828k", 872000),
            (sol, "600k", 632000), (sol, "828k", 872000),
        ]),
        ([astra | {"max_context_window": 580000}], False, [
            (astra | {"max_context_window": 580000}, "600k", 580000),
        ]),
        ([astra | {"max_context_window": 980000}], True, [
            (astra | {"max_context_window": 980000}, "600k", 632000),
            (astra | {"max_context_window": 980000}, "828k", 980000),
        ]),
        ([astra | {"max_context_window": 632001, "effective_context_window_percent": 95}], True, [
            (astra | {"max_context_window": 632001, "effective_context_window_percent": 95}, "600k", 632000),
        ]),
        ([astra | {"max_context_window": 632001}], True, [
            (astra | {"max_context_window": 632001}, "600k", 632000),
        ]),
    ):
        catalog = {"models": entries, "metadata": {"version": 1}}
        serialized = js(catalog)
        answer = (lambda _: httpx.Response(200, headers=headers, content=serialized)) if sized else (
            lambda _: httpx.Response(200, headers=headers, stream=Body(serialized[:10], serialized[10:])))
        with patch.object(siwc["openai"], "answer", answer):
            r, _ = await call("GET", "/openai/v1/models?client_version=0.172.0&extra=a%20b")
        models = r.json()["models"]
        expected = {f"{base['slug']}-{suffix}": base | {"slug": f"{base['slug']}-{suffix}",
                    "display_name": f"{base['display_name']} ({suffix})", "context_window": window}
                    for base, suffix, window in variants}
        check(f"model catalog {'sized' if sized else 'streamed'}: originals, variants, caps and missing base",
              r.status_code == 200 and models[:len(entries)] == entries
              and len(models) == len(entries) + len(expected)
              and {m["slug"]: m for m in models[len(entries):]} == expected
              and r.json()["metadata"] == catalog["metadata"])
        check("catalog rewrite keeps the query and replaces stale representation headers",
              siwc["openai"].calls[-1].url.query == b"client_version=0.172.0&extra=a%20b"
              and r.headers.get("etag") == f'"{hashlib.sha256(r.content).hexdigest()}"'
              and int(r.headers["content-length"]) == len(r.content))

    for raw in (b"not JSON", b'{ "data": [] }', b'{ "models": {} }', b'[ ]', b'{ "models": [] }'):
        with patch.object(siwc["openai"], "answer", lambda _: httpx.Response(200, headers=headers, content=raw)):
            r, _ = await call("GET", "/openai/v1/models")
        check(f"unmodified catalog body {raw!r} keeps its bytes and ETag",
              r.status_code == 200 and r.content == raw and r.headers.get("etag") == headers["etag"])

    for provider, entries in (("plain", [astra]), ("draw", [astra, astra | {
            "slug": "astra-team", "context_window": 700000, "display_name": "Astra (Team)"}])):
        raw = js({"models": [astra]})
        with patch.object(siwc[provider], "answer", lambda _: httpx.Response(200, headers=headers, content=raw)):
            r, _ = await call("GET", f"/{provider}/v1/models")
        check(f"{provider} serves only its configured variants", r.status_code == 200 and r.json()["models"] == entries
              and (provider != "plain" or (r.content == raw and r.headers.get("etag") == headers["etag"])))

    def revalidate(req):
        if "if-none-match" in req.headers or "if-modified-since" in req.headers:
            return httpx.Response(304, headers=headers)
        return httpx.Response(200, headers=headers, json={"models": [astra]})

    with patch.object(siwc["openai"], "answer", revalidate):
        r, _ = await call("GET", "/openai/v1/models", headers={
            "if-none-match": '"upstream"', "if-modified-since": "Sun, 29 Nov 2026 00:00:00 GMT"})
    check("a pre-variant upstream validator cannot hide the new catalog",
          r.status_code == 200 and len(r.json()["models"]) == 3)


async def variant_requests():
    real, slug = "gpt-6.2-astra", "gpt-6.2-astra-600k"
    payload = {"model": slug, "input": {"model": slug}, "prompt": "unescaped é"}
    routes = [("POST", "responses", siwc["openai"]), ("POST", "responses/compact", siwc["openai"]),
              ("PUT", "other", siwc["openai"]), ("POST", "images/generations", backend),
              ("POST", "images/edits", backend), ("POST", "alpha/search", backend)]
    for method, route, upstream in routes:
        data = payload | ({"image": "a" * 70000} if route == "images/edits" else {})
        echoed = js({"model": real})
        with patch.object(upstream, "answer", lambda _: httpx.Response(200, content=echoed)):
            r, new = await call(method, f"/openai/v1/{route}", content=json.dumps(data, ensure_ascii=False).encode(),
                                headers={"content-type": "application/json"})
        sent = upstream.calls[-1]
        check(f"{method} {route}: only the top-level model is mapped upstream",
              r.status_code == 200 and json.loads(sent.content) == data | {"model": real}
              and int(sent.headers["content-length"]) == len(sent.content) and r.content == echoed)
        check(f"{method} {route}: audit includes the real model and requested variant",
              one(new).get("model") == real and one(new).get("model_variant") == slug)

    stats, _ = await call("GET", "/rotate/stats")
    stats = stats.json()
    check("statistics group under the real model and retain the device's last variant",
          all(t[real]["requests"] == len(routes) and slug not in t
              for t in (stats["by_model"], stats["periods"]["all"]["model"]))
          and stats["devices"]["desk"]["last_model"] == real
          and stats["devices"]["desk"]["last_model_variant"] == slug)

    for provider, model, expected in (("draw", "astra-team", real), ("plain", slug, slug), ("openai", real, real)):
        body = js({"model": model})
        r, new = await call("POST", f"/{provider}/v1/responses", content=body)
        sent = siwc[provider].calls[-1]
        check(f"{provider} maps only its own aliases",
              r.status_code == 200 and json.loads(sent.content)["model"] == expected
              and (expected != model or sent.content == body)
              and one(new).get("model") == expected
              and one(new).get("model_variant") == (model if expected != model else None))


async def variant_request_digests():
    digests = dict.fromkeys(("content-digest", "repr-digest", "digest", "content-md5"), "original")
    alias, base = "gpt-6.2-astra-600k", "gpt-6.2-astra"
    for declared in ({}, {"content-encoding": "identity"}):
        for model in (alias, base):
            r, _ = await call("POST", "/openai/v1/responses", content=js({"model": model}),
                              headers=digests | declared)
            sent = siwc["openai"].calls[-1]
            check("digest headers apply only to byte-for-byte forwarded request bodies",
                  r.status_code == 200 and json.loads(sent.content)["model"] == base
                  and all(sent.headers.get(name) == (None if model == alias else "original") for name in digests))


async def variant_collision():
    slug = "astra-team"
    body = js({"model": slug})
    base = {"slug": "gpt-6.2-astra", "display_name": "Astra", "max_context_window": 872000}
    real = base | {"slug": slug, "display_name": "Upstream Team"}
    for models in ([base, real], [base]):
        with patch.object(siwc["draw"], "answer", lambda _: httpx.Response(200, json={"models": models})):
            r, _ = await call("GET", "/draw/v1/models")
        check("a slug seen as a real model is never synthesized again during this process",
              r.json()["models"] == models)
        r, new = await call("POST", "/draw/v1/responses", content=body)
        check("a colliding upstream model reaches upstream and audit as the real model",
              r.status_code == 200 and siwc["draw"].calls[-1].content == body
              and one(new).get("model") == slug and "model_variant" not in one(new))
    restarted = P.OpenAISiwc("draw", R.CFG["providers"]["draw"] | {"prefix": "/draw"}, tmp)
    restarted.client._mounts.clear()
    restarted.client._transport = httpx.MockTransport(siwc["draw"])
    async with restarted.client, restarted.auth:
        with patch.dict(R.PREFIXES, draw=restarted):
            r, new = await call("POST", "/draw/v1/responses", content=body)
        check("restart retains an observed real slug without fetching another catalog",
              r.status_code == 200 and siwc["draw"].calls[-1].content == body
              and "model_variant" not in one(new))
    now, day = int(time.time()), 86400
    for label, reserved, models, released in (
            ("one catalog omitting it 8 days after it was listed", [now - 8 * day, None], [base], False),
            ("catalogs omitting it for 6 days", [now - 8 * day, now - 6 * day], [base], False),
            ("a catalog listing it again", [now - 9 * day, now - 8 * day], [base, real], False),
            ("catalogs omitting it for 8 days", [now - 9 * day, now - 8 * day], [base], True)):
        DRAW.model_collisions[slug] = reserved
        with patch.object(siwc["draw"], "answer", lambda _: httpx.Response(200, json={"models": models})):
            r, _ = await call("GET", "/draw/v1/models")
        r2, new = await call("POST", "/draw/v1/responses", content=body)
        slugs = [entry["slug"] for entry in r.json()["models"]]
        check(f"a reserved slug is {'released' if released else 'still reserved'} after {label}",
              r.status_code == r2.status_code == 200 and (slugs.count(slug) == 1) == (released or real in models)
              and json.loads(siwc["draw"].calls[-1].content)["model"] == ("gpt-6.2-astra" if released else slug)
              and (one(new).get("model_variant") == slug) == released)
        if not released:
            seen, omitted = DRAW.model_collisions[slug]
            check(f"after {label} the slug's omission clock is "
                  + ("reset" if real in models else "started" if reserved[1] is None else "unchanged"),
                  (omitted is None and seen >= now - 3600) if real in models
                  else seen == reserved[0] and (omitted >= now - 3600 if reserved[1] is None else omitted == reserved[1]))
    saved = json.loads(DRAW.catalog_path.read_text())
    check("a released slug leaves the saved catalog state", slug not in saved["real"])
    check("the catalog state keeps no .prev copy, like the other state files",
          not DRAW.catalog_path.with_name(DRAW.catalog_path.name + ".prev").exists())
    legacy = Path(tempfile.mkdtemp(dir=tmp))
    (legacy / DRAW.catalog_path.name).write_text(json.dumps({"real": [slug], "advertised": []}))
    old = P.OpenAISiwc("draw", R.CFG["providers"]["draw"] | {"prefix": "/draw"}, legacy)
    async with old.client, old.auth:
        check("reserved slugs saved as a list before release times still load", slug in old.model_collisions)


async def variant_restart():
    restarted = P.OpenAISiwc("openai", R.CFG["providers"]["openai"] | {"prefix": "/openai"}, tmp)
    restarted.client._mounts.clear()
    restarted.client._transport = httpx.MockTransport(siwc["openai"])
    body = js({"model": "gpt-6.2-astra-600k"})
    async with restarted.client, restarted.auth:
        with patch.dict(R.PREFIXES, openai=restarted):
            for catalog in (None, b'{"data":[]}', b"invalid JSON", b'{"models":[]}'):
                if catalog is not None:
                    with patch.object(siwc["openai"], "answer", lambda _: httpx.Response(200, content=catalog)):
                        await call("GET", "/openai/v1/models?client_version=another")
                r, new = await call("POST", "/openai/v1/responses", content=body)
                check(f"configured variants survive restart and irrelevant catalog answer {catalog!r}",
                      r.status_code == 200 and json.loads(siwc["openai"].calls[-1].content)["model"] == "gpt-6.2-astra"
                      and one(new).get("model_variant") == "gpt-6.2-astra-600k")
    check("restart and irrelevant replies retain the merged advertised catalog state",
          {"gpt-6.2-astra-600k", "gpt-6.2-sol-600k"} <= restarted.advertised_variants)


async def compressed_variants():
    slug, base = "gpt-6.2-astra-600k", "gpt-6.2-astra"
    data = js({"model": slug, "input": "synthetic"})
    for encoding, compress in (("deflate", zlib.compress), ("gzip", gzip.compress)):
        for path, upstream in (("responses", siwc["openai"]), ("images/edits", backend), ("alpha/search", backend)):
            r, new = await call("POST", f"/openai/v1/{path}", content=compress(data),
                                headers={"content-type": "application/json", "content-encoding": encoding})
            sent = upstream.calls[-1]
            check(f"{path}: {encoding} body is decoded, mapped and sent with the decoded length",
                  r.status_code == 200 and "content-encoding" not in sent.headers
                  and int(sent.headers["content-length"]) == len(sent.content)
                  and json.loads(sent.content) == {"model": base, "input": "synthetic"}
                  and one(new).get("model_variant") == slug)
    n = len(siwc["openai"].calls)
    with patch.object(R, "MAX_IMAGE_REQUEST_BYTES", 128):
        for encoding in ("br", "zstd", "gzip, br"):
            for path, upstream in (("responses", siwc["openai"]), ("images/edits", backend)):
                r, new = await call("POST", f"/openai/v1/{path}", content=data, headers={
                    "content-type": "application/json", "content-encoding": encoding})
                sent = upstream.calls[-1]
                check(f"{path}: an undecodable {encoding} body is forwarded as received",
                      r.status_code == 200 and sent.content == data and sent.headers["content-encoding"] == encoding
                      and "model_variant" not in one(new))
        n = len(siwc["openai"].calls)
        for encoding, wire, status in (("gzip", b"broken gzip", 400),
                                       ("gzip", gzip.compress(data + b" " * 128), 413),
                                       ("deflate", zlib.compress(data)[:-1], 400),
                                       ("deflate", zlib.compress(data) + b"trailing", 400),
                                       ("deflate", zlib.compress(data + b" " * 128), 413)):
            r, _ = await call("POST", "/openai/v1/responses", content=wire, headers={"content-encoding": encoding})
            check(f"{encoding}: invalid or over-limit body returns {status} before forwarding",
                  r.status_code == status and len(siwc["openai"].calls) == n)
    with patch.object(R, "MAX_REQUEST_BYTES", 128):
        for encoding, wire in (("zstd", b"opaque"), ("gzip", gzip.compress(data + b" " * 500))):
            r, _ = await call("POST", "/plain/v1/responses", content=wire, headers={"content-encoding": encoding})
            sent = siwc["plain"].calls[-1]
            check("a provider with variants disabled forwards compressed bytes and encoding as received",
                  r.status_code == 200 and sent.content == wire and sent.headers["content-encoding"] == encoding)
    r, _ = await call("POST", "/openai/v1/images/edits", content=b"opaque multipart", headers={
        "content-encoding": "zstd", "content-type": "multipart/form-data; boundary=sample"})
    check("opaque non-JSON requests preserve content encoding through the image proxy",
          r.status_code == 200 and backend.calls[-1].content == b"opaque multipart"
          and backend.calls[-1].headers["content-encoding"] == "zstd")
    wire = gzip.compress(js({"model": base}))
    r, new = await call("POST", "/openai/v1/responses", content=wire, headers={"content-encoding": "gzip"})
    sent = siwc["openai"].calls[-1]
    check("compressed JSON with no alias keeps the original wire representation",
          r.status_code == 200 and sent.content == wire and sent.headers["content-encoding"] == "gzip"
          and one(new).get("model") == base)


async def catalog_size_limit():
    sol = {"slug": "gpt-6.2-sol", "display_name": "Sol", "max_context_window": 872000}
    raw = js({"models": [sol]})
    with patch.object(R, "MAX_RESPONSE_BYTES", len(raw) + 1), patch.object(
            siwc["openai"], "answer", lambda _: httpx.Response(200, content=raw, headers={"etag": '"original"'})):
        r, new = await call("GET", "/openai/v1/models")
    check("catalog that grows past the response limit falls back to the upstream representation",
          r.status_code == 200 and r.content == raw and r.headers["etag"] == '"original"'
          and one(new).get("catalog_variant_error") == "rewritten model catalog is too large")
    with patch.object(R, "MAX_RESPONSE_BYTES", len(raw) - 1), patch.object(
            siwc["openai"], "answer", lambda _: httpx.Response(200, content=raw)):
        r, _ = await call("GET", "/openai/v1/models")
    check("the upstream catalog itself still has to fit the response limit", r.status_code == 502)
    original = js({"model": "gpt-6.2-sol-600k"})
    r, _ = await call("POST", "/openai/v1/responses", content=original)
    check("the configured alias works independently of a catalog rejected for size",
          r.status_code == 200 and json.loads(siwc["openai"].calls[-1].content)["model"] == "gpt-6.2-sol")


async def nested_variants():
    slug, base = "gpt-6.2-astra-600k", "gpt-6.2-astra"
    for route, key in (("realtime/client_secrets", "session"), ("evals/eval_1/runs", "data_source")):
        item = {"model": slug, "type": "responses" if key == "data_source" else "realtime"}
        data = {key: item, "metadata": {"model": slug}, "input": {"model": slug}}
        r, new = await call("POST", f"/openai/v1/{route}", content=js(data))
        check(f"{route}: only documented selectors are rewritten and the primary model is audited",
              r.status_code == 200 and json.loads(siwc["openai"].calls[-1].content) == data | {key: item | {"model": base}}
              and one(new).get("model") == base and one(new).get("model_variant") == slug)
    data = {"model": "gpt-6.2-sol", "tools": [{"type": "image_generation", "model": slug},
                                            {"type": "function", "model": slug}]}
    r, new = await call("POST", "/openai/v1/responses", content=js(data))
    check("responses maps the image tool's model while preserving function fields and the primary audit model",
          r.status_code == 200 and json.loads(siwc["openai"].calls[-1].content)["tools"]
          == [data["tools"][0] | {"model": base}, data["tools"][1]]
          and one(new).get("model") == "gpt-6.2-sol" and "model_variant" not in one(new))


async def variant_numbers():
    numbers = (b"1e400", b"-3.141592653589793238462643383", b"1.2E-00009", b"8" * 4500)
    field = b'"numbers":[' + b",".join(numbers) + b"]"
    model = b'{"slug":"gpt-6.2-astra","display_name":"Astra","max_context_window":872000,' + field + b"}"
    raw = b'{"models":[' + model + b"]}"
    with patch.object(siwc["openai"], "answer", lambda _: httpx.Response(200, content=raw)):
        r, _ = await call("GET", "/openai/v1/models")
    check("rewritten catalog preserves all JSON numbers in the base and its variants",
          r.status_code == 200 and r.content.count(field) == 3 and b"Infinity" not in r.content)
    body = b'{"model":"gpt-6.2-astra-600k",' + field + b"}"
    r, _ = await call("POST", "/openai/v1/responses", content=body)
    check("rewritten requests preserve arbitrary-precision numbers and exponents",
          r.status_code == 200 and siwc["openai"].calls[-1].content
          == b'{"model":"gpt-6.2-astra",' + field + b"}")


async def variant_request_bytes():
    alias, base = b'"gpt-6.2-astra-600k"', b'"gpt-6.2-astra"'
    bodies = (
        ("responses", b'{ "input" : [ {"text": "caf\\u00e9 \xc3\xa9 \\/"}, 1.50, -0E+2 ] ,\n "model" :'
         + alias + b' , "tools":[{"model":' + alias + b',"type":"image_generation"},{"type":"x","model":'
         + alias + b'}],"metadata":{"model":' + alias + b'} }\n'),
        ("responses", b'{"model":' + alias + b',"input":"first","model":' + alias + b'}'),
        ("realtime/client_secrets", b'{"session" :{ "audio":{"input":{"transcription":{"model":' + alias
         + b'}}}, "model":' + alias + b'},"model":null}'),
    )
    for route, body in bodies:
        expected = (body.replace(alias, base, body.count(alias) - 2) if b'"x"' in body
                    else body.replace(alias, base))
        with patch.object(R, "encode_model_json", wraps=R.encode_model_json) as encode:
            r, new = await call("POST", f"/openai/v1/{route}", content=body)
        check(f"{route}: a variant request keeps every byte except the replaced model values",
              r.status_code == 200 and siwc["openai"].calls[-1].content == expected and not encode.called
              and one(new).get("model_variant") == "gpt-6.2-astra-600k")
    deep = b'{"model":' + alias + b',"input":' + b"[" * 100000 + b"]" * 100000 + b"}"
    r, _ = await call("POST", "/openai/v1/responses", content=deep)
    check("a variant request nested too deeply to parse is refused, not sent with the variant slug",
          r.status_code == 413 and siwc["openai"].calls[-1].content != deep)
    deep = b'{"model":' + base + b',"input":' + b"[" * 100000 + b"]" * 100000 + b"}"
    r, _ = await call("POST", "/openai/v1/responses", content=deep)
    check("a deeply nested request without a variant still reaches upstream unchanged",
          r.status_code == 200 and siwc["openai"].calls[-1].content == deep)
    wide = b'{"model":' + alias + b',' + b'"":0,' * 200000 + b'"input":"x"}'
    r, _ = await call("POST", "/openai/v1/responses", content=wide)
    check("a variant request with too many members to map is refused, not sent with the variant slug",
          r.status_code == 413 and "too many members" in r.text and siwc["openai"].calls[-1].content != wide)
    wide = b'{"model":' + base + b',' + b'"":0,' * 200000 + b'"input":"x"}'
    n = len(siwc["openai"].calls)
    r, new = await call("POST", "/openai/v1/responses", content=wide)
    check("a request with too many members and no variant is refused too: its model could not be read",
          r.status_code == 413 and len(siwc["openai"].calls) == n)


async def variant_catalog_head():
    headers = {"etag": '"upstream"', "content-length": "7000", "last-modified": "Sun, 29 Nov 2026 00:00:00 GMT",
               "content-digest": "digest", "content-type": "application/json"}
    for name, mutates in (("openai", True), ("plain", False)):
        with patch.object(siwc[name], "answer", lambda _: httpx.Response(200, headers=headers, content=b"")):
            r, _ = await call("HEAD", f"/{name}/v1/models")
        check(f"{name}: HEAD omits representation metadata only on variant-enabled catalogs",
              r.status_code == 200 and r.content == b"" and r.headers["content-type"] == headers["content-type"]
              and all(r.headers.get(h) == (None if mutates else headers[h]) for h in headers if h != "content-type"))


async def variant_etag():
    base = {"slug": "gpt-6.2-astra", "display_name": "Astra", "max_context_window": 872000}
    tag = '"upstream"'
    def catalog(_):
        return httpx.Response(200, headers={"etag": tag}, json={"models": [base]})
    with patch.object(siwc["openai"], "answer", catalog):
        first, _ = await call("GET", "/openai/v1/models")
        again, _ = await call("GET", "/openai/v1/models")
    check("rewritten catalogs use a stable strong ETag for their actual bytes",
          first.headers.get("etag") == again.headers.get("etag") == f'"{hashlib.sha256(first.content).hexdigest()}"')
    second_tag = '"other-client"'
    with patch.object(siwc["openai"], "answer", lambda _: httpx.Response(
            200, headers={"etag": second_tag}, json={"models": [base | {"display_name": "Second client"}]})):
        second, _ = await call("GET", "/openai/v1/models?client_version=another")
    for header, expected in ((tag, first.headers.get("etag")), (second_tag, second.headers.get("etag")),
                             ('"new-upstream"', '"new-upstream"')):
        def streamed(_):
            return httpx.Response(200, headers={"x-models-etag": header}, stream=Body(b"data: [DONE]\n\n"))
        with patch.object(siwc["openai"], "answer", streamed):
            r, _ = await call("POST", "/openai/v1/responses")
        check(f"responses model catalog validator {header} signals a refresh only for an unknown upstream tag",
              r.status_code == 200 and r.headers.get("x-models-etag") == expected and r.content == b"data: [DONE]\n\n")


async def large_variant_parses():
    alias = js({"model": "gpt-6.2-astra-600k", "input": "A" * 70000})
    with patch.object(R, "MAX_IMAGE_BYTES_IN_FLIGHT", len(alias)):
        held = R.LARGE_BODIES.take(len(alias), scratch=True)
        try:
            r, _ = await call("POST", "/openai/v1/responses", content=alias)
        finally:
            held.release()
    check("a large variant parse does not draw on the image body budget",
          r.status_code == 200 and json.loads(siwc["openai"].calls[-1].content)["model"] == "gpt-6.2-astra"
          and R.LARGE_BODIES.held == 0)
    variants = {"gpt-6.2-astra-600k": {"base": "gpt-6.2-astra"}}
    size = 4 << 20
    for shape, bound, data in (
            ("an image", 2.5, {"input": [{"type": "input_image",
                                     "image_url": "data:image/png;base64," + "QUJD" * (size // 4)}]}),
            ("messages", 2.5, {"input": [{"role": "user", "content": [{"type": "input_text", "text": "word " * 40}]}
                                    for _ in range(size // 280)]}),
            ("non-ASCII text", 3.5, {"input": "é漢字" * (size // 8)})):
        body = json.dumps({"model": "gpt-6.2-astra-600k"} | data, ensure_ascii=False).encode()
        tracemalloc.start()
        payload, _, _ = R.rewrite_variant_models(body, "/v1/responses", variants, set())
        peak = tracemalloc.get_traced_memory()[1]
        tracemalloc.stop()
        check(f"a large variant rewrite of {shape} peaks under {bound} times the body size ({peak / len(body):.2f})",
              peak < bound * len(body) and payload == body.replace(b"gpt-6.2-astra-600k", b"gpt-6.2-astra", 1))
    active, peak = [0], [0]
    lock = threading.Lock()
    original = R.rewrite_variant_models

    def tracked(*args):
        with lock:
            active[0] += 1
            peak[0] = max(peak[0], active[0])
        try:
            time.sleep(0.05)
            return original(*args)
        finally:
            with lock:
                active[0] -= 1

    with patch.object(R, "rewrite_variant_models", tracked):
        results = await asyncio.gather(*(call("POST", f"/openai/v1/{path}", content=alias)
                                         for path in ("responses", "responses", "images/edits")))
    check("large variant parses run one at a time",
          all(r.status_code == 200 for r, _ in results) and peak[0] == 1 and R.LARGE_BODIES.held == 0)


async def large_variant_payloads():
    padding = "A" * 70000
    for path in ("images/edits", "alpha/search"):
        untouched = js({"model": "gpt-image-2", "input": padding})
        with patch.object(R, "rewrite_variant_models", side_effect=AssertionError("unneeded full parse")):
            r, _ = await call("POST", f"/openai/v1/{path}", content=untouched)
        check(f"{path}: a large body without aliases skips the JSON rewrite path",
              r.status_code == 200 and backend.calls[-1].content == untouched)
        alias = js({"model": "gpt-6.2-astra-600k", "input": padding})
        escaped = alias.replace(b"gpt-6.2-", rb"gpt-\u0036.2-")
        r, _ = await call("POST", f"/openai/v1/{path}", content=escaped)
        check(f"{path}: escaped aliases in large requests still map",
              r.status_code == 200 and json.loads(backend.calls[-1].content)["model"] == "gpt-6.2-astra"
              and R.LARGE_BODIES.held == 0)


async def variant_base_metadata():
    base = {"slug": "gpt-6.2-astra"}
    for fields in ({"display_name": "Astra"}, {"max_context_window": 872000},
                   {"max_context_window": 872000, "display_name": " "},
                   {"max_context_window": True, "display_name": "Astra"}):
        raw = js({"models": [base | fields]})
        with patch.object(siwc["openai"], "answer", lambda _: httpx.Response(200, content=raw)):
            r, _ = await call("GET", "/openai/v1/models")
        check(f"base entries with incomplete variant metadata {fields!r} pass through unchanged",
              r.status_code == 200 and r.content == raw)
        payload = js({"model": "gpt-6.2-astra-600k"})
        r, new = await call("POST", "/openai/v1/responses", content=payload)
        check("skipping an entry in the catalog preserves its configured request mapping",
              r.status_code == 200 and json.loads(siwc["openai"].calls[-1].content)["model"] == "gpt-6.2-astra"
              and one(new).get("model_variant") == "gpt-6.2-astra-600k")


async def main():
    global C
    now = time.time()
    R.STATE = {"active_account": "a", "last_switch_ts": now - 60,
               "accounts": {"a": {"util_5h": 0.1, "util_7d": 0.1, "last_seen": now - 5, "pace_until": now - 30}},
               "events": []}
    C = httpx.AsyncClient(transport=httpx.ASGITransport(app=R.app), base_url="http://proxy")
    await variant_catalog()
    await variant_requests()
    await variant_request_digests()
    await variant_restart()
    await variant_collision()
    await compressed_variants()
    await catalog_size_limit()
    await nested_variants()
    await variant_numbers()
    await variant_request_bytes()
    await variant_catalog_head()
    await variant_etag()
    await large_variant_payloads()
    await large_variant_parses()
    await variant_base_metadata()

    check("the images provider holds a Codex login, the other openai-siwc provider none",
          isinstance(OAI.images, P.CodexLogin) and OAI.images.down is None and PLAIN.images is None
          and OAI.images.path == CX_PATH)
    check("default limits: 32 MiB image bodies, 64 MiB in flight, 2 image requests at once, 8 waiting",
          (R.MAX_IMAGE_REQUEST_BYTES, R.MAX_IMAGE_BYTES_IN_FLIGHT, R.MAX_CONCURRENT_IMAGES, R.IMAGE_LINE_MAX)
          == (32 << 20, 64 << 20, 2, 8))

    # 1. Routing
    for endpoint in ("generations", "edits"):
        n = len(backend.calls)
        r, new = await call("POST", f"/openai/v1/images/{endpoint}", content=PROMPT, headers=HDRS)
        sent = backend.calls[-1] if len(backend.calls) == n + 1 else None
        check(f"POST /openai/v1/images/{endpoint} reaches {BACKEND}{endpoint} once, exactly, no query",
              r.status_code == 200 and sent is not None and str(sent.url) == BACKEND + endpoint
              and sent.url.query == b"" and sent.method == "POST")
        check(f"{endpoint}: the Codex login's bearer and account id, not the device key or the client's account id",
              sent.headers["authorization"] == f"Bearer {OAI.images.rec['access_token']}"
              and sent.headers.get_list("chatgpt-account-id") == [CX_ACCOUNT] and not leaks(sent, [DESK]))
        check(f"{endpoint}: the body byte for byte", sent.content == PROMPT)
        check(f"{endpoint}: from the client only content-type, originator, user-agent and x-codex-image-turn-id",
              set(sent.headers.keys()) <= MAY_REACH and all(sent.headers.get(k) == HDRS[k] for k in FROM_CLIENT)
              and sent.headers.get("accept") != HDRS["accept"])
        check(f"{endpoint}: the actor header, turn metadata, cookie and an unlisted header do not reach the backend",
              not set(NEVER) & set(sent.headers.keys())
              and not leaks(sent, ["fake-secret-repo", "fake-cookie", "fake-unlisted", "claude-rotate"]))
        check(f"{endpoint}: the answer reaches the client unchanged, marked with the provider",
              r.content == IMAGE and r.headers.get("x-rotate-provider") == "openai")
        rec = one(new)
        check(f"{endpoint}: audited with route codex-images, provider, status, duration_s and bytes",
              {k: rec.get(k) for k in ("device", "provider", "path", "method", "route", "model", "status", "bytes")}
              == {"device": "desk", "provider": "openai", "path": f"/openai/v1/images/{endpoint}", "method": "POST",
                  "route": "codex-images", "model": "gpt-image-2", "status": 200, "bytes": len(IMAGE)}
              and type(rec.get("duration_s")) in (int, float) and "usage" not in rec)

    n = len(backend.calls)
    r, new = await call("POST", "/openai/v1/images/generations?api-version=fake&x=1", content=PROMPT, headers=HDRS)
    check("a query on an image path never reaches the backend: the URL is the constant one",
          r.status_code == 200 and len(backend.calls) == n + 1 and str(backend.calls[-1].url) == BACKEND + "generations"
          and backend.calls[-1].url.query == b"")

    spellings = [("POST", "/openai/v1/images/generations/", "/v1/images/generations/"),
                 ("POST", "/openai/v1/images//generations", "/v1/images//generations"),
                 ("POST", "/openai/v1/Images/generations", "/v1/Images/generations"),
                 ("POST", "/openai/v1/images/generation%73", "/v1/images/generation%73"),
                 ("POST", "/openai/images/generations", "/images/generations"),
                 ("POST", "/openai/v1/images/variations", "/v1/images/variations"),
                 ("GET", "/openai/v1/images/generations", "/v1/images/generations"),
                 ("PUT", "/openai/v1/images/edits", "/v1/images/edits")]
    for method, path, rest in spellings:
        nb, ns = len(backend.calls), len(siwc["openai"].calls)
        r, new = await call(method, path, content=PROMPT if method != "GET" else None, headers=HDRS)
        sent = siwc["openai"].calls[-1] if len(siwc["openai"].calls) == ns + 1 else None
        check(f"{method} {path} stays on the Sign in with ChatGPT route with that route's token",
              r.status_code == 200 and len(backend.calls) == nb and sent is not None
              and str(sent.url) == "https://api.openai.com" + rest and sent.method == method
              and sent.headers["authorization"] == f"Bearer {SIWC['openai'][0]}"
              and "route" not in one(new) and one(new).get("provider") == "openai")

    for endpoint in ("generations", "edits"):
        nb, ns = len(backend.calls), len(siwc["plain"].calls)
        r, new = await call("POST", f"/plain/v1/images/{endpoint}", content=PROMPT, headers=HDRS)
        sent = siwc["plain"].calls[-1] if len(siwc["plain"].calls) == ns + 1 else None
        check(f"without \"images\": true, POST /plain/v1/images/{endpoint} goes to the SIWC route as before",
              r.status_code == 200 and len(backend.calls) == nb and sent is not None
              and str(sent.url) == f"https://api.openai.com/v1/images/{endpoint}"
              and sent.headers["authorization"] == f"Bearer {SIWC['plain'][0]}" and sent.content == PROMPT
              and "route" not in one(new))

    routes = (("the SIWC route", "/openai/v1/responses", siwc["openai"]),
              ("a static-bearer provider", "/lan/v1/messages", lan),
              ("the Claude passthrough", "/v1/messages", claude),
              ("the /v1/chat/completions endpoint", "/v1/chat/completions", claude))
    body = js({"model": "claude-x", "messages": [{"role": "user", "content": "hi"}]})
    for label, path, upstream in routes:
        n = len(upstream.calls)
        r, _ = await call("POST", path, content=body, headers=HDRS)
        sent = upstream.calls[-1] if len(upstream.calls) == n + 1 else None
        check(f"x-openai-actor-authorization does not reach {label}",
              r.status_code == 200 and sent is not None and "x-openai-actor-authorization" not in sent.headers
              and not leaks(sent, ["claude-rotate", DESK]))
    check("the SIWC route got its own token on the images provider",
          siwc["openai"].calls[-1].headers["authorization"] == f"Bearer {SIWC['openai'][0]}")

    n = len(backend.calls)
    r, _ = await call("POST", "/openai/v1/images/generations", content=PROMPT, headers=HDRS, key=LANONLY)
    r2, _ = await call("POST", "/openai/v1/images/generations", content=PROMPT, headers=HDRS, key="dev-unknown-fake")
    check("a device without the provider's grant gets 403 and an unknown key 401, no backend call",
          r.status_code == 403 and r2.status_code == 401 and len(backend.calls) == n)

    backend.answer = lambda request: httpx.Response(307, headers={"location": "https://elsewhere.test/collect",
                                                                   "set-cookie": "__cf_bm=fake; Path=/"})
    r, new = await call("POST", "/openai/v1/images/generations", content=PROMPT, headers=HDRS)
    check("a redirect from the backend is relayed, not followed, and its cookie is not",
          r.status_code == 307 and r.headers.get("location") == "https://elsewhere.test/collect"
          and len(backend.calls) == n + 1 and "set-cookie" not in r.headers and one(new).get("status") == 307)
    backend.answer = image_ok
    check("image slots, waiters, large bodies and admission are idle after the routing requests", idle())

    # 2. Answers
    held = asyncio.Event()
    stream = Body(IMAGE[:20], held, IMAGE[20:])
    backend.answer = lambda request: httpx.Response(200, headers={"content-type": "application/json"}, stream=stream)
    sent = []
    task = asyncio.create_task(direct("POST", "/openai/v1/images/generations", PROMPT, sent=sent))
    first = await until(lambda: any(m.get("body") for m in sent if m["type"] == "http.response.body"))
    check("an image answer is relayed as it arrives: the first bytes before the upstream ends",
          first and not task.done() and b"".join(m.get("body", b"") for m in sent[1:]) == IMAGE[:20])
    held.set()
    head, got = await task
    check("and then whole, the upstream closed", head.get("status") == 200 and got == IMAGE and stream.closed)

    saved = R.MAX_RESPONSE_BYTES
    try:
        R.MAX_RESPONSE_BYTES = 1024
        large = js({"created": 1, "data": [{"b64_json": "QUJD" * 2000}]})
        answer = lambda request: httpx.Response(  # noqa: E731
            200, headers={"content-type": "application/json", "content-length": str(len(large))},
            stream=Body(*[large[i:i + 1000] for i in range(0, len(large), 1000)]))
        backend.answer = siwc["openai"].answer = answer
        r, new = await call("POST", "/openai/v1/images/generations", content=PROMPT)
        check("a sized JSON answer above max_response_bytes is relayed whole on the image path",
              r.status_code == 200 and r.content == large and one(new).get("bytes") == len(large)
              and one(new).get("status") == 200)
        r, new = await call("POST", "/openai/v1/responses", content=js({"model": "gpt-5.1-codex"}))
        check("the same answer on /v1/responses meets the limit (502), so the limit was in force",
              r.status_code == 502 and "upstream response too large" in r.text)
    finally:
        R.MAX_RESPONSE_BYTES = saved
        siwc["openai"].answer = ok

    limited = {"content-type": "application/json", "retry-after": "60", "x-codex-active-limit": "imagegen_premium",
               "x-codex-primary-used-percent": "100", "x-codex-primary-window-minutes": "10080",
               "x-codex-primary-reset-at": str(NOW + 7200), "x-codex-plan-type": "plus"}
    error = js({"error": {"type": "usage_limit_reached", "message": "fake: image limit reached",
                          "resets_in_seconds": 7200}})
    backend.answer = lambda request: httpx.Response(429, headers=limited, content=error)
    r, new = await call("POST", "/openai/v1/images/generations", content=PROMPT)
    check("a 429 is relayed unchanged with its x-codex-* headers and retry-after",
          r.status_code == 429 and r.content == error
          and all(r.headers.get(k) == v for k, v in limited.items()) and one(new).get("status") == 429)
    error = js({"error": {"type": "server_error", "message": "fake: generation failed"}})
    backend.answer = lambda request: httpx.Response(500, headers={"content-type": "application/json"}, content=error)
    n = len(backend.calls)
    r, new = await call("POST", "/openai/v1/images/edits", content=PROMPT)
    check("a JSON 500 is relayed unchanged, sent once (no retry by the gateway)",
          r.status_code == 500 and r.content == error and len(backend.calls) == n + 1
          and one(new).get("status") == 500 and one(new).get("route") == "codex-images")

    page = b"<!DOCTYPE html><html><head><title>Just a moment...</title></head><body>challenge</body></html>"
    stream = Body(page)
    backend.answer = lambda request: httpx.Response(403, headers={"content-type": "text/html; charset=UTF-8"},
                                                    stream=stream)
    r, new = await call("POST", "/openai/v1/images/generations", content=PROMPT)
    check("an HTML 403 becomes a short JSON error with the same status naming the content type",
          r.status_code == 403 and r.headers.get("content-type") == "application/json"
          and r.json() == {"error": {"message": "claude-rotate: image generation failed: the ChatGPT backend "
                                                "answered 403 with text/html; charset=UTF-8", "type": "api_error"}}
          and b"challenge" not in r.content and stream.closed)
    check("audited with the upstream status and content type",
          one(new).get("status") == 403 and one(new).get("upstream_content_type") == "text/html; charset=UTF-8"
          and one(new).get("route") == "codex-images" and "duration_s" in one(new))

    stream = Body(IMAGE[:25], httpx.ReadError("connection reset"))
    backend.answer = lambda request: httpx.Response(200, headers={"content-type": "application/json"}, stream=stream)
    sent, before = [], len(rows())
    try:
        await direct("POST", "/openai/v1/images/generations", PROMPT, sent=sent)
        raised = None
    except Exception as exc:
        raised = exc
    chunks, rec = [m for m in sent if m["type"] == "http.response.body"], one(rows()[before:])
    check("an image answer that breaks off breaks the client connection: the bytes relayed, then no end",
          raised is None and b"".join(m.get("body", b"") for m in chunks) == IMAGE[:25]
          and all(m.get("more_body") for m in chunks))
    check("and it is audited as interrupted by the upstream, with the bytes relayed, the upstream closed",
          rec.get("interrupted") == "upstream ReadError" and rec.get("status") == 200 and rec.get("bytes") == 25
          and rec.get("route") == "codex-images" and stream.closed)

    stream = Body(IMAGE[:25], asyncio.Event(), IMAGE[25:])
    backend.answer = lambda request: httpx.Response(200, headers={"content-type": "application/json"}, stream=stream)
    before = len(rows())
    head, got = await direct("POST", "/openai/v1/images/generations", PROMPT, cut_after_body=True)
    rec = one(rows()[before:])
    check("a client that leaves mid-answer is audited as interrupted by the client, the upstream closed",
          head.get("status") == 200 and got == IMAGE[:25] and rec.get("interrupted") == "client"
          and rec.get("route") == "codex-images" and stream.closed)
    backend.answer = image_ok
    check("idle again after the answers, broken and cut ones included", idle())

    # 3. The Codex login
    login = OAI.images
    old_access, old_refresh = login.rec["access_token"], login.rec["refresh_token"]
    new_access = secret(jwt(exp=NOW + 5000, sub="fake-user", n=2), True)
    new_id = jwt(sub="fake-user", email="fake@example.com")
    disk_at_replay = []

    def by_token(request):
        if request.headers["authorization"] == f"Bearer {old_access}":
            return httpx.Response(401, json={"error": {"type": "invalid_request_error", "code": "token_expired",
                                                       "message": "fake: token expired"}})
        disk_at_replay.append(json.loads(CX_PATH.read_text()).get("access_token"))
        return image_ok(request)
    backend.answer = by_token
    cx_auth.answer = lambda request: httpx.Response(200, json={
        "access_token": new_access, "refresh_token": secret("fake-cx-refresh-2", True), "id_token": new_id,
        "expires_in": 60})
    nb, na = len(backend.calls), len(cx_auth.calls)
    r, new = await call("POST", "/openai/v1/images/generations", content=PROMPT, headers=HDRS)
    posts = cx_auth.calls[na:]
    check("a 401 from the backend gets one refresh", len(posts) == 1)
    post = posts[0] if posts else None
    check("the refresh is a JSON POST to https://auth.openai.com/oauth/token with the record's client id, "
          "the refresh token and refresh_reason unauthorized_recovery, no resource",
          post is not None and post.method == "POST" and str(post.url) == TOKEN_URL
          and post.headers.get("content-type") == "application/json"
          and json.loads(post.content) == {"grant_type": "refresh_token", "client_id": CX_CLIENT,
                                           "refresh_token": old_refresh, "refresh_reason": "unauthorized_recovery"})
    replay = backend.calls[nb:]
    check("and the request is replayed once with the new token, same URL and body, and its answer relayed",
          r.status_code == 200 and r.content == IMAGE and len(replay) == 2
          and replay[1].headers["authorization"] == f"Bearer {new_access}"
          and str(replay[1].url) == str(replay[0].url) == BACKEND + "generations"
          and replay[1].content == replay[0].content == PROMPT)
    check("the new token was on disk before it was used", disk_at_replay == [new_access])
    check("audited with the retry and the refresh after the 401",
          one(new).get("retries") == 1 and one(new).get("refresh_after_401") == "attempted"
          and one(new).get("upstream_error") == "invalid_request_error" and one(new).get("status") == 200)
    disk = json.loads(CX_PATH.read_text())
    check("the record on disk takes expires_at from the new JWT's exp, not expires_in",
          disk.get("expires_at") == NOW + 5000 and disk.get("access_token") == new_access
          and disk.get("refresh_token") == "fake-cx-refresh-2")
    check("it keeps the client and account ids, stores no id token, mode 600, the old one as .prev",
          disk.get("client_id") == CX_CLIENT and disk.get("account_id") == CX_ACCOUNT and "id_token" not in disk
          and new_id not in CX_PATH.read_text() and stat.S_IMODE(CX_PATH.stat().st_mode) == 0o600
          and json.loads((CREDS / "openai.codex.json.prev").read_text()).get("refresh_token") == old_refresh)
    check("the provider's own credential was not refreshed", siwc_auth.calls == [])

    backend.answer = lambda request: httpx.Response(401, json={"error": {"type": "invalid_request_error"}})
    na = len(cx_auth.calls)
    r, new = await call("POST", "/openai/v1/images/generations", content=PROMPT)
    check("a second 401 within 10 min is relayed with no refresh: the floor on forced refreshes",
          r.status_code == 401 and len(cx_auth.calls) == na and "retries" not in one(new)
          and one(new).get("refresh_after_401", "").startswith("held back"))
    backend.answer = image_ok

    def refresh_answer(body):
        cx_auth.answer = lambda request: httpx.Response(200, json=body)

    login.rec["expires_at"] = time.time() + 1200
    na = len(cx_auth.calls)
    await OAI.maintain()
    check("maintain() leaves a login with 20 min left alone", len(cx_auth.calls) == na)
    routine_access = secret(jwt(exp=NOW + 9000, n=3), True)
    refresh_answer({"access_token": routine_access, "refresh_token": secret("fake-cx-refresh-3", True)})
    login.rec["expires_at"] = time.time() + 300
    await OAI.maintain()
    post = cx_auth.calls[-1] if len(cx_auth.calls) == na + 1 else None
    check("maintain() refreshes a login with under 10 min left, refresh_reason proactive_expiry",
          post is not None and str(post.url) == TOKEN_URL
          and json.loads(post.content) == {"grant_type": "refresh_token", "client_id": CX_CLIENT,
                                           "refresh_token": "fake-cx-refresh-2", "refresh_reason": "proactive_expiry"}
          and json.loads(CX_PATH.read_text()).get("expires_at") == NOW + 9000
          and login.rec["access_token"] == routine_access)

    refresh_answer({"access_token": secret("fake-cx-opaque-4", True),
                    "refresh_token": secret("fake-cx-refresh-4", True), "expires_in": 7200})
    login.rec["expires_at"] = time.time() + 300
    await OAI.maintain()
    disk = json.loads(CX_PATH.read_text())
    check("an access token without exp takes expires_at from expires_in",
          disk.get("access_token") == "fake-cx-opaque-4" and abs(disk.get("expires_at", 0) - (time.time() + 7200)) < 5)
    refresh_answer({"access_token": secret("fake-cx-opaque-5", True)})
    login.rec["expires_at"] = time.time() + 300
    await OAI.maintain()
    disk = json.loads(CX_PATH.read_text())
    check("with neither exp nor expires_in it is about 8 days ahead, and a missing refresh token keeps the stored one",
          disk.get("access_token") == "fake-cx-opaque-5" and disk.get("refresh_token") == "fake-cx-refresh-4"
          and abs(disk.get("expires_at", 0) - (time.time() + 8 * 86400)) < 5 and login.last_error is None)
    refresh_answer({"refresh_token": secret("fake-cx-refresh-6", True)})
    login.rec["expires_at"] = time.time() + 300
    await OAI.maintain()
    disk = json.loads(CX_PATH.read_text())
    check("an answer with only a refresh token keeps the access token, saves the new refresh token, "
          "and counts as a failed refresh",
          disk.get("access_token") == "fake-cx-opaque-5" and disk.get("refresh_token") == "fake-cx-refresh-6"
          and login.last_error == "the refresh answer kept the same access token" and login.retry_at > time.time()
          and login.down is None)

    r = await C.get("/rotate/status", headers={"authorization": f"Bearer {DESK}"})
    status = r.json()["providers"] if r.status_code == 200 else {}
    im = status.get("openai", {}).get("images") or {}
    check("the provider's status carries an images object: state, reason, unsaved, last_error, "
          "access_token_min, refreshes, last_answer (the 401 just relayed), usage_error",
          set(im) == {"state", "reason", "unsaved", "last_error", "access_token_min", "refreshes", "last_answer",
                      "usage_error"}
          and im["state"] == "ok" and im["reason"] is None and im["last_error"] == login.last_error
          and abs(im["access_token_min"] - 8 * 1440) <= 1 and im["refreshes"] == 4
          and im["last_answer"].get("status") == 401 and abs(im["last_answer"].get("at", 0) - time.time()) < 60)
    check("a provider without images has no images object, the images provider's own state is unchanged",
          "images" not in status.get("plain", {}) and status.get("openai", {}).get("state") == "ok"
          and status.get("openai", {}).get("access_token_min", 0) > 40000)

    login = new_login(codex_record(10))
    backend.answer = lambda request: httpx.Response(401, json={"error": {"type": "invalid_request_error"}})
    cx_auth.answer = lambda request: httpx.Response(401, json={"detail": "fake: refresh token revoked"})
    na = len(cx_auth.calls)
    r, new = await call("POST", "/openai/v1/images/generations", content=PROMPT)
    check("a refresh answered 401 takes the images login down; the request gets 503 naming codex login",
          len(cx_auth.calls) == na + 1 and r.status_code == 503 and r.json()["error"]["type"] == "provider_unavailable"
          and r.json()["error"]["message"].startswith(
              "claude-rotate: image generation is unavailable: the refresh was refused (401): "
              "make a new login with `codex login`")
          and "--images" in r.text and login.down is not None and one(new).get("status") == 503
          and one(new).get("route") == "codex-images")
    backend.answer = image_ok
    nb = len(backend.calls)
    r, _ = await call("POST", "/openai/v1/images/edits", content=PROMPT)
    r2, _ = await call("POST", "/openai/v1/responses", content=js({"model": "gpt-5.1-codex"}))
    check("then the image paths answer 503 without a backend call while /v1/responses still works",
          r.status_code == 503 and len(backend.calls) == nb and r2.status_code == 200 and OAI.down is None)
    check("the refusal is in the record on disk, so a restart keeps the images login down",
          P.CodexLogin("openai", tmp).down == login.down)

    login = new_login(codex_record(11, expires_in=300))
    cx_auth.answer = lambda request: httpx.Response(400, json={"error": "invalid_grant"})
    await OAI.maintain()
    r, _ = await call("POST", "/openai/v1/images/generations", content=PROMPT)
    r2, _ = await call("POST", "/openai/v1/responses", content=js({"model": "gpt-5.1-codex"}))
    check("a refresh answered 400 invalid_grant takes the images login down too, and only it",
          login.down is not None and "(invalid_grant)" in login.down and r.status_code == 503
          and "invalid_grant" in r.text and r2.status_code == 200 and OAI.down is None
          and OAI.status()["state"] == "ok")
    login = new_login(codex_record(12, expires_in=300))
    cx_auth.answer = lambda request: httpx.Response(400, json={"error": "invalid_request"})
    await OAI.maintain()
    check("a 400 with another code is a failure with backoff, not a refusal",
          login.down is None and login.last_error == "token endpoint answered 400 (invalid_request)"
          and login.retry_at > time.time())

    nb, nd = len(backend.calls), len(siwc["draw"].calls)
    r, new = await call("POST", "/draw/v1/images/generations", content=PROMPT)
    check("with images on and no login installed, the image paths answer 503 'image generation is unavailable'",
          r.status_code == 503 and r.json()["error"]["message"].startswith(
              "claude-rotate: image generation is unavailable: no credential credentials/draw.codex.json")
          and "install-credential PROVIDER --images" in r.text and len(backend.calls) == nb
          and len(siwc["draw"].calls) == nd and one(new).get("route") == "codex-images")
    r, _ = await call("POST", "/draw/v1/responses", content=js({"model": "gpt-5.1-codex"}))
    check("while /v1/responses on that provider still works",
          r.status_code == 200 and len(siwc["draw"].calls) == nd + 1
          and siwc["draw"].calls[-1].headers["authorization"] == f"Bearer {SIWC['draw'][0]}")
    st = DRAW.status()
    stats = (await C.get("/rotate/stats", headers={"authorization": f"Bearer {DESK}"})).json()
    check("its status says images down with the reason, the provider ok, and /rotate/stats alerts on it",
          st["state"] == "ok" and st["images"]["state"] == "down" and "draw.codex.json" in st["images"]["reason"]
          and st["images"]["access_token_min"] is None
          and any(a["text"].startswith("provider draw: image generation is down: no credential")
                  for a in stats["alerts"]))
    login = new_login(codex_record(13))
    check("idle again after the credential requests", idle())

    # 4. Sizes and admission
    saved = (R.MAX_REQUEST_BYTES, R.MAX_IMAGE_REQUEST_BYTES, R.MAX_IMAGE_BYTES_IN_FLIGHT,
             R.MAX_CONCURRENT_IMAGES, R.IMAGE_LINE_MAX)
    try:
        R.MAX_REQUEST_BYTES, R.MAX_IMAGE_REQUEST_BYTES, R.MAX_IMAGE_BYTES_IN_FLIGHT = 1000, 4000, 5000
        big = js({"model": "gpt-image-2", "prompt": "edit", "images": ["data:image/png;base64," + "A" * 2900]})
        check("the edit body is between max_request_bytes and max_image_request_bytes, two exceed the budget",
              1000 < len(big) <= 4000 and 2 * len(big) > 5000)
        n = len(backend.calls)
        r, _ = await call("POST", "/openai/v1/images/edits", content=big)
        check("under the images provider a large edit body is accepted on the image path",
              r.status_code == 200 and len(backend.calls) == n + 1 and backend.calls[-1].content == big)
        n = len(siwc["openai"].calls)
        r, _ = await call("POST", "/openai/v1/responses", content=big)
        check("and on /v1/responses, which carries generated images back",
              r.status_code == 200 and len(siwc["openai"].calls) == n + 1 and siwc["openai"].calls[-1].content == big)
        for path, upstream in (("/plain/v1/responses", siwc["plain"]), ("/plain/v1/images/edits", siwc["plain"]),
                               ("/lan/v1/messages", lan)):
            n = len(upstream.calls)
            r, _ = await call("POST", path, content=big)
            check(f"the same size gets 413 on {path}, under a provider without images",
                  r.status_code == 413 and len(upstream.calls) == n)
        n = len(backend.calls)
        r, _ = await call("POST", "/openai/v1/images/edits", content=big + b" " * (4001 - len(big)))
        check("a body above max_image_request_bytes gets 413 under the images provider too",
              r.status_code == 413 and len(backend.calls) == n and R.LARGE_BODIES.held == 0)

        release, entered = asyncio.Event(), []

        async def gated(request):
            entered.append(request)
            await release.wait()
            return httpx.Response(200, headers={"content-type": "application/json"}, stream=Body(IMAGE[:9], IMAGE[9:]))
        backend.answer = gated
        first = asyncio.create_task(call("POST", "/openai/v1/images/edits", content=big))
        await until(lambda: len(entered) == 1)
        check("a large body in flight counts against the budget", R.LARGE_BODIES.held == len(big))
        n = len(siwc["openai"].calls)
        r, _ = await call("POST", "/openai/v1/responses", content=big)
        check("a second one beyond max_image_bytes_in_flight gets 503 with Retry-After, no upstream call",
              r.status_code == 503 and r.headers.get("retry-after") == "5" and "too many large requests" in r.text
              and len(siwc["openai"].calls) == n)
        r, _ = await call("POST", "/openai/v1/responses", content=js({"model": "gpt-5.1-codex"}))
        check("a body under max_request_bytes does not count and still goes", r.status_code == 200
              and R.LARGE_BODIES.held == len(big))
        reads, before = [], len(rows())
        start, _ = await direct("POST", "/openai/v1/responses", big, reads=reads)
        check("its Content-Length alone refuses one over the budget: 503 before its body is read, audited "
              "with the reason", start.get("status") == 503 and reads == []
              and one(rows()[before:]) == {"device": "desk", "provider": "openai", "path": "/openai/v1/responses",
                                           "method": "POST", "status": 503, "refused": "large requests in flight",
                                           "request_bytes": len(big), "ts": one(rows()[before:]).get("ts")})
        reads, before = [], len(rows())
        start, _ = await direct("POST", "/openai/v1/responses", big, reads=reads,
                                headers=[(b"content-type", b"application/json"), (b"transfer-encoding", b"chunked")])
        check("one without a Content-Length reserves max_image_request_bytes up front, so it too is refused "
              "before it is read, audited without a size",
              start.get("status") == 503 and reads == []
              and one(rows()[before:]).get("refused") == "large requests in flight"
              and one(rows()[before:]).get("request_bytes") is None)
        check("neither refusal keeps a share of the budget", R.LARGE_BODIES.held == len(big))
        reads = []
        start, _ = await direct("POST", "/openai/v1/responses", b"x" * 4001, reads=reads)
        check("a declared length over max_image_request_bytes gets 413 without its body being read",
              start.get("status") == 413 and reads == [])
        release.set()
        r, _ = await first
        reads = []
        start, _ = await direct("POST", "/openai/v1/responses", big, reads=reads,
                                headers=[(b"content-type", b"application/json"), (b"transfer-encoding", b"chunked")])
        check("with the budget free, one without a Content-Length goes, its reservation cut to its size once read",
              start.get("status") == 200 and reads and R.LARGE_BODIES.held == 0)
        before = len(rows())
        with patch.object(R, "BODY_IDLE_S", 0.2):
            start, _ = await direct("POST", "/openai/v1/responses", big, partial=True)
        check("a large upload that stops sending gets 408 after BODY_IDLE_S, audited, and gives its share back",
              start.get("status") == 408 and R.LARGE_BODIES.held == 0
              and one(rows()[before:]).get("refused") == "request body stalled")
        check("the held request then completes and the budget is back to 0 after its stream",
              r.status_code == 200 and r.content == IMAGE and R.LARGE_BODIES.held == 0)
        sse = b'event: response.completed\ndata: {"type":"response.completed","response":{}}\n\n'
        siwc["openai"].answer = lambda request: httpx.Response(
            200, headers={"content-type": "text/event-stream"}, stream=Body(sse[:10], sse[10:]))
        r, _ = await call("POST", "/openai/v1/responses", content=big)
        siwc["openai"].answer = ok
        check("and back to 0 after a large /v1/responses stream", r.status_code == 200 and r.content == sse
              and R.LARGE_BODIES.held == 0)
        backend.answer = lambda request: httpx.Response(200, headers={"content-type": "application/json"},
                                                        stream=Body(IMAGE[:9], asyncio.Event(), IMAGE[9:]))
        await direct("POST", "/openai/v1/images/edits", big, cut_after_body=True)
        check("and after a large image request whose client left mid-answer", idle())

        R.MAX_CONCURRENT_IMAGES, R.IMAGE_LINE_MAX = 1, 2
        release, entered = asyncio.Event(), []
        backend.answer = gated
        small = PROMPT
        a = asyncio.create_task(call("POST", "/openai/v1/images/generations", content=small))
        await until(lambda: len(entered) == 1)
        b = asyncio.create_task(call("POST", "/openai/v1/images/generations", content=small))
        gone = asyncio.Event()
        c = asyncio.create_task(direct("POST", "/openai/v1/images/edits", small, gone=gone))
        lined = await until(lambda: R.IMAGE_LINE.waiting == 2)
        await asyncio.sleep(0.3)
        check("with max_concurrent_images 1, a second and a third image request wait in line, not at the backend",
              lined and R.IMAGE_LINE.active == 1 and R.IMAGE_LINE.waiting == 2 and len(entered) == 1
              and not b.done() and not c.done())
        r, new = await call("POST", "/openai/v1/images/generations", content=small)
        check("a request beyond IMAGE_LINE_MAX waiting gets 429, audited, no backend call",
              r.status_code == 429 and r.json()["error"]["type"] == "rate_limit_error"
              and "2 image requests are already waiting" in r.text and len(entered) == 1
              and one(new).get("status") == 429 and one(new).get("route") == "codex-images")
        r, _ = await call("POST", "/openai/v1/responses", content=js({"model": "gpt-5.1-codex"}))
        check("the line does not hold back /v1/responses", r.status_code == 200)
        before = len(rows())
        gone.set()
        head, _ = await c
        check("a waiter whose client disconnects leaves the line, audited 499, never sent",
              head.get("status") == 499 and R.IMAGE_LINE.waiting == 1 and len(entered) == 1
              and one(rows()[before:]).get("status") == 499 and one(rows()[before:]).get("route") == "codex-images")
        release.set()
        (ra, _), (rb, _) = await asyncio.gather(a, b)
        check("once the first ends the second goes, and both complete",
              ra.status_code == rb.status_code == 200 and ra.content == rb.content == IMAGE and len(entered) == 2)
        check("IMAGE_LINE.active and waiting, the large-body budget and admission are back to 0", idle())
    finally:
        (R.MAX_REQUEST_BYTES, R.MAX_IMAGE_REQUEST_BYTES, R.MAX_IMAGE_BYTES_IN_FLIGHT,
         R.MAX_CONCURRENT_IMAGES, R.IMAGE_LINE_MAX) = saved
        backend.answer = image_ok

    # 4b. Memory-pressure shedding, against a fake cgroup and a fake malloc_trim
    cgroup = tmp / "cgroup-root"
    (cgroup / "system.slice" / "fake.service").mkdir(parents=True)
    service = cgroup / "system.slice" / "fake.service"
    (tmp / "proc-cgroup").write_text("0::/system.slice/fake.service\n")

    def memory(current, high="1000000", file=0, limit="max"):
        (service / "memory.current").write_text(f"{current}\n")
        (service / "memory.high").write_text(f"{high}\n")
        (service / "memory.max").write_text(f"{limit}\n")
        (service / "memory.stat").write_text(f"anon {current - file}\nfile {file}\nkernel 0\n")

    trims = []

    def fake_trim(pad):  # what glibc would return to the system
        trims.append(pad)
        if trims_free[0]:
            memory(500000)
        return 1
    trims_free = [False]
    memory(500000)
    pressure = R.MemoryPressure(tmp / "proc-cgroup", cgroup, interval=0, percent=90)
    large = js({"model": "gpt-5.1-codex", "input": "x" * R.SHED_BODY_BYTES})
    with patch.object(R, "MEMORY", pressure), patch.object(R.TRIM, "trim", fake_trim), \
            patch.object(R.TRIM, "interval", 0):
        r, new = await call("POST", "/openai/v1/responses", content=large)
        check("below 90% of memory.high a large body goes", r.status_code == 200 and "refused" not in one(new))
        check("and once it ends the heap is trimmed, so the cgroup's count follows live memory",
              await until(lambda: len(trims) == 1) and trims == [0])
        memory(950000)
        r, new = await call("POST", "/openai/v1/responses", content=large)
        check("above 90% with no large body in flight a large body still goes: refusing it would free nothing",
              r.status_code == 200 and "refused" not in one(new))
        release, entered = asyncio.Event(), []

        async def held(request):  # the first request stays in flight; later ones answer at once
            entered.append(request)
            if len(entered) == 1:
                await release.wait()
            return httpx.Response(200, json={"ok": True})
        siwc["openai"].answer = held
        first = asyncio.create_task(call("POST", "/openai/v1/responses", content=large))
        await until(lambda: len(entered) == 1)
        trims.clear()
        for path, provider in (("/openai/v1/responses", {"provider": "openai"}), ("/v1/messages", {})):
            reads, before = [], len(rows())
            start, _ = await direct("POST", path, large, reads=reads)
            check(f"with one in flight, above 90% after a trim, a body over SHED_BODY_BYTES on {path} gets 503 "
                  "with Retry-After before it is read, audited with the reason",
                  start.get("status") == 503 and (b"retry-after", b"5") in start.get("headers", []) and reads == []
                  and trims and one(rows()[before:]) == {
                      "device": "desk", "path": path, "method": "POST", "status": 503, "refused": "memory pressure",
                      "request_bytes": len(large), "ts": one(rows()[before:]).get("ts")} | provider)
        reads = []
        start, _ = await direct("POST", "/openai/v1/responses", b"{}", reads=reads,
                                headers=[(b"content-type", b"application/json"), (b"transfer-encoding", b"chunked")])
        check("and so does a body of undeclared length", start.get("status") == 503 and reads == [])
        r, new = await call("POST", "/openai/v1/responses", content=js({"model": "gpt-5.1-codex"}))
        check("a small request still goes", r.status_code == 200 and "refused" not in one(new))
        r = await C.get("/rotate/status", headers={"authorization": f"Bearer {DESK}"})
        check("and the panel's routes still answer", r.status_code == 200)
        before = len(rows())
        start, _ = await direct("POST", "/openai/v1/responses", large, key="unknown-key")
        check("an unknown device is refused too but not audited", start.get("status") == 503 and rows()[before:] == [])
        memory(950000, file=100000)
        start, _ = await direct("POST", "/openai/v1/responses", large)
        check("page cache does not count: memory.current less memory.stat's file pages is judged",
              start.get("status") == 200)
        memory(950000)
        trims_free[0] = True
        start, _ = await direct("POST", "/openai/v1/responses", large)
        check("when the trim brings the heap back under 90%, the request goes", start.get("status") == 200)
        trims_free[0] = False
        memory(950000, high="max", limit="1000000")
        start, _ = await direct("POST", "/openai/v1/responses", large)
        check("without memory.high, memory.max is the limit", start.get("status") == 503)
        memory(950000, high="max")
        start, _ = await direct("POST", "/openai/v1/responses", large)
        check("with neither, nothing is shed", start.get("status") == 200)
        release.set()
        await first
        siwc["openai"].answer = ok
    check("the shedding counters are back to 0", gate().active == 0 and gate().large == 0)
    (tmp / "proc-cgroup").write_text("0::/system.slice/missing.service\n")
    with patch("sys.stderr", new=io.StringIO()) as err:
        off = R.MemoryPressure(tmp / "proc-cgroup", cgroup, interval=0, percent=90)
        states = [off.near_high() for _ in range(3)]
    check("unreadable cgroup files turn shedding off and say so once",
          states == [False] * 3 and err.getvalue().count("shedding is off") == 1)
    with patch("sys.stderr", new=io.StringIO()) as err:
        off = R.MemoryPressure(tmp / "proc-cgroup", cgroup, interval=0, percent=0)
    check("memory_shed_percent 0 turns it off without a warning", off.near_high() is False and not err.getvalue())
    (tmp / "proc-cgroup").write_text("0::/system.slice/fake.service\n")
    memory(500000)
    pressure = R.MemoryPressure(tmp / "proc-cgroup", cgroup, interval=3600, percent=90)
    memory(999999)
    check("a reading is kept for its interval", pressure.near_high() is False)
    check("the suite runs with shedding off unless a test turns it on", R.MEMORY_SHED_PERCENT == 0)

    # 4c. A large request's body is freed when it ends, not when the cyclic collector next runs
    import gc
    saved_interval, R.TRIM.interval = R.TRIM.interval, 0
    sse = (b'event: response.completed\ndata: {"type":"response.completed","response":{"usage":'
           b'{"input_tokens":1,"output_tokens":1}}}\n\n')
    for label, answer in (
            ("a streamed answer", lambda request: httpx.Response(
                200, headers={"content-type": "text/event-stream"}, stream=Body(sse[:10], sse[10:]))),
            ("a buffered answer", lambda request: httpx.Response(200, json={"ok": True}))):
        siwc["openai"].answer = answer
        body = js({"model": "gpt-5.1-codex", "input": "y" * (4 * 2**20)})
        await call("POST", "/openai/v1/responses", content=body)  # warm up
        gc.collect()
        gc.disable()
        try:
            tracemalloc.start()
            r, _ = await call("POST", "/openai/v1/responses", content=body)
            siwc["openai"].calls.clear()
            left = tracemalloc.get_traced_memory()[0]
            tracemalloc.stop()
        finally:
            gc.enable()
        check(f"with {label}, the 4 MiB body is freed when the request ends, without the cyclic collector "
              f"({left / 2**20:.1f} MiB left)", r.status_code == 200 and left < 2**20)
    siwc["openai"].answer, R.TRIM.interval = ok, saved_interval

    # 5. Quotas
    OAI.quotas.clear()
    resets = int(time.time()) + 7200
    backend.answer = lambda request: httpx.Response(200, headers={
        "content-type": "application/json", "x-codex-active-limit": "imagegen_premium",
        "x-codex-primary-used-percent": "95.0", "x-codex-primary-window-minutes": "10080",
        "x-codex-primary-reset-at": str(resets), "x-codex-plan-type": "plus"}, content=IMAGE)
    siwc["openai"].answer = lambda request: httpx.Response(200, headers={
        "x-codex-primary-used-percent": "40", "x-codex-primary-window-minutes": "300",
        "x-codex-primary-reset-at": str(resets - 3600), "x-codex-secondary-used-percent": "20",
        "x-codex-secondary-window-minutes": "10080", "x-codex-secondary-reset-at": str(resets + 86400)},
        json={"ok": True})
    await call("POST", "/openai/v1/images/generations", content=PROMPT)
    await call("POST", "/openai/v1/responses", content=js({"model": "gpt-5.1-codex"}))
    siwc["openai"].answer, backend.answer = ok, image_ok
    r = await C.get("/rotate/status", headers={"authorization": f"Bearer {DESK}"})
    status_text = r.text
    quotas = r.json()["providers"]["openai"].get("quotas") or {}
    img, cdx = quotas.get("imagegen_premium") or {}, quotas.get("codex") or {}
    check("/rotate/status keeps the provider's quotas keyed imagegen_premium and codex",
          set(quotas) == {"imagegen_premium", "codex"})
    check("imagegen_premium from the image answer: primary window, plan, route images, seen_at",
          img.get("primary") == {"used_percent": 95.0, "window_minutes": 10080, "resets_at": resets,
                                 "seen_at": img["seen_at"]}
          and img.get("secondary") is None and img.get("plan") == "plus" and img.get("route") == "images"
          and abs(img.get("seen_at", 0) - time.time()) < 60)
    check("codex from the /v1/responses answer: primary and secondary windows, route inference",
          cdx.get("primary") == {"used_percent": 40.0, "window_minutes": 300, "resets_at": resets - 3600,
                                 "seen_at": cdx["seen_at"]}
          and cdx.get("secondary") == {"used_percent": 20.0, "window_minutes": 10080, "resets_at": resets + 86400,
                                       "seen_at": cdx["seen_at"]}
          and cdx.get("route") == "inference" and abs(cdx.get("seen_at", 0) - time.time()) < 60)
    r = await C.get("/rotate/stats", headers={"authorization": f"Bearer {DESK}"})
    alerts = [a["text"] for a in r.json()["alerts"] if "quota" in a["text"]]
    check("/rotate/stats alerts on the quota at 90 % or more, and only on it",
          len(alerts) == 1 and alerts[0].startswith("provider openai: quota imagegen_premium at 95%, resets in 2.0 h"))

    # 6. The plan's usage windows, read from /wham/usage with the Codex login.
    now = int(time.time())
    wham = {"plan_type": "prolite", "rate_limit": {
        "allowed": True, "limit_reached": False,
        "primary_window": {"used_percent": 12, "limit_window_seconds": 18000, "reset_after_seconds": 600,
                           "reset_at": now + 600},
        "secondary_window": {"used_percent": 34, "limit_window_seconds": 604800, "reset_after_seconds": 86400,
                             "reset_at": now + 86400}},
        "additional_rate_limits": [{"limit_name": "Images", "metered_feature": "imagegen_premium", "rate_limit": {
            "primary_window": {"used_percent": 3, "limit_window_seconds": 86400, "reset_after_seconds": 99,
                               "reset_at": now + 99}}}]}
    usage_status = [200]

    def usage_answer(request):
        if request.url.path == "/backend-api/wham/usage":
            return httpx.Response(usage_status[0], json=wham if usage_status[0] == 200 else {"error": "x"})
        return image_ok(request)

    login = OAI.images
    backend.answer, login.usage_at, n = usage_answer, 0.0, len(backend.calls)
    await OAI.maintain()
    polls = [req for req in backend.calls[n:] if req.url.path == "/backend-api/wham/usage"]
    check("maintain() reads the plan's usage: one GET https://chatgpt.com/backend-api/wham/usage with the "
          "Codex login's bearer and account id",
          len(polls) == 1 and polls[0].method == "GET" and str(polls[0].url) == P.CODEX_USAGE_URL
          and polls[0].headers.get("authorization") == f"Bearer {login.rec['access_token']}"
          and polls[0].headers.get("chatgpt-account-id") == login.rec["account_id"]
          and not leaks(polls[0], SECRETS - CODEX_SECRETS))
    q = OAI.status()["quotas"]
    check("its 5-hour and weekly windows become quota codex, route usage, with the plan",
          q.get("codex", {}).get("primary") == {"used_percent": 12.0, "window_minutes": 300, "resets_at": now + 600,
                                               "seen_at": q["codex"]["seen_at"]}
          and q["codex"].get("secondary") == {"used_percent": 34.0, "window_minutes": 10080,
                                             "resets_at": now + 86400, "seen_at": q["codex"]["seen_at"]}
          and q["codex"].get("route") == "usage" and q["codex"].get("plan") == "prolite")
    check("an additional limit lands under its metered feature",
          q.get("imagegen_premium", {}).get("primary") == {"used_percent": 3.0, "window_minutes": 1440,
                                                            "resets_at": now + 99,
                                                            "seen_at": q["imagegen_premium"]["seen_at"]}
          and q["imagegen_premium"].get("route") == "usage" and login.usage_error is None)
    await OAI.maintain()
    check("the usage is not read again within 5 minutes",
          len([req for req in backend.calls[n:] if req.url.path == "/backend-api/wham/usage"]) == 1)
    usage_status[0], login.usage_at = 503, 0.0
    await OAI.maintain()
    r = await C.get("/rotate/status", headers={"authorization": f"Bearer {DESK}"})
    status_text = status_text + r.text
    check("a failed usage query keeps the last figures and says why in the images status",
          OAI.status()["quotas"]["codex"]["primary"]["used_percent"] == 12.0
          and r.json()["providers"]["openai"]["images"]["usage_error"] == "usage query answered 503"
          and OAI.images.down is None)
    n = len(backend.calls)
    DRAW.images.usage_at = 0.0
    await DRAW.maintain()
    check("a provider whose images login is missing reads no usage", len(backend.calls) == n)
    backend.answer = image_ok

    # 7. The figures survive a restart.
    R.save_quotas()
    saved = json.loads(R.QUOTAS_PATH.read_text())
    check("save_quotas() writes the providers' figures next to the state file",
          set(saved) == {"openai"} and saved["openai"]["codex"]["primary"]["used_percent"] == 12.0
          and "imagegen_premium" in saved["openai"])
    before, mtime = dict(OAI.quotas), R.QUOTAS_PATH.stat().st_mtime_ns
    R.save_quotas()
    check("and does not write again while nothing changed", R.QUOTAS_PATH.stat().st_mtime_ns == mtime)
    OAI.quotas = {}
    R.load_quotas()
    check("load_quotas() at startup gives a provider its last figures back", OAI.quotas == before)
    R.QUOTAS_PATH.write_text("{not json")
    OAI.quotas = {}
    R.load_quotas()
    check("an unreadable file is ignored", OAI.quotas == {})
    OAI.quotas = before

    audit_text = R.AUDIT_PATH.read_text()
    check("no token or device key appears in /rotate/status, /rotate/stats or the audit log",
          not any(s in status_text or s in r.text or s in audit_text for s in SECRETS))
    others = [req for up in (claude, lan, *siwc.values(), siwc_auth) for req in up.calls]
    check("the Codex login's tokens reached only the backend and its token endpoint",
          not any(leaks(req, CODEX_SECRETS) for req in others))
    check("the backend got no other credential",
          not any(leaks(req, SECRETS - CODEX_SECRETS) for req in backend.calls + cx_auth.calls))
    check("no provider's own credential was refreshed", siwc_auth.calls == [])
    check("all idle at the end", idle())
    await history_checks()
    await search_checks()
    await C.aclose()


asyncio.run(main())
print(f"\nall {PASS} checks passed")
