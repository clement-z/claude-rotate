"""claude-rotate Phase 1: account-rotating auth proxy for Claude Code (Max subscriptions).

Devices point at this proxy and authenticate with an internal device key:

    export ANTHROPIC_BASE_URL=http://my-server:8484   # over tailscale
    export CLAUDE_CODE_OAUTH_TOKEN=<device key from config.json>

Per request, the proxy:
  1. maps the device key -> device name (401 if unknown),
  2. swaps in the active account's real setup-token,
  3. forwards to api.anthropic.com (transparent, incl. SSE streaming),
  4. records usage + account utilization (from anthropic-ratelimit-unified-*
     headers) to logs/audit.jsonl and state.json,
  5. rotates accounts: consume-first by default (burn the account whose weekly
     window resets soonest — use-it-or-lose-it), with cooldown + hysteresis so
     accounts never ping-pong at the threshold,
  6. tells spent quota apart from per-minute burst 429s — a burst paces the
     same account (keeps the warm prompt cache) instead of rotating,
  7. optionally holds a request open until the soonest window reset when every
     account is spent (hold_max_s), so unattended runs finish on their own,
  8. refreshes the usage of idle accounts with a 1-token request every
     refresh_idle_s, so quota spent outside the proxy is seen before a switch,
  9. keeps 31 days of weekly usage for the panel's chart and run-out estimate,
     daily totals per device and model for its 7-day, 30-day and all-time views,
     and per-account daily totals for each subscription's billing periods.

GET /rotate/status (device-key auth) returns live state for the admin page;
POST /rotate/switch lets the panel select or rotate the active account.

Other providers (providers.py) sit under their own path prefix, such as /openai/v1/...
for a Sign in with ChatGPT credential, and are forwarded without rotation or pacing.
A device key given as a string reaches the Claude accounts only; an object
{"key": ..., "providers": [...]} names what the device may reach.
"""

import asyncio
import base64
import binascii
import codecs
import concurrent.futures
import copy
import ctypes
import gc
import gzip
import hashlib
import hmac
import io
import json
import math
import os
import re
import secrets
import shutil
import signal
import stat
import sys
import tempfile
import threading
import time
import weakref
import zlib
from collections import deque
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import quote, unquote, unquote_plus

import httpx
import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from starlette.background import BackgroundTask
from starlette.datastructures import MutableHeaders

import api_key_config
import history_archive
import pricing
import providers
import quota_rate
import statefile
from oai_compat import SseToOai, anthropic_to_oai, claude_usage as summarize_usage, oai_to_anthropic
from pricing import BUILTIN_PRICES, DEFAULT_PRICE
from providers import ANTHROPIC, HISTORY_DAYS

ROOT = Path(__file__).parent
CONFIG_PATH = Path(os.environ.get("CLAUDE_ROTATE_CONFIG", ROOT / "config.json"))
STATE_PATH = Path(os.environ.get("CLAUDE_ROTATE_STATE", ROOT / "state.json"))
AUDIT_PATH = Path(os.environ.get("CLAUDE_ROTATE_AUDIT", ROOT / "logs" / "audit.jsonl"))
ACCESS_PATH = STATE_PATH.with_name(api_key_config.ACCESS_NAME)

UPSTREAM = "https://api.anthropic.com"
HOP = {
    "host", "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailer", "trailers", "transfer-encoding", "upgrade", "content-length", "accept-encoding",
}
REPRESENTATION_DIGESTS = ("content-digest", "repr-digest", "digest", "content-md5")
REPRESENTATION_VALIDATORS = ("etag", "last-modified", *REPRESENTATION_DIGESTS)
# These belong to the local browser or reverse-proxy trust boundary.
# x-openai-actor-authorization is a switch between Codex and this gateway (it turns on
# Codex's image tool for a custom provider); an upstream could read it as a credential.
PRIVATE_HEADERS = {"cookie", "referer", "origin", "forwarded", "x-real-ip", "x-openai-actor-authorization"}

@asynccontextmanager
async def lifespan(app):
    global LAST_LOOP_OK, REFRESH_LOOP_DEAD, REFRESH_LOOP_STARTED_AT
    LAST_LOOP_OK, REFRESH_LOOP_DEAD, REFRESH_LOOP_STARTED_AT = None, False, time.time()
    quota_stop = start_quota_rate_worker()
    start_audit_compression()  # finishes a compression a stop interrupted
    rebuild_stop = start_rollup_rebuild(asyncio.get_running_loop())
    refresh = asyncio.create_task(refresh_loop())
    refresh.add_done_callback(refresh_done)
    tasks = [refresh, asyncio.create_task(providers.maintain_loop(PROVIDERS))]
    if ALERT_CFG.get("webhook"):
        tasks.append(asyncio.create_task(webhook_loop()))
    try:
        yield
    finally:
        quota_stop.set()
        rebuild_stop.set()
        tasks.extend(_CONFIRM_TASKS.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        flush_state()
        save_rollup()
        save_quotas()
        save_quota_history(time.time())
        save_ratelimit_headers()
        if USAGE_RESETS_DIRTY:
            save_usage_resets()
        save_storage_errors()


app = FastAPI(lifespan=lifespan)
# Keep up to 64 idle upstream connections, one per admission slot, so streams that
# start together reuse connections instead of each opening a new TLS session.
client = httpx.AsyncClient(base_url=UPSTREAM, timeout=httpx.Timeout(600.0, connect=15.0),
                           limits=httpx.Limits(max_connections=128, max_keepalive_connections=64),
                           cookies=providers.NO_COOKIES)
state_lock = asyncio.Lock()


class PrivateResponseHeaders:
    """Wrap only send, preserving receive/disconnect signals for held requests."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        async def send_private(message):
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers["Cache-Control"] = "no-store"
                headers["Referrer-Policy"] = "no-referrer"
                headers["X-Content-Type-Options"] = "nosniff"
            await send(message)

        await self.app(scope, receive, send_private if scope["type"] == "http" else send)


# install.sh checks a configuration that still needs setup (no usable account yet) this way.
CHECK_ARGS = sys.argv[1:] if __name__ == "__main__" else []
CHECK_INCOMPLETE = CHECK_ARGS == ["--check-config", "--incomplete"]


def load_config() -> dict:
    try:
        cfg = json.loads(CONFIG_PATH.read_text())
    except (OSError, ValueError, RecursionError):
        raise SystemExit("config.json must be readable and contain valid JSON") from None
    if not isinstance(cfg, dict) or not isinstance(cfg.get("accounts"), list):
        raise SystemExit("config.json must contain an accounts list")
    for index, acct in enumerate(cfg["accounts"]):
        if not isinstance(acct, dict) or not isinstance(acct.get("name"), str):
            raise SystemExit(f"accounts[{index}].name must be a string")
    configured = {acct["name"] for acct in cfg["accounts"]}
    cfg["account_entries"] = list(cfg["accounts"])  # every configured account, for admin changes
    # Once migrated, devices and API key sets live in the state directory and config.json's
    # copies, if any are left, are ignored; before that, config.json holds them.
    try:
        doc = api_key_config.parse_access(ACCESS_PATH.read_text()) if ACCESS_PATH.exists() else None
    except OSError:
        raise SystemExit(f"{ACCESS_PATH} could not be read") from None
    except ValueError as exc:
        raise SystemExit(str(exc)) from None
    if doc is not None:
        if leftovers := [field for field in api_key_config.ACCESS_FIELDS if cfg.get(field)]:
            print(f"warning: config.json {' and '.join(leftovers)} ignored: {ACCESS_PATH} holds them "
                  "(claude-rotate-admin migrate-access removes them)", file=sys.stderr)
        cfg.update({field: doc[field] for field in api_key_config.ACCESS_FIELDS})
    cfg["access_migrated"] = doc is not None
    cfg["api_keys_dir"] = STATE_PATH.parent / api_key_config.KEYS_DIR_NAME if doc else CONFIG_PATH.parent / "tokens"
    # The example config ships a placeholder device key that is PUBLIC (it's in
    # the repo). It must never be accepted as a live credential: refuse to start
    # while one remains, so add-account-without-add-device can't open the proxy
    # to anyone who read the example (GitHub issue #2).
    try:
        check_access(cfg, configured, warn=True)
    except ValueError as exc:
        raise SystemExit(str(exc)) from None
    loaded = []
    for index, acct in enumerate(cfg["accounts"]):
        w = acct.get("weight", 1)
        if type(w) not in (int, float) or not w > 0:
            raise SystemExit(f"accounts[{index}]: weight must be a number > 0")
        field = f"accounts[{index}].token_file"
        if not isinstance(acct.get("token_file"), str) or not acct["token_file"].strip():
            raise SystemExit(f"{field} must be a nonempty path")
        path = CONFIG_PATH.parent / acct["token_file"]
        try:
            token = path.read_text().strip()
        except FileNotFoundError:
            print(f"warning: skipping account with missing {field}", file=sys.stderr)
            continue
        except (OSError, ValueError):
            raise SystemExit(f"{field} could not be read") from None
        if token:
            acct["token"] = token
            loaded.append(acct)
        else:
            print(f"warning: skipping account with empty {field}", file=sys.stderr)
    if not loaded and not CHECK_INCOMPLETE:
        raise SystemExit("no accounts with tokens configured — check accounts[].token_file or run ./setup.sh add-account <name>")
    cfg["accounts"], cfg["configured_accounts"] = loaded, configured
    return cfg


def check_access(cfg: dict, configured, *, warn=False) -> None:
    """Validate cfg's devices and api_key_sets (config form) and add the tables built from
    them; raises ConfigError. A copy of the stored form is kept for the next admin change."""
    if not isinstance(cfg.get("devices"), dict):
        raise api_key_config.ConfigError("devices must map names to nonempty device keys")
    cfg["access_doc"] = api_key_config.access_doc(cfg)
    key_sets = api_key_config.key_sets(cfg)
    shared = api_key_config.shared_key_files(cfg, key_sets, CONFIG_PATH.parent, STATE_PATH.parent,
                                             cfg["api_keys_dir"])
    for key in shared:
        if warn:
            print(f"warning: skipping {api_key_config.shared_key_message(key)}", file=sys.stderr)
    cfg["shared_api_keys"] = set(shared)
    keys, grants, pins, key_pins = api_key_config.check_devices(cfg["devices"], configured, key_sets)
    cfg["devices"], cfg["device_grants"], cfg["account_pins"], cfg["api_key_pins"] = keys, grants, pins, key_pins


valid_account_pin = api_key_config.valid_account_pin


PANEL_PIN_ITERATIONS_MIN = 100_000


def parse_panel_pin_hash(value) -> tuple[int, bytes, bytes]:
    """pbkdf2_sha256$ITERATIONS$SALT$DIGEST (base64), as claude-rotate-admin set-panel-pin writes it."""
    try:
        scheme, iterations, salt, digest = value.split("$")
        salt, digest = base64.b64decode(salt, validate=True), base64.b64decode(digest, validate=True)
    except (AttributeError, ValueError, binascii.Error):
        raise ValueError("malformed panel PIN code hash") from None
    if (scheme != "pbkdf2_sha256" or not iterations.isdigit()
            or not PANEL_PIN_ITERATIONS_MIN <= int(iterations) <= 100_000_000 or len(salt) < 16 or len(digest) != 32):
        raise ValueError("malformed panel PIN code hash")
    return int(iterations), salt, digest


def panel_pin_matches(pin: str, stored: tuple[int, bytes, bytes]) -> bool:
    iterations, salt, digest = stored
    return hmac.compare_digest(hashlib.pbkdf2_hmac("sha256", pin.encode(), salt, iterations), digest)


CFG = load_config()


def resource_limit(name: str, default: int, *, allow_zero=False, minimum=1) -> int:
    """Deployment overrides are non-secret; invalid limits fail at startup."""
    value = CFG.get(name, default)
    override = os.environ.get("CLAUDE_ROTATE_" + name.upper())
    if override is not None:
        try:
            value = int(override)
        except ValueError:
            raise SystemExit(f"{name} must be an integer")
    lower = 0 if allow_zero else minimum
    if type(value) is not int or value < lower:
        raise SystemExit(f"{name} must be an integer >= {lower}")
    return value


MAX_REQUEST_BYTES = resource_limit("max_request_bytes", 32 * 1024 * 1024)
MAX_RESPONSE_BYTES = resource_limit("max_response_bytes", 32 * 1024 * 1024)
MAX_SEARCH_RESPONSE_BYTES = 4 * 1024 * 1024
MAX_CONCURRENT_REQUESTS = resource_limit("max_concurrent_requests", 0, allow_zero=True)
# Under a provider with "images": true, request bodies may reach max_image_request_bytes:
# an edit carries reference images, and every request after a generation carries the
# image back to the model. Bodies above max_request_bytes share max_image_bytes_in_flight,
# since each stays in memory until its answer ends. A large body costs 3-4 times its size
# while it is read, parsed and sent, so the default admits two of the largest at once:
# with MemoryHigh=512M, 256 MiB let four to six image agents stall the event loop
# (tests/load_images.py).
MAX_IMAGE_REQUEST_BYTES = resource_limit("max_image_request_bytes", 32 * 1024 * 1024)
MAX_IMAGE_BYTES_IN_FLIGHT = resource_limit("max_image_bytes_in_flight", 64 * 1024 * 1024)
MAX_CONCURRENT_IMAGES = resource_limit("max_concurrent_images", 2)
IMAGE_LINE_MAX = 8  # image requests that may wait for one of those slots
AUDIT_CACHE_RECORDS = resource_limit("audit_cache_records", 100_000)
AUDIT_CACHE_BYTES = resource_limit("audit_cache_bytes", 32 * 1024 * 1024)
AUDIT_MAX_BYTES = resource_limit("audit_max_bytes", 16 * 1024 * 1024, minimum=4096)
AUDIT_BACKUPS = resource_limit("audit_backups", 4)  # accepted from older configs: rotated files are now kept
AUDIT_KEEP_DAYS = resource_limit("audit_keep_days", 0, allow_zero=True)  # 0 keeps every compressed audit file


# Above this percent of the service's memory.high (memory.max without one), request bodies
# over SHED_BODY_BYTES, or of undeclared length, are refused before they are read while
# another large one is in flight. 0 turns it off.
MEMORY_SHED_PERCENT = resource_limit("memory_shed_percent", 90, allow_zero=True)
if MEMORY_SHED_PERCENT > 99:
    raise SystemExit("memory_shed_percent must be an integer from 0 (off) to 99")
SHED_BODY_BYTES = 1 << 20


class HeapTrim:
    """Gives the memory of ended large requests back, at most once an interval: a full
    cyclic collection (a streamed answer leaves its request body in reference cycles,
    which a young collection does not reach), then glibc's malloc_trim(0) in a thread
    (freed blocks otherwise stay in the heap, and in the cgroup's count). A collection
    of the gateway's ~80,000 objects took 14-16 ms. malloc_trim is absent outside glibc."""

    def __init__(self, interval=1.0):
        self.interval, self.last, self.task = interval, -math.inf, None
        try:
            self.trim = ctypes.CDLL(None).malloc_trim
        except (OSError, AttributeError):
            self.trim = None

    def soon(self):
        """Collect and start a trim unless that ran within the interval (a trim still
        running is not started again); the trim task in progress, or None."""
        if time.monotonic() - self.last >= self.interval:
            self.last = time.monotonic()
            gc.collect()
            if self.trim is not None and (self.task is None or self.task.done()):
                self.task = asyncio.ensure_future(asyncio.to_thread(self.trim, 0))
        return self.task if self.task is not None and not self.task.done() else None

    async def now(self) -> None:
        if (task := self.soon()) is not None:
            await asyncio.shield(task)


TRIM = HeapTrim()


class MemoryPressure:
    """Whether the service's own cgroup (v2) is near its memory.high (memory.max without
    one), from /proc/self/cgroup and /sys/fs/cgroup, read-only and at most once an
    interval. memory.current counts page cache too, which the kernel reclaims first:
    memory.stat's file pages are left out. Above MemoryHigh the kernel throttles every
    allocation of the process and the event loop can stall until systemd's watchdog
    kills it. Unreadable files turn this off, said once."""

    def __init__(self, proc=Path("/proc/self/cgroup"), root=Path("/sys/fs/cgroup"), interval=1.0,
                 percent=MEMORY_SHED_PERCENT):
        self.interval, self.percent, self.path, self.near = interval, percent, None, False
        self.checked = time.monotonic()
        if not percent:
            return
        try:
            line = next(line for line in proc.read_text().splitlines() if line.startswith("0::"))
            self.path = root / line[3:].strip().lstrip("/")
            self.near = self.read()
        except (OSError, StopIteration, ValueError) as error:
            self.off(error)

    def off(self, error) -> None:
        self.path, self.near = None, False
        print(f"warning: memory-pressure shedding is off: the service's cgroup memory files are unreadable "
              f"({type(error).__name__})", file=sys.stderr)

    def read(self) -> bool:
        limit = (self.path / "memory.high").read_text().strip()
        if limit == "max":
            limit = (self.path / "memory.max").read_text().strip()
            if limit == "max":
                return False
        stat = dict(line.split() for line in (self.path / "memory.stat").read_text().splitlines() if line.strip())
        used = int((self.path / "memory.current").read_text()) - int(stat.get("file", 0))
        return used * 100 > self.percent * int(limit)

    def near_high(self, fresh=False) -> bool:
        if self.path is not None and (fresh or time.monotonic() - self.checked >= self.interval):
            self.checked = time.monotonic()
            try:
                self.near = self.read()
            except (OSError, ValueError) as error:
                self.off(error)
        return self.near

    async def confirmed(self) -> bool:
        """Still near the limit once glibc's free heap is returned."""
        await TRIM.now()
        return self.near_high(fresh=True)


MEMORY = MemoryPressure()


def declared_body(scope) -> int | None:
    """A request's Content-Length, 0 without a body, None when its length is undeclared
    (chunked) or unreadable."""
    length, chunked = 0, False
    for name, value in scope.get("headers", ()):
        if name == b"content-length":
            try:
                length = int(value)
            except ValueError:
                return None
        elif name == b"transfer-encoding":
            chunked = True
    return None if chunked else length


class RequestAdmission:
    """Reject overload before body buffering; retain slots through SSE/holds."""

    def __init__(self, app, limit: int):
        self.app, self.limit, self.active, self.large = app, limit, 0, 0

    async def __call__(self, scope, receive, send):
        admin = (scope.get("method"), scope.get("path")) in {
            ("GET", "/rotate/status"), ("GET", "/rotate/stats"), ("GET", "/rotate/panel"),
            ("GET", "/rotate/quota-history"), ("GET", "/rotate/quota-rate"), ("GET", "/rotate/ratelimits"),
            ("POST", "/rotate/switch"), ("POST", "/rotate/device-pin"), ("POST", "/rotate/unlock"),
            ("POST", "/rotate/resets"), ("POST", "/rotate/resets/applied"), ("POST", "/rotate/resets/delete")}
        if scope["type"] != "http" or admin:
            return await self.app(scope, receive, send)
        size = declared_body(scope)
        large = size is None or size > SHED_BODY_BYTES
        # With no large body in flight, refusing frees nothing: what is held is not theirs.
        if large and self.large and MEMORY.near_high() and await MEMORY.confirmed():
            # Reading the body would add to what the kernel is already holding back.
            shed_audit(scope, size)
            response = JSONResponse({"error": "gateway memory nearly full; retry later"},
                                    status_code=503, headers={"Retry-After": "5"})
            return await response(scope, receive, send)
        # One event loop, with no await between the check and increment.
        if self.limit and self.active >= self.limit:
            response = JSONResponse({"error": "proxy at capacity; retry later"},
                                    status_code=503, headers={"Retry-After": "5"})
            return await response(scope, receive, send)
        self.active += 1
        self.large += large
        try:
            await self.app(scope, receive, send)
        finally:
            self.active -= 1
            if large:
                self.large -= 1
                TRIM.soon()  # its body's blocks back to the system


app.add_middleware(RequestAdmission, limit=MAX_CONCURRENT_REQUESTS)
app.add_middleware(PrivateResponseHeaders)
DEVICE_BY_KEY = {v: k for k, v in CFG["devices"].items()}


def check_device_grants(provider_names, cfg=None) -> None:
    cfg = cfg or CFG
    known = {ANTHROPIC, *provider_names}
    for index, device in enumerate(cfg["devices"], 1):
        if set(cfg["device_grants"].get(device, ())) - known:
            raise api_key_config.ConfigError(f"devices entry {index}: providers contains an unknown provider")


WEBHOOK_EVENTS = frozenset({"family_spent", "auth_failed", "provider_down", "api_key_set_failing", "refresh_loop",
                           "storage_error", "quota_headers_missing", "runway_low", "reset_expiring"})
DEFAULT_RESET_REMINDERS = [1440, 120, 30, 10]  # minutes before a usage reset expires


def load_alert_config(configured: dict) -> dict:
    if not isinstance(configured, dict):
        raise SystemExit("alerts must be an object")
    alerts = {"device_tokens_per_hour": 5_000_000, "util_warn": 0.8, "missing_quota_headers_after": 5,
              "runway_low_minutes": 60, "reset_reminders": DEFAULT_RESET_REMINDERS} | configured
    for field in ("missing_quota_headers_after", "runway_low_minutes"):
        if type(alerts[field]) is not int or alerts[field] < 1:
            raise SystemExit(f"alerts.{field} must be a positive integer")
    reminders = alerts["reset_reminders"]
    if (not isinstance(reminders, list) or not 1 <= len(reminders) <= 16 or len(set(reminders)) != len(reminders)
            or any(type(m) is not int or not 1 <= m <= 30 * 1440 for m in reminders)):
        raise SystemExit("alerts.reset_reminders must be a list of distinct minutes before expiry, 1 to 43200")
    alerts["reset_reminders"] = sorted(reminders, reverse=True)
    if "webhook" not in alerts:
        return alerts
    webhook = alerts["webhook"]
    if (not isinstance(webhook, dict) or set(webhook) - {"url", "format", "events"}
            or webhook.get("format") not in ("json", "ntfy")):
        raise SystemExit("alerts.webhook needs a url, format json or ntfy, and optional events")
    url = webhook.get("url")
    try:
        parsed = httpx.URL(url) if isinstance(url, str) and not any(ch.isspace() for ch in url) else httpx.URL()
    except (httpx.InvalidURL, ValueError):
        raise SystemExit("alerts.webhook.url must be a valid HTTP or HTTPS URL") from None
    if parsed.scheme not in ("http", "https") or not parsed.host or parsed.userinfo or parsed.fragment:
        raise SystemExit("alerts.webhook.url must be an HTTP or HTTPS URL without user info or a fragment")
    if "events" in webhook and (not isinstance(webhook["events"], list)
            or any(not isinstance(event, str) or event not in WEBHOOK_EVENTS for event in webhook["events"])):
        raise SystemExit("alerts.webhook.events must be a list of known event names")
    return alerts


DEVICE_GRANTS = {d: frozenset(n) for d, n in CFG.get("device_grants", {}).items()}
DEVICE_PIN_OVERRIDES: dict = {}


def granted(device: str, provider: str) -> bool:
    return provider in DEVICE_GRANTS.get(device, (ANTHROPIC,))


def api_key_pin(device: str | None, provider: str):
    return API_KEY_SETS.get(CFG["api_key_pins"].get(device, {}).get(provider))


def device_pin(device: str) -> tuple[dict | None, str]:
    if device in DEVICE_PIN_OVERRIDES:
        return DEVICE_PIN_OVERRIDES[device], "runtime"
    pin = CFG["account_pins"].get(device)
    return pin, "config" if pin else "automatic"


ACCOUNTS = {a["name"]: a for a in CFG["accounts"]}
THRESHOLD = CFG.get("switch_threshold", 0.8)
THRESHOLD_7D = CFG.get("switch_threshold_7d", 0.98)
STRATEGY = CFG.get("strategy", "consume-first")  # or "least-used"
COOLDOWN_S = CFG.get("switch_cooldown_s", 300)
SWITCH_MARGIN = CFG.get("switch_margin", 0.05)
CF_MARGIN_S = CFG.get("consume_first_margin_s", 3600)
HOLD_MAX_S = CFG.get("hold_max_s", 0)  # 0 = return 429 when every account is spent
REFRESH_IDLE_S = resource_limit("refresh_idle_s", 1800, allow_zero=True)
PANEL_TAILNET = CFG.get("panel_tailnet", False)
if not isinstance(CFG.get("bind", "127.0.0.1"), str):
    raise SystemExit("bind must be a string")
if type(CFG.get("port", 8484)) is not int or not 0 <= CFG.get("port", 8484) <= 65535:
    raise SystemExit("port must be an integer between 0 and 65535")
if type(PANEL_TAILNET) is not bool:
    raise SystemExit("panel_tailnet must be true or false")
if PANEL_TAILNET and CFG.get("bind", "127.0.0.1") not in ("127.0.0.1", "::1", "localhost"):
    raise SystemExit("panel_tailnet needs bind 127.0.0.1 behind Tailscale Serve: on any other "
                     "address a client could send Tailscale-User-Login itself and skip the key")

ALERT_CFG = load_alert_config(CFG.get("alerts", {}))
try:
    PANEL_PIN = parse_panel_pin_hash(CFG["panel_pin_hash"]) if "panel_pin_hash" in CFG else None
except ValueError:
    raise SystemExit("panel_pin_hash must be a hash from claude-rotate-admin set-panel-pin") from None


def load_api_key_sets(cfg=None) -> dict:
    cfg = cfg or CFG
    return {name: providers.APIKeySet(name, spec, cfg["api_keys_dir"], cfg["shared_api_keys"],
                                      f"api_key_sets entry {index}")
            for index, (name, spec) in enumerate(cfg.get("api_key_sets", {}).items(), 1)}


if CHECK_ARGS in (["--check-config"], ["--check-config", "--incomplete"]):
    # Build the provider objects too, so checks in their constructors run. Construction
    # only reads token and credential files; it opens no connection and writes nothing.
    try:
        check_device_grants([*providers.load_providers(CFG, CONFIG_PATH.parent, STATE_PATH.parent),
                             *(route.name for route in load_api_key_sets().values())])
    except ValueError as exc:
        raise SystemExit(str(exc)) from None
    sys.exit(0)

PROVIDERS = providers.load_providers(CFG, CONFIG_PATH.parent, STATE_PATH.parent)
PREFIXES = {p.prefix[1:]: p for p in PROVIDERS.values()}
API_KEY_SETS = load_api_key_sets()
API_KEY_PREFIXES = {p.name for p in API_KEY_SETS.values()} - {ANTHROPIC}
try:
    check_device_grants([*PROVIDERS, *API_KEY_PREFIXES])
except ValueError as exc:
    raise SystemExit(str(exc)) from None
STORAGE_ERRORS: dict = {}
STORAGE_ERRORS_PATH = STATE_PATH.with_name("storage_errors.json")
STORAGE_ERRORS_DIRTY = False
MAX_STORAGE_ERRORS = 32
STORAGE_ERROR_MAX_AGE_S = 7 * 86400  # history older than this is dropped


def storage_error(operation: str, error: Exception) -> None:
    """Keep serving after a full/unavailable data disk, without silent loss."""
    global STORAGE_ERRORS_DIRTY
    now = time.time()
    prior = STORAGE_ERRORS.get(operation, {})
    if now - prior.get("last_warning", 0) >= 60:
        print(f"warning: {operation} failed ({type(error).__name__}, errno {getattr(error, 'errno', None)}); "
              "continuing with in-memory state; check data storage", file=sys.stderr)
        prior["last_warning"] = now
    prior.update(count=prior.get("count", 0) + 1, last_failure=now)
    STORAGE_ERRORS[operation] = prior
    if len(STORAGE_ERRORS) > MAX_STORAGE_ERRORS:
        oldest = min(STORAGE_ERRORS, key=lambda key: STORAGE_ERRORS[key]["last_failure"])
        del STORAGE_ERRORS[oldest]
    STORAGE_ERRORS_DIRTY = True


def load_storage_errors() -> None:
    try:
        with os.fdopen(os.open(STORAGE_ERRORS_PATH, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as f:
            if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
                raise ValueError("expected a regular file")
            data = f.read(65537)
        table = json.loads(data) if len(data) <= 65536 else None
        if not isinstance(table, dict):
            raise ValueError("invalid storage error history")
    except FileNotFoundError:
        return
    except (OSError, ValueError, RecursionError) as exc:
        storage_error("storage_errors_load", exc)
        return
    valid = {key: {field: value[field] for field in ("count", "last_failure", "last_warning")}
             for key, value in table.items() if re.fullmatch(r"[a-z_][a-z0-9_]{0,63}", key)
             and isinstance(value, dict) and type(value.get("count")) is int and value["count"] > 0
             and all(providers.number(value.get(field)) for field in ("last_failure", "last_warning"))
             and time.time() - value["last_failure"] < STORAGE_ERROR_MAX_AGE_S}
    STORAGE_ERRORS.update(sorted(valid.items(), key=lambda item: item[1]["last_failure"])[-MAX_STORAGE_ERRORS:])


def save_storage_errors() -> None:
    global STORAGE_ERRORS_DIRTY
    now = time.time()
    for operation in [op for op, entry in STORAGE_ERRORS.items()
                      if now - entry["last_failure"] >= STORAGE_ERROR_MAX_AGE_S]:
        del STORAGE_ERRORS[operation]
        STORAGE_ERRORS_DIRTY = True
    if not STORAGE_ERRORS_DIRTY:
        return
    try:
        providers.write_private(STORAGE_ERRORS_PATH, json.dumps(STORAGE_ERRORS), backup=False)
    except OSError as exc:
        storage_error("storage_errors_write", exc)
    else:
        STORAGE_ERRORS_DIRTY = False


load_storage_errors()


STATE_VERSION = statefile.STATE_VERSION
MODEL_FAMILIES = statefile.MODEL_FAMILIES
GENERAL_CLAIMS = ("5h", "7d")
KNOWN_CLAIMS = {"5h": MODEL_FAMILIES, "7d": MODEL_FAMILIES, "7d_oi": ("fable",)}
CLAIM_LABELS = {"5h": "5h", "7d": "7d", "7d_oi": "Fable 7d"}
CLAIM_HEADER = re.compile(r"anthropic-ratelimit-unified-([a-z0-9][a-z0-9_-]{0,31})-(utilization|status|reset)")
CLAIM_STATUS = re.compile(r"[a-z][a-z0-9_-]{0,31}")
MAX_LEARNED_CLAIMS = 29


def model_family(model) -> str:
    return "fable" if isinstance(model, str) and "fable" in model.lower() else "default"


def legacy_claims(info: dict) -> dict:
    claims = {}
    for claim in GENERAL_CLAIMS:
        reading = {}
        for field, prefix in (("utilization", "util"), ("reset", "reset")):
            value = info.get(f"{prefix}_{claim}")
            if providers.number(value) and (value > 0 if field == "reset" else value >= 0):
                reading[field] = value
        if reading:
            if providers.number(info.get("last_seen")):
                reading["seen_at"] = info["last_seen"]
            claims[claim] = reading
    return claims


def sync_legacy_claims(info: dict) -> None:
    # The old routing and offline admin still read these fields.
    for claim in GENERAL_CLAIMS:
        reading = info["claims"].get(claim, {})
        for field, prefix in (("utilization", "util"), ("reset", "reset")):
            key = f"{prefix}_{claim}"
            if field in reading:
                info[key] = reading[field]
            else:
                info.pop(key, None)


def seed_routes(state: dict) -> None:
    active = state.get("active_account")
    if active not in ACCOUNTS:
        active = next(iter(ACCOUNTS))
    manual = state.get("pinned")
    if manual != active or ACCOUNTS[active].get("disabled"):
        manual = None
    switched_at = state.get("last_switch_ts")
    if not providers.number(switched_at) or switched_at < 0:
        switched_at = 0
    state["last_switch_ts"] = switched_at
    state["routes"] = {family: {"active_account": active, "last_switch_ts": switched_at,
                                "manual_account": manual} for family in MODEL_FAMILIES}


STATE_WRITES_BLOCKED = False


def write_state(state: dict) -> bool:
    if STATE_WRITES_BLOCKED:
        return False
    try:
        providers.write_private(STATE_PATH, json.dumps(state, indent=2), backup=False)
    except OSError as exc:
        storage_error("state_write", exc)
        return False
    return True


def read_saved_state() -> dict | None:
    global STATE_WRITES_BLOCKED
    try:
        state = json.loads(STATE_PATH.read_text())
        statefile.check_state(state)
        return state
    except FileNotFoundError:
        return None
    except statefile.NewerStateVersion as exc:
        # Left by a newer release after a rollback. Refusing to start would only loop under
        # Restart=always; keep the file for that release and start from defaults.
        storage_error("state_newer_version", exc)
        kept = STATE_PATH.with_name(f"{STATE_PATH.name}.newer-{time.time_ns()}")
        try:
            STATE_PATH.rename(kept)
        except OSError as error:
            STATE_WRITES_BLOCKED = True
            storage_error("state_quarantine", error)
            print(f"error: {STATE_PATH} has newer state version {exc.version} than this release supports "
                  f"({STATE_VERSION}) and could not be moved aside; using defaults without saving", file=sys.stderr)
        else:
            print(f"error: {STATE_PATH} has newer state version {exc.version} than this release supports "
                  f"({STATE_VERSION}); moved to {kept} and kept for that release; using defaults. "
                  f"Move it back to {STATE_PATH.name} before starting the newer release again", file=sys.stderr)
        return None
    except (ValueError, RecursionError) as exc:
        storage_error("state_load", exc)
        backup = STATE_PATH.with_name(f"{STATE_PATH.name}.corrupt-{time.time_ns()}")
        try:
            STATE_PATH.rename(backup)
        except OSError as error:
            # Never let a later save replace the only copy of the damaged file.
            STATE_WRITES_BLOCKED = True
            storage_error("state_quarantine", error)
            print(f"error: corrupt {STATE_PATH} could not be quarantined; using defaults without saving",
                  file=sys.stderr)
        else:
            print(f"error: corrupt {STATE_PATH} moved to {backup}; using defaults", file=sys.stderr)
        return None


def load_state() -> dict:
    state = read_saved_state()
    exists = state is not None
    if not exists:
        state = {"active_account": next(iter(ACCOUNTS)), "accounts": {name: {} for name in ACCOUNTS}, "events": []}
    state.pop("latest_ratelimits", None)
    if "version" not in state:
        now = time.time()
        for info in state["accounts"].values():
            info["claims"] = legacy_claims(info)
            sync_legacy_claims(info)
            pace = info.get("pace_until")
            if providers.number(pace) and pace > now:
                info["pace_by_family"] = dict.fromkeys(MODEL_FAMILIES, pace)
            else:
                info.pop("pace_until", None)
            if info.get("status") == "rejected":
                info.pop("status")
        state["version"] = STATE_VERSION
        if "routes" not in state:
            seed_routes(state)
        if exists:
            write_state(state)
    elif state.get("version") == STATE_VERSION:
        repaired = False
        now = time.time()
        for info in state["accounts"].values():
            pace = info.get("pace_until")
            if "pace_until" in info and (not providers.number(pace) or pace <= now):
                del info["pace_until"]
                repaired = True
            if "pace_by_family" in info:
                stored = info["pace_by_family"]
                items = stored.items() if isinstance(stored, dict) else ()
                deadlines = {family: deadline for family, deadline in items
                             if family in MODEL_FAMILIES and providers.number(deadline) and deadline > now}
                if deadlines != stored:
                    info["pace_by_family"] = deadlines
                    repaired = True
        # The offline rotate command still writes the legacy default route.
        route = state["routes"]["default"]
        switched_at = state.get("last_switch_ts", 0)
        for family, entry in state["routes"].items():
            timestamp = entry.get("last_switch_ts")
            if not providers.number(timestamp) or timestamp < 0:
                entry["last_switch_ts"] = (switched_at if family == "default"
                                           and providers.number(switched_at) and switched_at >= 0 else 0)
                repaired = True
        if not providers.number(switched_at) or switched_at < 0:
            state["last_switch_ts"] = route["last_switch_ts"]
            repaired = True
        if state.get("active_account") in ACCOUNTS and (
                state["active_account"] != route["active_account"]
                or state.get("last_switch_ts", 0) != route["last_switch_ts"]
                or state.get("pinned") != route.get("manual_account")):
            seed_routes(state)
            repaired = True
        if repaired:
            write_state(state)
    return state


STATE = load_state()
STATE_DIRTY = False


def save_state() -> None:
    global STATE_DIRTY
    STATE_DIRTY = not write_state(STATE)


def flush_state() -> None:
    if STATE_DIRTY:
        save_state()


def audit(rec: dict) -> None:
    if isinstance(model := rec.get("model"), str):
        rec["model"] = utf8_text(model)
    try:
        _write_audit(rec)
    except (OSError, ValueError) as exc:
        storage_error("audit_write", exc)
    roll_up(rec, time.strftime("%Y-%m-%d"))
    note_burn(rec)


def _write_audit(rec: dict) -> None:
    rec["ts"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    # A single process writes synchronously, so rollover cannot interleave with
    # another request. Each append reopens the path; external rename also works.
    line = (json.dumps(rec) + "\n").encode("utf-8")
    usage = rec.get("usage")
    if len(line) > AUDIT_MAX_BYTES and isinstance(usage, dict) and (
            "input_tokens_details" in usage or "output_tokens_details" in usage):
        details = usage.get("input_tokens_details")
        compact = {key: value for key, value in usage.items()
                   if key not in ("input_tokens_details", "output_tokens_details")}
        if isinstance(details, dict):
            written, long_writes = pricing.openai_cache_writes(details)
            if written:
                compact["cache_creation_input_tokens"] = max(written, compact.get("cache_creation_input_tokens", 0))
            if long_writes:
                compact["cache_write_12h_input_tokens"] = long_writes
        rec = dict(rec, usage=compact, usage_details_truncated=True)
        line = (json.dumps(rec) + "\n").encode("utf-8")
    if len(line) > AUDIT_MAX_BYTES:
        # A client-controlled model/path must not defeat the disk bound.
        rec = dict(rec, model=str(rec.get("model", ""))[:256],
                   path=str(rec.get("path", ""))[:1024], metadata_truncated=True)
        line = (json.dumps(rec) + "\n").encode("utf-8")
    if len(line) > AUDIT_MAX_BYTES and ("ratelimit" in rec or "rate_limits" in rec):
        rec = {key: value for key, value in rec.items() if key != "ratelimit"}
        if "rate_limits" in rec:
            rec["rate_limits"] = [{key: value for key, value in entry.items() if key != "headers"}
                                  for entry in rec["rate_limits"]]
        rec["ratelimit_truncated"] = True
        line = (json.dumps(rec) + "\n").encode("utf-8")
    if len(line) > AUDIT_MAX_BYTES:
        raise ValueError("audit_max_bytes is too small for one audit record")
    if AUDIT_PATH.exists() and AUDIT_PATH.stat().st_size + len(line) > AUDIT_MAX_BYTES:
        target, at = rotated_audit_path(time.time())
        AUDIT_PATH.replace(target)
        AUDIT_ROTATED[AUDIT_PATH] = at
        start_audit_compression()
    with AUDIT_PATH.open("ab") as f:
        f.write(line)


# Rotated audit files: audit.jsonl is renamed audit-STAMP.jsonl (STAMP its rotation time in UTC),
# then a thread compresses it to audit-STAMP.jsonl.gz and removes the plain copy. Nothing is
# deleted unless audit_keep_days is set. Readers take the .gz when both exist.
AUDIT_ROTATED: dict = {}  # audit path -> its latest rotation (or None), for the stats cache, once looked up
AUDIT_ERRORS: deque = deque(maxlen=32)  # (operation, error) from the compression thread
_AUDIT_JOB = {"thread": None, "again": False}
_AUDIT_JOB_LOCK = threading.Lock()


def rotated_audit_path(at: float) -> tuple:
    """A free rotation name for time `at` (moved on by microseconds if taken), and its time."""
    stem, suffix, _ = quota_rate.audit_name(AUDIT_PATH.name)
    micros = int(at * 1e6)
    while True:  # a name no plain or compressed file has yet
        stamp = time.strftime("%Y%m%dT%H%M%S", time.gmtime(micros // 1_000_000)) + f".{micros % 1_000_000:06d}Z"
        path = AUDIT_PATH.with_name(f"{stem}-{stamp}{suffix}")
        if not path.exists() and not path.with_name(path.name + ".gz").exists():
            return path, micros / 1e6
        micros += 1


def start_audit_compression() -> threading.Thread:
    """Compress rotated audit files in a thread; one runs at a time and runs again if asked meanwhile."""
    def run():
        while True:
            try:
                maintain_audit_files(time.time())
            except Exception as exc:  # the thread must not die silently
                AUDIT_ERRORS.append(("audit_compress", exc))
            with _AUDIT_JOB_LOCK:
                if not _AUDIT_JOB["again"]:
                    _AUDIT_JOB["thread"] = None
                    return
                _AUDIT_JOB["again"] = False

    with _AUDIT_JOB_LOCK:
        thread = _AUDIT_JOB["thread"]
        if thread is not None and thread.is_alive():
            _AUDIT_JOB["again"] = True
            return thread
        thread = _AUDIT_JOB["thread"] = threading.Thread(target=run, name="audit-compress", daemon=True)
        thread.start()
        return thread


def maintain_audit_files(now: float) -> None:
    """Off the event loop. Numbered copies from older releases get rotation names (from their mtime,
    oldest first); a leftover temporary file is removed; each plain rotated file is compressed: the
    .gz is written under a temporary name, synced and renamed into place, then the plain file is
    removed, so a crash at any point loses nothing and the next start finishes. With audit_keep_days,
    compressed files rotated before that many days ago are deleted."""
    directory = AUDIT_PATH.parent
    stem, suffix, pattern = quota_rate.audit_name(AUDIT_PATH.name)
    try:
        names = os.listdir(directory)
    except FileNotFoundError:  # no audit record written yet
        return
    floor = 0
    for name, _ in reversed(quota_rate.rotated_audit_files(AUDIT_PATH.name, names)):
        path = directory / name
        if name.startswith(AUDIT_PATH.name + "."):  # numbered: oldest is the highest number
            target, floor = rotated_audit_path(max(path.stat().st_mtime, floor + 1e-6))
            path.replace(target)
        else:
            floor = max(floor, quota_rate.stamp_time(pattern.fullmatch(name)[1]))
    names = os.listdir(directory)
    for name in names:
        if name.startswith(f".{stem}-") and name.endswith(".gz.tmp"):
            (directory / name).unlink(missing_ok=True)
    for name in sorted(names):
        m = pattern.fullmatch(name)
        if not m or m[2]:
            continue
        path, packed = directory / name, directory / (name + ".gz")
        if packed.exists():  # renamed into place before a crash: the plain copy is redundant
            path.unlink(missing_ok=True)
            continue
        tmp = directory / f".{name}.gz.tmp"
        try:
            with path.open("rb") as source, os.fdopen(
                    os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600), "wb") as out:
                with gzip.GzipFile(filename=name, mode="wb", fileobj=out, compresslevel=6,
                                   mtime=int(quota_rate.stamp_time(m[1]))) as z:
                    shutil.copyfileobj(source, z, 1024 * 1024)
                out.flush()
                os.fsync(out.fileno())
            tmp.replace(packed)
            providers.fsync_directory(directory)
            path.unlink()
            providers.fsync_directory(directory)
        except OSError as exc:
            AUDIT_ERRORS.append(("audit_compress", exc))
            tmp.unlink(missing_ok=True)
    if AUDIT_KEEP_DAYS:
        for name in os.listdir(directory):
            m = pattern.fullmatch(name)
            if m and m[2] and quota_rate.stamp_time(m[1]) < now - AUDIT_KEEP_DAYS * 86400:
                try:
                    (directory / name).unlink()
                except OSError as exc:
                    AUDIT_ERRORS.append(("audit_prune", exc))


def report_audit_errors() -> None:
    while AUDIT_ERRORS:
        storage_error(*AUDIT_ERRORS.popleft())


def latest_audit_rotation() -> float | None:
    if AUDIT_PATH not in AUDIT_ROTATED:
        try:
            newest = quota_rate.rotated_audit_files(AUDIT_PATH.name, os.listdir(AUDIT_PATH.parent))
            name, at = newest[0] if newest else (None, None)
            AUDIT_ROTATED[AUDIT_PATH] = (at if at is not None or name is None
                                         else (AUDIT_PATH.parent / name).stat().st_mtime)
        except OSError:
            return None
    return AUDIT_ROTATED[AUDIT_PATH]


def account_claims(info: dict) -> dict:
    return info["claims"] if "claims" in info else legacy_claims(info)


def applicable_claims(info: dict, family: str) -> dict:
    learned = info.get("learned_claims", {}).get(family, ())
    return {claim: reading for claim, reading in account_claims(info).items()
            if family in KNOWN_CLAIMS.get(claim, ()) or claim in learned}


def claim_reading(name: str, claim: str) -> dict:
    return account_claims(STATE["accounts"].get(name, {})).get(claim, {})


def claim_utilization(name: str, claim: str) -> float | None:
    reading = claim_reading(name, claim)
    reset = reading.get("reset")
    if reset is not None and reset <= time.time():
        return None
    return reading.get("utilization")


def utilization(name: str) -> float:
    return claim_utilization(name, "5h") or 0.0


def util_7d(name: str) -> float:
    return claim_utilization(name, "7d") or 0.0


def priority(name: str) -> int:
    """Lower = preferred. Accounts without a priority share the default tier."""
    return ACCOUNTS[name].get("priority", 100)


PLANS = dict(pricing.DEFAULT_PLANS)
BILLING_ERRORS: list = []
PROVIDER_BILLING: dict = {}


def load_billing() -> dict:
    """Each account's plan timeline from config: [(start ts, start date, plan, restarts
    the billing cycle)]. A broken entry is reported in the panel and ignored: billing is
    analytics and must never stop the proxy."""
    global PLANS, PROVIDER_BILLING
    PLANS, timelines, errors = pricing.load_billing(CFG.get("plans"), ACCOUNTS.values(), PLANS,
                                                    providers=CFG.get("providers"))
    PROVIDER_BILLING = timelines["openai"]
    BILLING_ERRORS.extend(errors)
    for error in errors:
        print(f"warning: billing ignored: {error}", file=sys.stderr)
    return timelines["claude"]


BILLING = load_billing()


def plan_at(name: str, ts: float):
    """The billing entry in force at ts (the first one before it starts), or None."""
    return pricing.plan_at(BILLING.get(name), ts)


def provider_plan_id(plan: str) -> str:
    return re.sub(r"[^a-z0-9]", "", plan.lower()).removeprefix("chatgpt")


def provider_billing_info(name: str, now: float) -> dict:
    entry = pricing.plan_at(PROVIDER_BILLING.get(name), now)
    if not entry:
        return {}
    plan = entry[2]
    quotas = getattr(PROVIDERS.get(name), "quotas", {})
    reported = providers.reported_quota_plan(quotas)
    return {"plan": plan, "price": PLANS[plan]["price"], "reported_plan": reported,
            "plan_mismatch": isinstance(reported, str) and provider_plan_id(plan) != provider_plan_id(reported)}


def weight(name: str, ts: float | None = None) -> float:
    """Weekly capacity relative to a Max account (Ultra 2, Pro 0.2): the plan in force
    at ts when the account has billing, else accounts[].weight."""
    entry = plan_at(name, time.time() if ts is None else ts)
    return PLANS[entry[2]]["weight"] if entry else ACCOUNTS[name].get("weight", 1)


def disabled(name: str) -> bool:
    return bool(ACCOUNTS[name].get("disabled"))


RECHECK_S = 300
AUTH_PROBE_S = 300
LAST_BLOCKED_ACCOUNT: dict[str | None, str] = {}


def routable(name: str) -> bool:
    return not disabled(name) and not STATE["accounts"].get(name, {}).get("auth_failed")


def family_route(family: str) -> dict:
    if "routes" not in STATE:
        seed_routes(STATE)
    return STATE["routes"][family]


def active_route_account(family: str) -> str | None:
    account = family_route(family)["active_account"]
    return account if account in ACCOUNTS and routable(account) else None


def project_default_route() -> None:
    route = family_route("default")
    STATE.update(active_account=route["active_account"], last_switch_ts=route["last_switch_ts"])
    if route.get("manual_account"):
        STATE["pinned"] = route["manual_account"]
    else:
        STATE.pop("pinned", None)


def claim_readings(name: str, family: str) -> dict:
    return applicable_claims(STATE["accounts"].get(name, {}), family)


def current_util(reading: dict, now: float) -> float | None:
    reset = reading.get("reset")
    return None if reset is not None and reset <= now else reading.get("utilization")


def claim_block_until(reading: dict) -> float:
    if reading.get("status") == "rejected" or reading.get("utilization", 0) >= 1:
        return max(reading.get("reset", 0), reading.get("recheck_at", 0))
    return 0


def blocker_deadline(name: str, family: str, now: float) -> float:
    deadline = STATE["accounts"].get(name, {}).get("blocks_by_family", {}).get(family, {}).get("until", 0)
    return max(deadline, max(map(claim_block_until, claim_readings(name, family).values()), default=0))


def claim_thresholds() -> dict:
    return {"5h": THRESHOLD, "7d": THRESHOLD_7D, "7d_oi": THRESHOLD_7D}


def soft_limited(name: str, family: str, now: float) -> bool:
    thresholds = claim_thresholds()
    return any((current_util(reading, now) or 0) >= thresholds.get(claim, float("inf"))
               for claim, reading in claim_readings(name, family).items())


def usable(name: str, family: str = "default") -> bool:
    now = time.time()
    return routable(name) and blocker_deadline(name, family, now) <= now and not soft_limited(name, family, now)


def weekly_reset(name: str, now: float) -> float:
    reset = claim_reading(name, "7d").get("reset") or float("inf")
    if reset <= now:
        week = 7 * 86400
        reset += ((now - reset) // week + 1) * week
    return reset


def earliest_relief(family: str = "default", now: float | None = None) -> float:
    now = time.time() if now is None else now
    return min((max(now, blocker_deadline(name, family, now)) for name in ACCOUNTS if routable(name)),
               default=now + RECHECK_S)


def quota_spent(name: str, family: str, now: float) -> bool:
    """Blocked by quota until a reset; five-minute rechecks after bursts or unexplained rejections do not count."""
    block = STATE["accounts"].get(name, {}).get("blocks_by_family", {}).get(family, {})
    return (block.get("quota") is True and block.get("until", 0) > now) or any(
        claim_block_until(reading) and reading.get("reset", 0) > now
        for reading in claim_readings(name, family).values())


def quota_health(now: float) -> dict:
    enabled = [name for name in ACCOUNTS if routable(name)]
    result = {}
    for family in MODEL_FAMILIES:
        spent = bool(enabled) and all(quota_spent(name, family, now) for name in enabled)
        result[family] = {"all_accounts_spent": spent, "earliest_relief": earliest_relief(family, now) if spent else None}
    return result


def next_blocked_account(family: str | None, enabled: list[str], now: float) -> str:
    previous = LAST_BLOCKED_ACCOUNT.get(family)
    if previous in enabled:
        account = enabled[(enabled.index(previous) + 1) % len(enabled)]
    else:
        account = min(enabled, key=lambda name: blocker_deadline(name, family or "default", now))
    LAST_BLOCKED_ACCOUNT[family] = account
    return account


def routing_util(name: str, family: str, now: float) -> float:
    readings = claim_readings(name, family)
    if (short := current_util(readings.get("5h", {}), now)) is not None:
        return short
    return max((current_util(reading, now) or 0 for reading in readings.values()), default=0)


def ordered_pick(pool: list, family: str, now: float) -> str | None:
    return min(pool, key=lambda name: (
        priority(name), weekly_reset(name, now) if STRATEGY == "consume-first" else 0,
        routing_util(name, family, now)), default=None)


def route_pool(family: str, now: float) -> list:
    return [name for name in ACCOUNTS if routable(name) and blocker_deadline(name, family, now) <= now]


def pick_account(family: str = "default") -> str | None:
    now = time.time()
    pool = route_pool(family, now)
    return ordered_pick([name for name in pool if not soft_limited(name, family, now)] or pool, family, now)


def switch_route(family: str, target: str, reason: str, now: float) -> None:
    route = family_route(family)
    previous = route["active_account"]
    route.update(active_account=target, last_switch_ts=now, manual_account=None)
    STATE["events"].append({"ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "type": "switch",
                            "family": family, "from": previous, "to": target, "reason": reason,
                            "util": routing_util(previous, family, now)})
    STATE["events"] = STATE["events"][-200:]
    if family == "default":
        project_default_route()


def select_account(family: str, now: float, *, update: bool = True) -> str | None:
    """Select an automatic account under the state lock."""
    route = family_route(family)
    current = route["active_account"]
    pool = route_pool(family, now)
    under = [name for name in pool if not soft_limited(name, family, now)]
    manual = route.get("manual_account") and current in under
    if update and route.get("manual_account") and not manual:
        route["manual_account"] = None
        if family == "default":
            project_default_route()
        save_state()
    if not pool:
        return None
    if current not in pool:
        target = ordered_pick(under or pool, family, now)
        if current not in ACCOUNTS or disabled(current):
            reason = "account_disabled"
        else:
            reason = "quota_exhausted" if routable(current) else "auth_failed"
    elif not under or manual or now - route["last_switch_ts"] < COOLDOWN_S:
        return current
    else:
        target = ordered_pick(under, family, now)
        if current not in under:
            readings = claim_readings(current, family)
            weekly_over = any((current_util(readings.get(claim, {}), now) or 0) >= THRESHOLD_7D
                              for claim in ("7d", "7d_oi"))
            if (not weekly_over and priority(target) >= priority(current)
                    and routing_util(target, family, now) > routing_util(current, family, now) - SWITCH_MARGIN):
                return current
            reason = f"utilization>={THRESHOLD}"
        elif priority(target) < priority(current):
            reason = "priority_recovery"
        elif STRATEGY == "consume-first" and weekly_reset(target, now) < weekly_reset(current, now) - CF_MARGIN_S:
            reason = "consume_first"
        else:
            return current
    if update and target != current:
        switch_route(family, target, reason, now)
        save_state()
    return target


def claim_field(field: str, value: str) -> float | str | None:
    if len(value) > 256:
        return None
    values = [part.strip().lower() for part in value.split(",")]
    if field == "status":
        if CLAIM_STATUS.fullmatch(values[0]) and all(part == values[0] for part in values):
            return values[0]
        return None
    try:
        numbers = [float(part) for part in values]
    except ValueError:
        return None
    number = numbers[0]
    if (providers.number(number) and (number > 0 if field == "reset" else number >= 0)
            and all(part == number for part in numbers)):
        return number
    return None


def parse_claims(headers: httpx.Headers, existing: dict) -> dict:
    claims = {}
    learned_count = 0
    fields = [(*match.groups(), value) for name, value in headers.items()
              if (match := CLAIM_HEADER.fullmatch(name.lower()))]
    for claim, field, value in sorted(fields):
        if claim == "overage" or claim.startswith(("overage-", "overage_")):
            continue
        if claim in KNOWN_CLAIMS or claim in existing:
            claims.setdefault(claim, {})
        parsed = claim_field(field, value)
        if parsed is None:
            continue
        if claim not in claims:
            if learned_count >= MAX_LEARNED_CLAIMS:
                continue
            learned_count += 1
        claims.setdefault(claim, {})[field] = parsed
    return claims


RATELIMIT_HEADERS_PATH = STATE_PATH.with_name("ratelimit_headers.json")
LATEST_RATELIMITS: dict = {}
RATELIMIT_HEADERS_DIRTY = False
MAX_RATELIMIT_MODELS = 16
RATELIMIT_HEADERS_MAX_BYTES = 8 * 1024 * 1024


def utf8_text(value: str, limit: int | None = None) -> str:
    value = value[:limit]
    return value if value.isascii() else value.encode("utf-8", errors="replace").decode("utf-8")


def snapshot_headers(headers: dict) -> dict:
    return {utf8_text(key, 100): utf8_text(value, 200)
            for key, value in list(headers.items())[:40] if isinstance(value, str)}


def remember_ratelimits(account: str, model, path: str, status: int, headers: dict, now: float) -> None:
    global RATELIMIT_HEADERS_DIRTY
    models = LATEST_RATELIMITS.setdefault(account, {})
    key = utf8_text(model, 256) if isinstance(model, str) else ""
    models.pop(key, None)
    models[key] = {"time": now, "status": status, "path": utf8_text(path, 1024),
                   "headers": snapshot_headers(headers)}
    while len(models) > MAX_RATELIMIT_MODELS:
        del models[next(iter(models))]
    RATELIMIT_HEADERS_DIRTY = True


def load_ratelimit_headers() -> None:
    global RATELIMIT_HEADERS_DIRTY
    try:
        with os.fdopen(os.open(RATELIMIT_HEADERS_PATH, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as f:
            info = os.fstat(f.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > RATELIMIT_HEADERS_MAX_BYTES:
                raise ValueError("invalid rate-limit snapshot file type or size")
            data = f.read(RATELIMIT_HEADERS_MAX_BYTES + 1)
        if len(data) > RATELIMIT_HEADERS_MAX_BYTES:
            raise ValueError("rate-limit snapshot too large")
        saved = json.loads(data)
        if not isinstance(saved, dict):
            raise ValueError("expected an account mapping")
    except FileNotFoundError:
        return
    except (OSError, ValueError, RecursionError) as exc:
        storage_error("ratelimit_headers_load", exc)
        return
    for name in CFG["configured_accounts"]:
        if not isinstance(models := saved.get(name), dict):
            continue
        valid = {}
        for model, row in models.items():
            if (not isinstance(row, dict) or not providers.number(row.get("time")) or row["time"] < 0
                    or type(row.get("status")) is not int or not 100 <= row["status"] <= 599
                    or not isinstance(row.get("path"), str) or not isinstance(row.get("headers"), dict)):
                continue
            valid[utf8_text(model, 256)] = dict(time=row["time"], status=row["status"],
                                                path=utf8_text(row["path"], 1024),
                                                headers=snapshot_headers(row["headers"]))
        if valid:
            LATEST_RATELIMITS[name] = dict(sorted(valid.items(), key=lambda pair: pair[1]["time"])[-MAX_RATELIMIT_MODELS:])
    RATELIMIT_HEADERS_DIRTY = saved != LATEST_RATELIMITS


def save_ratelimit_headers() -> None:
    global RATELIMIT_HEADERS_DIRTY
    if not RATELIMIT_HEADERS_DIRTY:
        return
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", dir=RATELIMIT_HEADERS_PATH.parent,
                                         prefix=".ratelimit_headers.", suffix=".tmp", delete=False) as f:
            tmp = Path(f.name)
            json.dump(LATEST_RATELIMITS, f)
            f.flush()
            os.fsync(f.fileno())
        tmp.replace(RATELIMIT_HEADERS_PATH)
        providers.fsync_directory(RATELIMIT_HEADERS_PATH.parent)
    except (OSError, ValueError, TypeError, RecursionError) as exc:
        storage_error("ratelimit_headers_write", exc)
        if tmp is not None:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
    else:
        RATELIMIT_HEADERS_DIRTY = False


load_ratelimit_headers()


def audit_claude_answer(rec: dict, account: str, family: str | None, reported: dict, headers: dict) -> None:
    claims = {}
    unfamiliar = 0
    for claim, fields in sorted(reported.items()):
        if not fields:
            continue
        if claim not in KNOWN_CLAIMS:
            if unfamiliar >= MAX_LEARNED_CLAIMS:
                continue
            unfamiliar += 1
        claims[claim] = fields
    rec["util"] = {claim: fields["utilization"] for claim, fields in claims.items() if "utilization" in fields}
    claim_ids = sorted(claims)
    previous = STATE.setdefault("audit_claim_ids", {}).setdefault(account, {})
    scope = family or "non_inference"
    if model_family(rec["model"]) == "fable" or previous.get(scope, []) != claim_ids:
        rec["ratelimit"] = headers
    else:
        rec.pop("ratelimit", None)
    previous[scope] = claim_ids


def record_ratelimit_diagnostics(account, model, path, status, headers, at, *, rec=None, family=None, reported=None):
    if rec is not None:
        rec["util"] = {}
        rec["util_at"] = at
        rec.pop("ratelimit", None)
    try:
        raw = rate_limit_headers(headers)
        if rec is not None:
            audit_claude_answer(rec, account, family, reported, raw)
        remember_ratelimits(account, model, path, status, raw, at)
    except Exception as exc:
        storage_error("ratelimit_diagnostics", exc)


def observe_claims(info: dict, claims: dict, reported: dict, status: int, family: str | None, now: float,
                   *, retire_shared: bool) -> None:
    if not reported:
        return
    info["claims"] = claims
    learned = info.setdefault("learned_claims", {}) if family is not None else {}
    members = set(learned.get(family, ()))
    weekly = reported.get("7d", {})
    weekly_snapshot = "utilization" in weekly and weekly.get("reset", 0) > now
    if retire_shared and 200 <= status < 300 and weekly_snapshot and "5h" not in reported:
        claims.pop("5h", None)
    if family is not None and 200 <= status < 300:
        info.setdefault("last_success_claims", {})[family] = sorted(reported)
        if weekly_snapshot:
            info.get("blocks_by_family", {}).pop(family, None)
            if family == "fable" and "7d_oi" not in reported:
                claims.pop("7d_oi", None)
            for claim in members - reported.keys():
                if not any(claim in ids for other, ids in learned.items() if other != family):
                    claims.pop(claim, None)
            members.intersection_update(reported)
    count = sum(claim not in KNOWN_CLAIMS for claim in claims)
    for claim, fields in reported.items():
        if not fields or (claim == "7d_oi" and family != "fable"):
            continue
        if claim not in KNOWN_CLAIMS:
            if family is None or (claim not in claims and count >= MAX_LEARNED_CLAIMS):
                continue
            count += claim not in claims
            members.add(claim)
        reading = claims.setdefault(claim, {})
        if reading.get("reset", now + 1) <= now and (
                fields.get("reset", 0) > now or ("utilization" in fields and "reset" not in fields)):
            # A new window cannot inherit the old window's usage or rejection.
            reading.clear()
        if ("status" not in fields and 200 <= status < 300
                and fields.get("utilization", 1) < 1 and fields.get("reset", 0) > now):
            reading.pop("status", None)
        reading.update(fields, seen_at=now)
        fresh_exhaustion = fields.get("status") == "rejected" or ("reset" not in fields
                                                                  and fields.get("utilization", 0) >= 1)
        if fresh_exhaustion and reading.get("reset", 0) <= now:
            reading["recheck_at"] = now + RECHECK_S
        elif ((reading.get("status") != "rejected" and reading.get("utilization", 0) < 1)
              or reading.get("reset", 0) > now):
            reading.pop("recheck_at", None)
    if family is not None:
        learned[family] = sorted(members)
    sync_legacy_claims(info)


def aggregate_reset(info: dict, headers: httpx.Headers, family: str, now: float) -> float | None:
    """The reset a Fable rejection is held until, when its claim names one."""
    representative = headers.get("anthropic-ratelimit-unified-representative-claim", "").strip().lower()
    if family == "fable" and (representative in ("seven_day_oi", "7d_oi") or "fable" in representative):
        reading = account_claims(info).get("7d_oi", {})
        for value in (reading.get("reset"), headers.get("anthropic-ratelimit-unified-reset")):
            try:
                reset = float(value)
            except (TypeError, ValueError):
                continue
            if providers.number(reset) and reset > now:
                return reset
    return None


async def note_response(account: str, headers: httpx.Headers, status: int, *, family: str | None = "default",
                        repeated_burst: bool = False, policy: str = "automatic",
                        model=None, path: str | None = None, rec: dict | None = None,
                        received_at: float | None = None, started_at: float | None = None) -> str | None:
    """Observe headers once and classify an automatic 429 for its own family."""
    global STATE_DIRTY
    async with state_lock:
        info = STATE["accounts"].setdefault(account, {})
        was_auth_failed = bool(info.get("auth_failed"))
        now = time.time()
        at = now if received_at is None else received_at
        claims = account_claims(info)
        reported = parse_claims(headers, claims)
        has_claims = any(reported.values())
        probe = policy == "observe"
        last_401 = info.get("last_401_at", 0)
        started = at if started_at is None else started_at
        if (status == 401 and (family is not None or probe) and at >= last_401
                and (not probe or started >= info.get("last_auth_success_at", 0))):
            count = info.get("auth_failures", 0) + 1
            info.update(auth_failures=count, last_401_at=at)
            info.setdefault("auth_failed_since", at)
            if probe and count >= 3 and not info.get("auth_failed"):
                info["auth_failed"] = True
                STATE["events"].append({"ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "type": "auth_failed",
                                        "account": account, "reason": "401 confirmed by gateway probe"})
                STATE["events"] = STATE["events"][-200:]
        elif (status != 401 and (has_claims or ((family is not None or probe) and 200 <= status < 300))
              and started >= last_401):
            for key in ("auth_failed", "auth_failures", "auth_failed_since", "last_401_at"):
                info.pop(key, None)
            if family is not None:
                info["last_auth_success_at"] = max(at, info.get("last_auth_success_at", 0))
        if path is not None:
            record_ratelimit_diagnostics(account, model, path, status, headers, at,
                                         rec=rec, family=family, reported=reported)
        observe_claims(info, claims, reported, status, family, now,
                       retire_shared=family is not None or policy == "observe")
        aggregate = headers.get("anthropic-ratelimit-unified-status")
        if aggregate:
            info["status"] = aggregate
        if has_claims:
            info["last_seen"] = at
            info.pop("answers_without_quota_headers", None)
        elif (family is not None or probe) and (200 <= status < 300 or status == 429):
            info["answers_without_quota_headers"] = info.get("answers_without_quota_headers", 0) + 1
        STATE_DIRTY = True
        if bool(info.get("auth_failed")) != was_auth_failed:
            if info.get("auth_failed"):
                for route_family in MODEL_FAMILIES:
                    if family_route(route_family)["active_account"] == account:
                        select_account(route_family, now)
            flush_state()
        if policy == "observe":
            if not has_claims:
                print(f"warning: usage refresh of {account}: HTTP {status} without usage headers", file=sys.stderr)
            return None
        family = family or "default"
        if status == 429 and blocker_deadline(account, family, now) <= now:
            if aggregate == "rejected" or (family == "fable" and repeated_burst):
                reset = aggregate_reset(info, headers, family, now) if aggregate == "rejected" else None
                block = {"until": reset or now + RECHECK_S, "reason": "rejected" if aggregate == "rejected" else "repeated_429"}
                if reset:
                    block["quota"] = True  # held until a quota reset, not a five-minute recheck
                info.setdefault("blocks_by_family", {})[family] = block
            else:
                try:
                    pace = float(headers.get("retry-after", ""))
                except ValueError:
                    pace = 15
                pace = min(max(pace, 0), 60) if providers.number(pace) else 15
                info.setdefault("pace_by_family", {})[family] = now + pace
                return "burst"
        if status == 429:
            if policy == "strict":
                return "strict"
            target = select_account(family, now, update=policy == "automatic")
            return "switched" if target is not None and target != account else "exhausted"
        if policy == "automatic" and family_route(family)["active_account"] == account:
            target = select_account(family, now)
            return "switched" if target is not None and target != account else None
        return None


# Cheapest call that returns the unified headers on a setup-token: /api/oauth/usage
# needs the user:profile scope and count_tokens omits them. A model the plan
# can't use answers 429 with no headers, so replace this one when it retires.
REFRESH_MODEL = "claude-haiku-4-5"
REFRESH_BODY = json.dumps({"model": REFRESH_MODEL, "max_tokens": 1,
                           "messages": [{"role": "user", "content": "."}]}).encode()
_REFRESH_TRIED: dict = {}
_CONFIRM_NEXT: dict = {}  # account -> earliest time for its next auth confirmation
_CONFIRM_TASKS: dict[str, asyncio.Task] = {}
_PROBING_ACCOUNTS: set[str] = set()
PROBE_TIMEOUT_S = 5  # auth probes: a client's 401 confirmation should not wait long
REFRESH_PROBE_TIMEOUT_S = 60  # ordinary idle refreshes: well below the client's 600 s read timeout
CONFIRM_RETRY_S = 5  # after a confirmation that got no answer; one that answered waits AUTH_PROBE_S


async def probe_account(name: str, *, confirm: bool = False) -> None:
    started_at = time.time()
    if name in _PROBING_ACCOUNTS:
        return
    info = STATE["accounts"].get(name, {})
    if confirm:
        if (info.get("auth_failed") or info.get("auth_failures", 0) < 3
                or started_at < _CONFIRM_NEXT.get(name, 0)):
            return
        _CONFIRM_NEXT[name] = started_at + CONFIRM_RETRY_S  # until it answers
    _PROBING_ACCOUNTS.add(name)
    _REFRESH_TRIED[name] = started_at
    try:
        request = client.build_request("POST", "/v1/messages", content=REFRESH_BODY, headers={
            "authorization": f"Bearer {ACCOUNTS[name]['token']}",
            "anthropic-version": "2023-06-01", "anthropic-beta": "oauth-2025-04-20",
            "content-type": "application/json"})
        deadline = PROBE_TIMEOUT_S if confirm or info.get("auth_failed") else REFRESH_PROBE_TIMEOUT_S
        r = await asyncio.wait_for(client.send(request, stream=True), deadline)
        if confirm:
            # It answered: a client whose own requests keep failing must not drive a
            # confirmation every few seconds.
            _CONFIRM_NEXT[name] = started_at + AUTH_PROBE_S
        try:
            await note_response(name, r.headers, r.status_code, family=None, policy="observe",
                                model=REFRESH_MODEL, path="/v1/messages", received_at=time.time(),
                                started_at=started_at)
        finally:
            await r.aclose()
    except (httpx.HTTPError, asyncio.TimeoutError) as exc:
        print(f"warning: usage refresh of {name} failed ({type(exc).__name__})", file=sys.stderr)
    finally:
        _PROBING_ACCOUNTS.discard(name)


def queue_auth_confirmation(name: str) -> None:
    info = STATE["accounts"].get(name, {})
    if (info.get("auth_failed") or info.get("auth_failures", 0) < 3 or name in _CONFIRM_TASKS
            or name in _PROBING_ACCOUNTS or time.time() < _CONFIRM_NEXT.get(name, 0)):
        return

    def done(task: asyncio.Task) -> None:
        _CONFIRM_TASKS.pop(name, None)
        if not task.cancelled() and (exc := task.exception()):
            print(f"warning: auth confirmation failed ({type(exc).__name__})", file=sys.stderr)

    task = _CONFIRM_TASKS[name] = asyncio.create_task(probe_account(name, confirm=True))
    task.add_done_callback(done)


async def refresh_idle_accounts() -> None:
    """Usage headers only arrive with traffic, so an idle account's numbers go
    stale and quota spent outside the proxy (claude.ai, a direct Claude Code
    login) stays invisible until a switch lands on it. Probe idle accounts for
    quota and check rejected tokens again every five minutes."""
    probes = []
    for name in ACCOUNTS:
        now = time.time()
        info = STATE["accounts"].get(name, {})
        confirming = not info.get("auth_failed") and info.get("auth_failures", 0) >= 3
        if confirming:
            if disabled(name) or now < _CONFIRM_NEXT.get(name, 0):
                continue
            probes.append(probe_account(name, confirm=True))
            continue
        interval = AUTH_PROBE_S if info.get("auth_failed") else REFRESH_IDLE_S
        last = _REFRESH_TRIED.get(name, 0)
        if not info.get("auth_failed"):
            last = max(last, info.get("last_seen", 0))
        if disabled(name) or not interval or now - last < interval:
            continue
        probes.append(probe_account(name, confirm=confirming))
    for result in await asyncio.gather(*probes, return_exceptions=True):
        if isinstance(result, Exception):
            raise result


LAST_LOOP_OK: float | None = None
REFRESH_LOOP_DEAD = False
REFRESH_LOOP_STARTED_AT = time.time()
REFRESH_LOOP_INTERVAL = 60


def refresh_done(task: asyncio.Task) -> None:
    global REFRESH_LOOP_DEAD
    if not task.cancelled():
        REFRESH_LOOP_DEAD = True
        error = task.exception()
        reason = type(error).__name__ if error else "unexpected exit"
        print(f"error: refresh loop stopped ({reason})", file=sys.stderr)


REFRESH_SWEEP_WAIT_S = 15  # then save anyway; a stalled probe must not hold the saves


async def refresh_loop() -> None:
    sweep = None
    try:
        while True:
            sweep = await refresh_cycle(sweep)
            await asyncio.sleep(REFRESH_LOOP_INTERVAL)
    finally:
        if sweep is not None:
            sweep.cancel()


async def refresh_cycle(sweep: asyncio.Task | None) -> asyncio.Task | None:
    """One maintenance cycle. Returns the probe sweep if it is still running; the next
    cycle waits for it again instead of starting another."""
    global LAST_LOOP_OK
    ok = True
    if sweep is None:
        sweep = asyncio.create_task(refresh_idle_accounts())
    try:
        await asyncio.wait_for(asyncio.shield(sweep), REFRESH_SWEEP_WAIT_S)
    except asyncio.TimeoutError:
        pass
    except Exception as exc:
        ok = False
        print(f"warning: refresh_idle_accounts failed ({type(exc).__name__})", file=sys.stderr)
    if sweep.done():
        sweep = None
    now = time.time()
    for step, args in ((record_history, (now,)), (record_runway, (now,)), (flush_state, ()), (save_rollup, ()),
                       (save_quotas, ()), (save_quota_history, (now,)), (save_ratelimit_headers, ()),
                       (maintain_usage_resets, (now,)), (report_audit_errors, ()), (save_storage_errors, ())):
        try:
            step(*args)
        except Exception as exc:
            ok = False
            print(f"warning: {step.__name__} failed ({type(exc).__name__})", file=sys.stderr)
    if ok:
        LAST_LOOP_OK = time.time()
    return sweep


WEBHOOK_POLL_S = 30
WEBHOOK_MIN_INTERVAL_S = 60
WEBHOOK_TIMEOUT_S = 5
# Two provider maintenance cycles: a stored access token that expired while the gateway
# was down reads unavailable until maintain_loop refreshes it.
WEBHOOK_STARTUP_GRACE_S = 120
# After a failed delivery, wait 60 s, doubling per further failure, up to 15 min.
WEBHOOK_BACKOFF_S = 60
WEBHOOK_MAX_BACKOFF_S = 900
WEBHOOK_DELIVERY = {"failures": 0, "failed_at": 0.0}
STORAGE_ALERT_QUIET_S = 300


def webhook_alerts(now: float, opened: dict | None = None) -> dict:
    opened = opened or {}
    alerts = {}
    for family, health in quota_health(now).items():
        if health["all_accounts_spent"]:
            alerts["family_spent", family] = {
                "family": family, "earliest_relief": health["earliest_relief"],
                "detail": "Every account with a usable token is blocked by quota.",
            }
    for account in ACCOUNTS:
        if disabled(account):
            continue
        info = STATE["accounts"].get(account, {})
        if info.get("auth_failed"):
            alerts["auth_failed", account] = {"account": account, "detail": "An inference probe confirmed token rejection."}
        elif info.get("answers_without_quota_headers", 0) >= ALERT_CFG["missing_quota_headers_after"]:
            alerts["quota_headers_missing", account] = {"account": account, "detail": "Consecutive answers lacked quota headers."}
    for name, provider in PROVIDERS.items():
        if provider.status()["state"] in ("down", "unavailable"):
            alerts["provider_down", name] = {"provider": name, "detail": "The provider is unavailable."}
    for name, route in API_KEY_SETS.items():
        info = route.status()
        usable = [key for key in info["keys"] if key not in info["unavailable"]]
        if info["state"] != "ok":
            detail = ("No key in the set is usable." if info["state"] == "down"
                      else "Some keys in the set are unusable.")
        elif usable and set(usable) <= set(info["rejected"]):
            detail = "Every usable key in the set rejected the last request with 401 or 402."
        elif info["rejected"]:
            detail = "Some keys in the set rejected the last request with 401 or 402."
        else:
            continue
        alerts["api_key_set_failing", name] = {"api_key_set": name, "detail": detail}
    if REFRESH_LOOP_DEAD:
        alerts["refresh_loop", ""] = {"detail": "The refresh loop stopped."}
    elif now - (LAST_LOOP_OK or REFRESH_LOOP_STARTED_AT) >= 3 * REFRESH_LOOP_INTERVAL:
        alerts["refresh_loop", ""] = {"detail": "The refresh loop has not completed a recent cycle."}
    threshold = ALERT_CFG.get("runway_low_minutes", 60)
    for provider, families in runway_report(now).items():
        for family, entry in families.items():
            key = ("runway_low", f"{provider}/{family}")
            if key in opened:
                # The binding claim runs out first among those that do so before their reset.
                # Clear well above the threshold, not on a small wobble, and not while the
                # estimate is missing (idle, or collecting after a restart). Without an estimate,
                # it clears once the claim it opened on has reset or holds more quota than it
                # did then; with one, the threshold and its hysteresis decide.
                minutes = entry["minutes_left"]
                low = not entry.get("relieved") and (minutes is None or minutes < threshold * 1.5)
                recorded = opened.get(key) or {}
                claim = recorded.get("claim") or entry.get("claim")
                then = (entry.get("claims") or {}).get(claim, entry) if claim else entry
                if minutes is None and (
                        (providers.number(recorded.get("next_reset")) and recorded["next_reset"] <= now) or (
                        providers.number(recorded.get("left_percent")) and providers.number(then.get("left_percent"))
                        and then["left_percent"] > recorded["left_percent"])):
                    low = False
            else:
                # Any claim of the family that runs out within the threshold before its reset.
                # An account whose allowance is unknown may hold plenty: wait for its reading.
                short = [(c, e) for c, e in (entry.get("claims") or {None: entry}).items()
                         if e["minutes_left"] is not None and e["minutes_left"] < threshold
                         and not e.get("relieved") and not e.get("unknown_accounts")]
                low = bool(short)
                claim, entry = min(short, key=lambda item: item[1]["minutes_left"]) if short else (None, entry)
                minutes = entry["minutes_left"]
            if low:
                alerts[key] = {
                    "provider": provider, "family": family, "minutes_left": minutes,
                    "next_reset": entry["next_reset"], "left_percent": entry.get("left_percent"),
                    **({"claim": claim} if claim else {}),
                    "detail": f"About {minutes} minutes of quota left at the last 30 minutes' burn rate."
                    if minutes is not None else "Quota was low; no current burn estimate."}
    for op, entry in STORAGE_ERRORS.items():
        if now - entry["last_failure"] < STORAGE_ALERT_QUIET_S:
            alerts["storage_error", op] = {"operation": op, "detail": "A storage operation failed recently."}
    return alerts


async def post_webhook(client, webhook: dict, payload: dict) -> None:
    if webhook["format"] == "ntfy" and payload["event"] == "reset_expiring":
        expired = payload["state"] == "expired"
        urgent = expired or payload["offset_minutes"] <= URGENT_REMINDER_MIN
        title = f"claude-rotate: {payload['type']} reset of {payload['target']} " + (
            "expired" if expired else f"expires in {minutes_text(payload['minutes_left'])}")
        message = payload["detail"] + (f"\nNote: {payload['note']}" if payload.get("note") else "")
        kwargs = {"content": message.encode(), "headers": {
            "Content-Type": "text/plain; charset=utf-8",
            "Title": title.encode("ascii", "replace").decode(),  # a header value; the message keeps the name
            "Priority": "5" if urgent else "4", "Tags": "alarm_clock",
        }}
    elif webhook["format"] == "ntfy":
        active = payload["state"] == "active"
        context = ", ".join(f"{key} {payload[key]}" for key in ("account", "provider", "api_key_set", "family",
                                                                 "operation")
                            if key in payload)
        message = (context + ": " if context else "") + payload["detail"]
        kwargs = {"content": message.encode(), "headers": {
            "Content-Type": "text/plain; charset=utf-8",
            "Title": f"claude-rotate: {payload['event'].replace('_', ' ')} ({payload['state']})",
            "Priority": "4" if active else "2", "Tags": "warning" if active else "white_check_mark",
        }}
    else:
        kwargs = {"json": payload}
    async with client.stream("POST", webhook["url"], **kwargs) as response:
        response.raise_for_status()


async def deliver_webhook_alerts(client, opened: dict, attempts: dict, now: float) -> None:
    webhook = ALERT_CFG["webhook"]
    current = {key: details for key, details in webhook_alerts(now, opened).items()
               if key[0] in webhook.get("events", WEBHOOK_EVENTS)}
    if webhook_backing_off(now):
        return
    for key in sorted(current.keys() ^ opened.keys()):
        clock = time.monotonic()
        if clock - attempts.get(key, -float("inf")) < WEBHOOK_MIN_INTERVAL_S:
            continue
        attempts[key] = clock
        active = key in current
        details = (current if active else opened)[key]
        # Details first: a stored entry from open_alerts.json must not replace these fields.
        payload = {**details, "event": key[0], "state": "active" if active else "cleared", "time": now}
        if not active:
            payload["detail"] = "Condition cleared."
            payload.pop("earliest_relief", None)
            if key[0] == "runway_low":  # today's figures, not those from when it opened
                provider, _, family = key[1].partition("/")
                entry = runway_report(now).get(provider, {}).get(family, {})
                # The claim it opened on, when the family still reports it.
                entry = (entry.get("claims") or {}).get(details.get("claim"), entry)
                payload.update(minutes_left=entry.get("minutes_left"), next_reset=entry.get("next_reset"))
        if not await send_webhook(client, webhook, payload, now):
            break
        if active:
            opened[key] = details
        else:
            del opened[key]
    clock = time.monotonic()
    for key in list(attempts.keys() - current.keys() - opened.keys()):
        if clock - attempts[key] >= WEBHOOK_MIN_INTERVAL_S:
            del attempts[key]


def webhook_backing_off(now: float) -> bool:
    delivery = WEBHOOK_DELIVERY
    return bool(delivery["failures"]) and now - delivery["failed_at"] < min(
        WEBHOOK_BACKOFF_S * 2 ** (delivery["failures"] - 1), WEBHOOK_MAX_BACKOFF_S)


async def webhook_cycle(client, opened: dict, attempts: dict, now: float) -> None:
    """Alerts, then usage reset reminders; a failure in one does not stop the other."""
    try:
        await deliver_webhook_alerts(client, opened, attempts, now)
    except Exception as exc:
        print(f"warning: webhook evaluation failed ({type(exc).__name__})", file=sys.stderr)
    webhook = ALERT_CFG.get("webhook")
    if not webhook or "reset_expiring" not in webhook.get("events", WEBHOOK_EVENTS) or webhook_backing_off(now):
        return
    try:
        await deliver_reset_reminders(client, webhook, now)
    except Exception as exc:
        print(f"warning: usage reset reminders failed ({type(exc).__name__})", file=sys.stderr)


async def send_webhook(client, webhook: dict, payload: dict, now: float) -> bool:
    """Post one message; a failure starts or extends the shared backoff."""
    delivery = WEBHOOK_DELIVERY
    try:
        await asyncio.wait_for(post_webhook(client, webhook, payload), WEBHOOK_TIMEOUT_S)
    except (httpx.HTTPError, asyncio.TimeoutError) as exc:
        if not delivery["failures"]:
            print(f"warning: webhook delivery failing ({type(exc).__name__}); retrying with backoff",
                  file=sys.stderr)
        delivery.update(failures=min(delivery["failures"] + 1, 32), failed_at=now)
        return False
    if delivery["failures"]:
        print(f"webhook delivery recovered after {delivery['failures']} failed attempts", file=sys.stderr)
        delivery.update(failures=0, failed_at=0.0)
    return True


URGENT_REMINDER_MIN = 10  # this close to expiry, and at expiry, ntfy gets its highest priority
RESET_EXPIRY_NOTICE_S = 86400  # an expiry first seen later than this (downtime, no webhook) stays silent
RESET_LABELS = {"5h": "5-hour", "weekly": "weekly", "fable": "Fable"}


def minutes_text(minutes: int) -> str:
    return f"{minutes} min" if minutes < 90 else f"{minutes / 60:.1f}".removesuffix(".0") + " h"


def due_reset_message(rec: dict, now: float, offsets: list) -> int | None:
    """The message a reset is owed now: the latest reminder offset reached (minutes before
    expiry) or 0 for its expiry; None when that one was sent. A restart or downtime thus
    sends only the latest, and an offset passed while delivery failed is dropped."""
    if rec["status"] == "applied":
        return None
    left = rec["expires_at"] - now
    if left <= 0:
        return 0 if 0 not in rec["reminders_sent"] and -left < RESET_EXPIRY_NOTICE_S else None
    due = [offset for offset in offsets if left <= offset * 60]
    return min(due) if due and min(due) not in rec["reminders_sent"] else None


def reset_message(rec: dict, offset: int, now: float) -> dict:
    label = f"{RESET_LABELS[rec['type']]} reset of {rec['target']}"
    at = time.strftime("%a %d %b %H:%M %Z", time.localtime(rec["expires_at"]))
    minutes = max(0, round((rec["expires_at"] - now) / 60))
    where = "Claude" if rec["kind"] == "claude" else "Codex"
    detail = (f"The {label} expired unused at {at}." if offset == 0 else
              f"The {label} expires in {minutes_text(minutes)}, at {at}. "
              f"Apply it in {where} settings, then mark it applied.")
    return {"event": "reset_expiring", "state": "expired" if offset == 0 else "reminder", "reset_id": rec["id"],
            "target": rec["target"], "kind": rec["kind"], "type": rec["type"], "expires_at": rec["expires_at"],
            "minutes_left": minutes, "offset_minutes": offset, "note": rec.get("note"), "detail": detail,
            "time": now}


async def deliver_reset_reminders(client, webhook: dict, now: float) -> None:
    """One-shot messages, recorded in each reset so a restart does not send them again."""
    sweep_usage_resets(now)
    offsets = ALERT_CFG.get("reset_reminders", DEFAULT_RESET_REMINDERS)
    for rec in sorted(USAGE_RESETS.values(), key=lambda rec: (rec["expires_at"], rec["id"])):
        offset = due_reset_message(rec, now, offsets)
        if offset is None:
            continue
        if not await send_webhook(client, webhook, reset_message(rec, offset, now), now):
            return
        # An earlier offset not yet sent is superseded by this one.
        rec["reminders_sent"] = sorted({*rec["reminders_sent"], offset, *(o for o in offsets if o > offset)},
                                       reverse=True)
        save_usage_resets()


# Alerts sent as active and not yet cleared, so a restart can still send "cleared".
OPEN_ALERTS_PATH = STATE_PATH.with_name("open_alerts.json")


def load_open_alerts() -> dict:
    try:
        rows = json.loads(OPEN_ALERTS_PATH.read_text())
        if not isinstance(rows, list) or any(
                not isinstance(row, dict) or row.get("event") not in WEBHOOK_EVENTS
                or not isinstance(row.get("subject"), str) or not isinstance(row.get("details"), dict)
                for row in rows):
            raise ValueError("invalid open alerts")
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, RecursionError) as exc:
        print(f"warning: ignoring {OPEN_ALERTS_PATH.name} ({type(exc).__name__})", file=sys.stderr)
        return {}
    return {(row["event"], row["subject"]): row["details"] for row in rows}


def save_open_alerts(opened: dict) -> bool:
    rows = [{"event": event, "subject": subject, "details": details} for (event, subject), details in opened.items()]
    try:
        providers.write_private(OPEN_ALERTS_PATH, json.dumps(rows), backup=False)
    except OSError as exc:
        storage_error("open_alerts_write", exc)
        return False
    return True


async def webhook_loop() -> None:
    opened, attempts = load_open_alerts(), {}
    saved = dict(opened)
    await asyncio.sleep(WEBHOOK_STARTUP_GRACE_S)
    async with httpx.AsyncClient(trust_env=False) as client:
        while True:
            await webhook_cycle(client, opened, attempts, time.time())
            if opened != saved and save_open_alerts(opened):
                saved = dict(opened)
            await asyncio.sleep(WEBHOOK_POLL_S)


# Banked usage resets, recorded by hand: Claude and Codex offer them and each expires
# unused. The gateway reminds before the expiry and re-reads the quota once one is applied.
USAGE_RESETS_PATH = STATE_PATH.with_name("usage_resets.json")
USAGE_RESETS_VERSION = 1
RESET_TYPES = ("5h", "weekly", "fable")
RESET_KINDS = ("claude", "openai-siwc")
RESET_STATUSES = ("pending", "applied", "expired")
RESET_KEEP_S = 30 * 86400  # applied and expired records, then dropped
MAX_USAGE_RESETS = 200
RESET_NOTE_MAX = 200
RESET_ID = re.compile(r"[0-9a-f]{12}")
USAGE_RESETS: dict = {}
USAGE_RESETS_DIRTY = False
USAGE_RESETS_UNSAVED = False  # the last save failed or was blocked: changes exist only in memory
USAGE_RESETS_BLOCKED = False  # the file could not be read or moved aside: never overwrite it


def valid_reset(rec) -> bool:
    return bool(isinstance(rec, dict) and isinstance(rec.get("id"), str) and RESET_ID.fullmatch(rec["id"])
                and isinstance(rec.get("target"), str) and rec.get("kind") in RESET_KINDS
                and rec.get("type") in RESET_TYPES and rec.get("status") in RESET_STATUSES
                and providers.number(rec.get("expires_at")) and providers.number(rec.get("created_at"))
                and (providers.number(rec.get("applied_at")) if rec.get("status") == "applied"
                     else rec.get("applied_at") is None or providers.number(rec["applied_at"]))
                and (rec.get("note") is None or (isinstance(rec["note"], str) and len(rec["note"]) <= RESET_NOTE_MAX))
                and isinstance(rec.get("reminders_sent"), list)
                and all(type(m) is int and m >= 0 for m in rec["reminders_sent"]))


def load_usage_resets() -> dict:
    global USAGE_RESETS_BLOCKED
    try:
        data = json.loads(USAGE_RESETS_PATH.read_text())
        if (not isinstance(data, dict) or data.get("version") != USAGE_RESETS_VERSION
                or not isinstance(data.get("resets"), list)):
            raise ValueError("invalid usage resets")
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, RecursionError) as exc:
        storage_error("usage_resets_load", exc)
        kept = USAGE_RESETS_PATH.with_name(f"{USAGE_RESETS_PATH.name}.corrupt-{time.time_ns()}")
        try:
            if isinstance(exc, OSError):
                raise exc
            USAGE_RESETS_PATH.rename(kept)
        except OSError:
            USAGE_RESETS_BLOCKED = True
            print(f"error: {USAGE_RESETS_PATH.name} could not be read or moved aside; usage resets "
                  "recorded now are kept in memory only", file=sys.stderr)
        else:
            print(f"error: corrupt {USAGE_RESETS_PATH.name} moved to {kept.name}; starting without usage resets",
                  file=sys.stderr)
        return {}
    records = {rec["id"]: rec for rec in data["resets"] if valid_reset(rec)}
    if len(records) != len(data["resets"]):
        storage_error("usage_resets_load", ValueError(f"{len(data['resets']) - len(records)} invalid records skipped"))
    return records


def save_usage_resets() -> bool:
    global USAGE_RESETS_DIRTY, USAGE_RESETS_UNSAVED
    USAGE_RESETS_DIRTY = USAGE_RESETS_UNSAVED = True
    if USAGE_RESETS_BLOCKED:
        return False
    rows = sorted(USAGE_RESETS.values(), key=lambda rec: (rec["expires_at"], rec["id"]))
    try:
        providers.write_private(USAGE_RESETS_PATH, json.dumps({"version": USAGE_RESETS_VERSION, "resets": rows}),
                                backup=False)
    except OSError as exc:
        storage_error("usage_resets_write", exc)
        return False
    USAGE_RESETS_DIRTY = USAGE_RESETS_UNSAVED = False
    return True


def sweep_usage_resets(now: float) -> None:
    """Mark pending resets past their expiry as expired; drop records 30 days after they ended."""
    global USAGE_RESETS_DIRTY
    for rid, rec in list(USAGE_RESETS.items()):
        if rec["status"] == "pending" and rec["expires_at"] <= now:
            rec["status"] = "expired"
            USAGE_RESETS_DIRTY = True
        ended = rec["applied_at"] if rec["status"] == "applied" else rec["expires_at"]
        if rec["status"] != "pending" and now - ended >= RESET_KEEP_S:
            del USAGE_RESETS[rid]
            USAGE_RESETS_DIRTY = True


def maintain_usage_resets(now: float) -> None:
    sweep_usage_resets(now)
    if USAGE_RESETS_DIRTY:
        save_usage_resets()


def reset_view(rec: dict, now: float) -> dict:
    return {key: rec.get(key) for key in ("id", "target", "kind", "type", "expires_at", "note", "created_at",
                                          "status", "applied_at", "reminders_sent")} | {
        "seconds_left": max(0, round(rec["expires_at"] - now)) if rec["status"] == "pending" else None}


def usage_resets_view(now: float) -> list:
    sweep_usage_resets(now)
    pending = sorted((rec for rec in USAGE_RESETS.values() if rec["status"] == "pending"),
                     key=lambda rec: (rec["expires_at"], rec["id"]))
    ended = sorted((rec for rec in USAGE_RESETS.values() if rec["status"] != "pending"),
                   key=lambda rec: rec["applied_at"] or rec["expires_at"], reverse=True)
    return [reset_view(rec, now) for rec in pending + ended]


def reset_reminders_enabled() -> bool:
    """Whether reset_expiring messages have somewhere to go."""
    webhook = ALERT_CFG.get("webhook")
    return bool(webhook) and "reset_expiring" in webhook.get("events", WEBHOOK_EVENTS)


def reset_targets() -> dict:
    """What a reset can belong to: a Claude account, or an openai-siwc provider (Codex)."""
    targets = {name: "claude" for name in ACCOUNTS}
    for name, provider in PROVIDERS.items():
        if getattr(provider, "kind", None) == "openai-siwc":
            targets.setdefault(name, "openai-siwc")
    return targets


USAGE_RESETS.update(load_usage_resets())


QUOTAS_PATH = STATE_PATH.with_name("provider_quotas.json")
QUOTAS_SAVED = {"text": None}


def load_quotas() -> None:
    """The OpenAI quota figures last seen before a restart: image figures come only with
    image answers, so without this a restart would clear them until the next image."""
    try:
        saved = json.loads(QUOTAS_PATH.read_text())
    except FileNotFoundError:
        return
    except (OSError, ValueError) as exc:
        print(f"warning: ignoring {QUOTAS_PATH} ({type(exc).__name__})", file=sys.stderr)
        return
    for name, prov in PROVIDERS.items():
        figures = saved.get(name) if isinstance(saved, dict) else None
        if hasattr(prov, "quotas") and isinstance(figures, dict):
            prov.quotas.update({k: v for k, v in figures.items() if isinstance(k, str) and isinstance(v, dict)})
    QUOTAS_SAVED["text"] = json.dumps(quota_figures())


def quota_figures() -> dict:
    return {name: p.quotas for name, p in PROVIDERS.items() if getattr(p, "quotas", None)}


def save_quotas() -> None:
    """Write the figures when they changed (at most once a minute, from the refresh loop)."""
    text = json.dumps(quota_figures())
    if text == QUOTAS_SAVED["text"]:
        return
    try:
        providers.write_private(QUOTAS_PATH, text, backup=False)
        QUOTAS_SAVED["text"] = text
    except OSError as exc:
        storage_error("quotas_write", exc)


QUOTA_HISTORY_PATH = STATE_PATH.with_name("provider_quota_history.json")
QUOTA_HISTORY_VERSION = 1
QUOTA_HISTORY_CLEANUP = False
QUOTA_ORPHANS: dict = {}  # removed providers' saved history -> QuotaHistory, until archived
ARCHIVE_DIR = STATE_PATH.with_name("history")


def quota_record_ok(r) -> bool:
    return (isinstance(r, list) and len(r) == 4 and isinstance(r[0], str) and isinstance(r[1], str)
            and type(r[2]) is int and isinstance(r[3], list) and len(r[3]) == 4 and providers.number(r[3][0]))


def weekly_record_ok(r) -> bool:
    return (isinstance(r, dict) and providers.number(r.get("ts")) and isinstance(r.get("accounts"), dict)
            and all(isinstance(v, list) and len(v) == 2 and all(providers.number(x) for x in v)
                    for v in r["accounts"].values()))


# [provider, limit, minutes, reading] and usage_history.json's samples, once older than the live window.
QUOTA_ARCHIVE = history_archive.Archive(ARCHIVE_DIR, "quota", lambda r: r[3][0], lambda r: tuple(r[:3]), quota_record_ok)
WEEKLY_ARCHIVE = history_archive.Archive(ARCHIVE_DIR, "weekly", lambda r: r["ts"], lambda r: "", weekly_record_ok)


def archive_records(store: history_archive.Archive, records: list, operation: str) -> bool:
    """Append records that leave the live window; False (and a storage error) if they must stay in it."""
    try:
        damaged = store.append(records)
    except history_archive.Busy:
        return False  # a request is reading it: the next cycle writes
    except OSError as exc:
        storage_error(operation, exc)
        return False
    for _, exc in damaged:
        storage_error("history_archive_damaged", exc)
    return True


# Archive reads get a thread of their own, so a cold read never waits behind the proxy's to_thread work.
ARCHIVE_READER = concurrent.futures.ThreadPoolExecutor(1, thread_name_prefix="history-archive")


async def read_archived(store: history_archive.Archive, start: float, end: float) -> list:
    records, damaged = await asyncio.get_running_loop().run_in_executor(ARCHIVE_READER, store.window, start, end)
    for _, exc in damaged:
        storage_error("history_archive_damaged", exc)
    return records


def quota_histories() -> dict:
    return {name: p.quota_history for name, p in PROVIDERS.items()
            if isinstance(p, providers.OpenAISiwc)}


def quota_history_snapshot(now: float) -> dict:
    return {name: series for name, history in quota_histories().items()
            if (series := history.snapshot(now))}


def load_quota_history() -> None:
    global QUOTA_HISTORY_CLEANUP
    try:
        saved = json.loads(QUOTA_HISTORY_PATH.read_text())
    except FileNotFoundError:
        return
    except (OSError, ValueError, RecursionError) as exc:
        print(f"warning: ignoring {QUOTA_HISTORY_PATH} ({type(exc).__name__})", file=sys.stderr)
        return
    if (not isinstance(saved, dict) or type(saved.get("version")) is not int
            or saved["version"] != QUOTA_HISTORY_VERSION or not isinstance(saved.get("providers"), dict)):
        print(f"warning: ignoring {QUOTA_HISTORY_PATH} (unsupported history format)", file=sys.stderr)
        return
    now = time.time()
    QUOTA_ORPHANS.clear()
    histories = quota_histories()
    for name in saved["providers"]:
        if isinstance(name, str) and name not in histories:  # a removed provider: its history goes to the archive
            histories[name] = QUOTA_ORPHANS[name] = providers.QuotaHistory()
    for name, history in histories.items():
        series = saved["providers"].get(name)
        if not isinstance(series, list):
            continue
        for entry in series:
            if not isinstance(entry, dict) or not isinstance(entry.get("points"), list):
                continue
            for point in entry["points"]:
                # Readings older than the live window stay until the next save archives them.
                if isinstance(point, list) and len(point) == 4 and providers.number(point[0]) and point[0] <= now:
                    history.add(entry.get("limit"), entry.get("minutes"), point)
        if name not in QUOTA_ORPHANS:
            history.cap_series()
        history.dirty = False
    QUOTA_HISTORY_CLEANUP = saved["providers"] != quota_history_snapshot(now)


def save_quota_history(now: float) -> None:
    global QUOTA_HISTORY_CLEANUP
    by_name = quota_histories()
    histories = by_name.values()
    for history in histories:
        history.prune(now, float("-inf"))  # thin first: the archive gets what the live file kept
    cutoff = providers.history_cutoff(now)
    # Readings leaving the live window, those a bound evicted, and every reading of a removed provider.
    batch = [[name, limit, minutes, point] for name, history in by_name.items()
             for limit, minutes, point in history.expired(cutoff) + history.evicted]
    batch += [[name, limit, minutes, point] for name, history in QUOTA_ORPHANS.items()
              for limit, minutes, point in history.expired(float("inf"))]
    if batch and not archive_records(QUOTA_ARCHIVE, batch, "quota_history_archive"):
        cutoff = float("-inf")  # kept live (and removed providers in the live file) until it can be written
    elif batch:
        QUOTA_HISTORY_CLEANUP = QUOTA_HISTORY_CLEANUP or bool(QUOTA_ORPHANS)
        QUOTA_ORPHANS.clear()
        for history in histories:
            history.evicted.clear()
    for history in histories:
        history.prune(now, cutoff)
    if not QUOTA_HISTORY_CLEANUP and not any(h.dirty for h in histories):
        return
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", dir=QUOTA_HISTORY_PATH.parent,
                                         prefix=".provider_quota_history.", suffix=".tmp", delete=False) as f:
            tmp = Path(f.name)
            json.dump({"version": QUOTA_HISTORY_VERSION, "providers": quota_history_snapshot(now) | {
                name: series for name, history in QUOTA_ORPHANS.items() if (series := history.snapshot(now))}}, f)
            f.flush()
            os.fsync(f.fileno())
        tmp.replace(QUOTA_HISTORY_PATH)
        providers.fsync_directory(QUOTA_HISTORY_PATH.parent)
    except OSError as exc:
        storage_error("quota_history_write", exc)
        if tmp is not None:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
    else:
        QUOTA_HISTORY_CLEANUP = False
        for history in histories:
            history.dirty = False


load_quotas()
load_quota_history()
HISTORY_PATH = STATE_PATH.with_name("usage_history.json")
SAMPLE_S, PROJECT_DAYS = 1800, 7.5


def load_history() -> list:
    try:
        history = json.loads(HISTORY_PATH.read_text())
    except FileNotFoundError:
        return []
    except (OSError, ValueError) as exc:
        # The chart is disposable; a damaged file must not stop the proxy.
        print(f"warning: ignoring {HISTORY_PATH} ({type(exc).__name__})", file=sys.stderr)
        return []
    return history if isinstance(history, list) else []


HISTORY = load_history()


def weekly_snapshot() -> dict:
    snapshot = {}
    for name in ACCOUNTS:
        reading = claim_reading(name, "7d")
        if not disabled(name) and reading.get("reset"):
            snapshot[name] = [round(util_7d(name), 4), reading["reset"]]
    return snapshot


def record_history(now: float) -> None:
    """One weekly-usage snapshot of every enabled account per SAMPLE_S, kept HISTORY_DAYS, then archived."""
    if HISTORY and now - HISTORY[-1]["ts"] < SAMPLE_S:
        return
    snapshot = weekly_snapshot()
    if not snapshot:
        return
    sample = {"ts": round(now), "accounts": snapshot,
              "seen_at": {name: claim_reading(name, "7d").get("seen_at") for name in snapshot}}
    ledger_sample(HISTORY[-1] if HISTORY else None, sample)
    HISTORY.append(sample)
    cutoff = providers.history_cutoff(now)
    old = next((i for i, s in enumerate(HISTORY) if s["ts"] >= cutoff), len(HISTORY))
    if old and archive_records(WEEKLY_ARCHIVE, HISTORY[:old], "history_archive"):
        del HISTORY[:old]
    try:
        providers.write_private(HISTORY_PATH, json.dumps(HISTORY), backup=False)
    except OSError as exc:
        storage_error("history_write", exc)


def sample_levels(sample: dict):
    """(name, weight then, weekly use, reset) for each account of a history sample still enabled."""
    for name, (u, reset) in sample["accounts"].items():
        if name in ACCOUNTS and not disabled(name):
            # the plan in force then: an upgrade steps capacity
            yield name, weight(name, sample["ts"]), u, reset


def archived_series(samples: list) -> list:
    """weekly_series's [ts, used, capacity] for archived samples."""
    out = []
    for sample in samples:
        levels = list(sample_levels(sample))
        out.append([round(sample["ts"]), round(sum(w * u for _, w, u, _ in levels) * 100, 1),
                    round(sum(w for _, w, _, _ in levels) * 100, 1)])
    return out


def weekly_series(now: float) -> list:
    """[ts, used, capacity, spent] in % of one weekly quota. `used` sums each enabled
    account's current weekly usage (weighted), so it drops at that account's reset;
    `capacity` sums the weights. `spent` adds up the weekly rises seen since the first
    sample, so the run-out rate can be measured without resets cancelling usage."""
    points, spent, seen = [], 0.0, {}
    for sample in HISTORY + [{"ts": now, "accounts": weekly_snapshot()}]:
        used = cap = 0.0
        for name, w, u, reset in sample_levels(sample):
            last_reset, last_u = seen.get(name, (reset, u))  # first sight is a baseline
            if reset > last_reset + 3600:  # a new weekly window: all of it is new usage
                spent += w * u
            elif u > last_u:  # against the last reading: a bought reset lowers usage mid-week
                spent += w * (u - last_u)
            seen[name] = (max(reset, last_reset), u)
            used += w * u
            cap += w
        points.append([round(sample["ts"]), round(used * 100, 1), round(cap * 100, 1), round(spent * 100, 1)])
    return points


def weekly_outlook(now: float) -> dict:
    """The chart's series plus a PROJECT_DAYS projection: spend the last 24 h rate
    consume-first (soonest weekly reset first); while every enabled account is at
    100% usage pauses until the next reset. `eta` is the first such moment."""
    points = weekly_series(now)
    out = {"series": [p[:3] for p in points], "projection": [], "rate_per_day": None,
           "eta": None, "back": None, "back_account": None,
           "capacity": round(sum(weight(n) for n in weekly_snapshot()) * 100)}
    day = [p for p in points if p[0] >= now - 86400]
    # Usage cannot rise while every account is spent, so time at the limit would
    # understate demand: count only the stretches with quota left (as the panel shades).
    span = sum(b[0] - a[0] for a, b in zip(day, day[1:]) if a[2] - a[1] > 0.1)
    if span < 3600:
        out["note"] = "not enough history with quota left yet to measure a rate"
        return out
    rate = (day[-1][3] - day[0][3]) / span  # % of one weekly quota per second
    out["rate_per_day"] = round(rate * 86400, 1)
    accts = {n: [u * 100, reset] for n, (u, reset) in weekly_snapshot().items()}
    if rate <= 0 or not accts:
        out["note"] = "weekly usage did not rise over the last 24 h"
        return out
    for a in accts.values():
        while a[1] <= now:  # reset passed with no reading since: assume the next week follows
            a[1] += 7 * 86400

    def left():
        return sum(weight(n) * (100 - u) for n, (u, _) in accts.items())

    def point(t):
        return [round(t), round(sum(weight(n) * u for n, (u, _) in accts.items()), 1), out["capacity"]]

    t, horizon = now, now + PROJECT_DAYS * 86400
    proj = [point(t)]
    while t < horizon:
        nxt = min(accts, key=lambda n: accts[n][1])
        reset = accts[nxt][1]
        end = min(reset, horizon)
        empty = t + left() / rate
        if empty < end:  # everything spent before the next reset: flat until it
            for a in accts.values():
                a[0] = 100.0
            proj.append(point(empty))
            if out["eta"] is None:
                out.update(eta=round(empty), back=round(reset), back_account=nxt)
        else:
            spend = rate * (end - t)
            for n in sorted(accts, key=lambda n: accts[n][1]):
                take = min(spend, weight(n) * (100 - accts[n][0]))
                accts[n][0] += take / weight(n)
                spend -= take
        proj.append(point(end))
        if end == reset:
            accts[nxt] = [0.0, reset + 7 * 86400]
            proj.append(point(end))
        t = end
    out["projection"] = proj
    return out


def codex_projection(points: list, now: float, minutes: int) -> dict:
    """weekly_outlook's method for one OpenAI weekly window, from its quota history
    [seen, used %, resets_at, source]: rise at the last 24 h rate (time at 100% left
    out), flat at 100% until resets_at, 0 there, then the same rate again."""
    out = {"projection": [], "eta": None, "note": None}
    # window_end: the current window's reset as last read, None from a new window until a reading gives it.
    spent, last, last_reset, window_end, day = 0.0, None, 0, None, []
    for seen, used, reset, _ in points:
        # A reading whose own reset is behind it still reports the old window: the new one has quota left.
        stale = bool(reset) and reset <= seen
        level = 0.0 if stale else used
        if last is not None:
            # A new window once its reset has passed (not on a stale reading), or on a drop while no reset is
            # known: all of it is new usage. A reset time that moves with no drop is the same window.
            if (seen >= window_end and not stale) if window_end else used < last:
                spent, window_end = spent + used, None
            elif used > last:
                spent += used - last
        if reset and reset > seen:
            window_end = reset
        last, last_reset = used, max(reset or 0, last_reset)
        if seen >= now - 86400:
            day.append((seen, level, spent))
    if points:  # idle time since the last reading counts, at 0 after a reset that passed since
        tail = [(last_reset, 0.0), (now, 0.0)] if points[-1][0] < last_reset <= now else [(now, level)]
        day += [(t, u, spent) for t, u in tail if t >= now - 86400]
    span = sum(b[0] - a[0] for a, b in zip(day, day[1:]) if a[1] < 100)
    rate = (day[-1][2] - day[0][2]) / span if span >= 3600 else None  # % per second
    if rate is None:
        out["note"] = "not enough history with quota left yet to measure a rate"
    elif rate <= 0:
        out["note"], rate = "weekly usage did not rise over the last 24 h", None
    if not last_reset:
        out["note"] = out["note"] or "reset time unknown"
        return out
    window, (seen, u), reset = minutes * 60, points[-1][:2], last_reset
    while reset <= now:  # reset passed with no reading since: assume the next window follows
        reset += window
    if seen < reset - window or stale:
        u = 0.0
    if rate is None:
        if u >= 100:  # spent, with no rate to project past the reset: at the limit until it
            out.update(projection=[[round(now), 100], [round(reset), 100], [round(reset), 0]], eta=round(now))
        return out
    t, horizon = now, now + PROJECT_DAYS * 86400
    proj = [[t, u]]
    while t < horizon:
        end = min(reset, horizon)
        full = t + (100 - u) / rate
        if full < end:
            proj.append([full, 100.0])
            u = 100.0
            if out["eta"] is None:
                out["eta"] = round(full)
        else:
            u += rate * (end - t)
        proj.append([end, u])
        if end == reset:
            u, reset = 0.0, reset + window
            proj.append([end, u])
        t = end
    out["projection"] = [[round(t), round(u, 1)] for t, u in proj]
    return out


# Runway: minutes of runtime left per provider and model family at the burn rate of the
# last 30 minutes. Samples live in memory; after a restart it collects for 10 minutes.
RUNWAY_WINDOW_S = 1800
RUNWAY_MIN_SPAN_S = 600
RUNWAY_SAMPLES: deque = deque()  # (ts, {source: spent}), one per maintenance cycle
RUNWAY_SEEN: dict = {}  # source -> member -> (utilization, reset) at the last sample
RUNWAY_SPENT: dict = {}  # source -> weekly-quota rises summed (weighted fraction of one quota)
RUNWAY_BURNS: deque = deque()  # (ts, family source, device, estimated cost) of recent requests
# The claims that can stop each Claude family; the family's runway is the shortest.
CLAUDE_FAMILY_CLAIMS = {"default": ("7d", "5h"), "fable": ("7d_oi", "7d", "5h")}
WEEK_MINUTES = 7 * 24 * 60


def runway_members(now: float) -> dict:
    """source -> member -> reading. Claude sources are (anthropic, claim) over the usable
    accounts that report the claim; an openai-siwc source is (provider, limit) with the
    limit's weekly window, else its longest."""
    members = {}
    for claim in dict.fromkeys(c for claims in CLAUDE_FAMILY_CLAIMS.values() for c in claims):
        group, unknown = {}, {}
        for name in ACCOUNTS:
            if not routable(name):
                continue
            reading = claim_reading(name, claim)
            u, reset = reading.get("utilization"), reading.get("reset")
            if providers.number(u) and providers.number(reset):
                group[name] = {"u": 0.0 if reset <= now else min(max(u, 0.0), 1.0), "reset": reset,
                               "w": weight(name), "seen": reading.get("seen_at")}
            else:
                # No reading yet (idle probes use Haiku, so an unused account has no Fable
                # reading): count its allowance as full, and as unknown.
                unknown[name] = {"u": 0.0, "reset": None, "w": weight(name), "unknown": True}
        if group:
            members[ANTHROPIC, claim] = group | unknown
    for name, prov in PROVIDERS.items():
        if not isinstance(prov, providers.OpenAISiwc):
            continue
        for limit, figures in (getattr(prov, "quotas", None) or {}).items():
            windows = [w for w in (figures.get("primary"), figures.get("secondary")) if isinstance(w, dict)
                       and providers.number(w.get("used_percent")) and providers.number(w.get("resets_at"))]
            if not windows:
                continue
            window = next((w for w in windows if w.get("window_minutes") == WEEK_MINUTES),
                          max(windows, key=lambda w: w.get("window_minutes") or 0))
            reset = window["resets_at"]
            used = 0.0 if reset <= now else min(max(window["used_percent"] / 100, 0.0), 1.0)
            members[name, limit] = {limit: {"u": used, "reset": reset, "w": 1.0,
                                            "seen": window.get("seen_at", figures.get("seen_at")),
                                            "window_minutes": window.get("window_minutes")}}
    return members


def runway_accumulate(members: dict, seen: dict, spent: dict, now: float) -> None:
    """Add each member's rise since its last reading; a new window counts all its usage.
    A rise after a reading older than the window happened over an unknown stretch (often
    outside the gateway), so it moves the baseline without counting as burn."""
    for source, group in members.items():
        last = seen.setdefault(source, {})
        total = spent.get(source, 0.0)
        for member, m in group.items():
            if m.get("unknown"):
                continue
            u, reset, read_at = m["u"], m["reset"], m.get("seen")
            if member in last:
                prev_u, prev_reset, prev_read_at = last[member]
                stale = (providers.number(prev_read_at) and prev_read_at < now - RUNWAY_WINDOW_S
                         and read_at != prev_read_at)
                if not stale:
                    if reset > prev_reset + 3600:
                        total += m["w"] * u
                    elif u > prev_u:
                        total += m["w"] * (u - prev_u)
                reset = max(reset, prev_reset)
            last[member] = (u, reset, read_at)
        spent[source] = total


def record_runway(now: float) -> None:
    runway_accumulate(runway_members(now), RUNWAY_SEEN, RUNWAY_SPENT, now)
    RUNWAY_SAMPLES.append((now, dict(RUNWAY_SPENT)))
    while RUNWAY_SAMPLES and RUNWAY_SAMPLES[0][0] < now - RUNWAY_WINDOW_S - 300:
        RUNWAY_SAMPLES.popleft()


def note_burn(rec: dict, now: float | None = None) -> None:
    """Remember a request's estimated cost by device, for each source's device shares."""
    now = time.time() if now is None else now
    device, provider = rec.get("device"), rec.get("provider")
    if not isinstance(device, str) or "api_key_set" in rec:  # an API key spends no plan quota
        return
    if provider is None:
        source = (ANTHROPIC, model_family(rec.get("model")))
    elif isinstance(PROVIDERS.get(provider), providers.OpenAISiwc):
        source = (provider, None)  # one share table for all of the provider's limits
    else:
        return
    model = rec.get("model")
    cost = api_cost(model if isinstance(model, str) else None, rec.get("usage") or {}, provider)
    RUNWAY_BURNS.append((now, source, device, cost if providers.number(cost) and cost > 0 else 0.0))
    while RUNWAY_BURNS and RUNWAY_BURNS[0][0] < now - RUNWAY_WINDOW_S:
        RUNWAY_BURNS.popleft()


def device_shares(now: float, sources) -> dict:
    """Each device's part of the estimated cost of the given sources' recent requests."""
    costs, counts = {}, {}
    for ts, source, device, cost in RUNWAY_BURNS:
        if ts >= now - RUNWAY_WINDOW_S and source in sources:
            costs[device] = costs.get(device, 0.0) + cost
            counts[device] = counts.get(device, 0) + 1
    # Without a price for any of them, count requests instead.
    weights = costs if sum(costs.values()) > 0 else counts
    total = sum(weights.values())
    return {device: round(value / total, 2) for device, value in
            sorted(weights.items(), key=lambda item: -item[1]) if value / total >= 0.005}


def runway_entry(source: tuple, group: dict, spent: dict, base, now: float) -> dict:
    resets = [m["reset"] for m in group.values() if m["reset"] is not None and m["reset"] > now]
    left = sum(m["w"] * (1 - m["u"]) for m in group.values())
    entry = {"minutes_left": None, "next_reset": min(resets) if resets else None,
             "rate_per_hour": None, "left_percent": round(left * 100, 1)}
    if source[0] == ANTHROPIC:
        entry["unknown_accounts"] = sum(1 for m in group.values() if m.get("unknown"))
    if base is None or now - base[0] < RUNWAY_MIN_SPAN_S or source not in base[1]:
        entry["note"] = "collecting: the burn rate needs 10 minutes of readings"
        return entry
    rate = (spent[source] - base[1][source]) / (now - base[0])
    entry["rate_per_hour"] = round(rate * 3600 * 100, 2)
    if left <= 0:
        entry["minutes_left"] = 0
    elif rate > 0:
        entry["minutes_left"] = round(left / rate / 60)
    else:
        entry["note"] = "no measurable burn in the last 30 minutes"
    minutes, reset = entry["minutes_left"], entry["next_reset"]
    # A reset that comes before the quota runs out is relief, not a shortfall.
    entry["relieved"] = minutes is not None and reset is not None and reset <= now + minutes * 60
    return entry


def binding_claim(entries: dict) -> str:
    """The claim that runs out first among those that run out before their reset; if each
    resets first, the one that runs out first; without an estimate, the one with the least left."""
    timed = [claim for claim, entry in entries.items() if entry["minutes_left"] is not None]
    short = [claim for claim in timed if not entries[claim]["relieved"]]
    if short or timed:
        return min(short or timed, key=lambda claim: entries[claim]["minutes_left"])
    return min(entries, key=lambda claim: entries[claim]["left_percent"])


def runway_report(now: float) -> dict:
    members = runway_members(now)
    seen = {source: dict(group) for source, group in RUNWAY_SEEN.items()}
    spent = dict(RUNWAY_SPENT)
    runway_accumulate(members, seen, spent, now)  # current readings as the latest point
    base = next((sample for sample in RUNWAY_SAMPLES if sample[0] >= now - RUNWAY_WINDOW_S), None)
    usable = sum(1 for name in ACCOUNTS if routable(name))
    report = {ANTHROPIC: {}}
    for family, claims in CLAUDE_FAMILY_CLAIMS.items():
        # An account without a reading counts unless quota stops it for this family until a
        # reset: one that cannot serve the family would otherwise hold its alert closed. A
        # five-minute recheck after a burst or an unexplained rejection does not count.
        groups = {claim: {name: m for name, m in members[ANTHROPIC, claim].items()
                          if not m.get("unknown") or not quota_spent(name, family, now)}
                  for claim in claims if (ANTHROPIC, claim) in members}
        entries = {claim: runway_entry((ANTHROPIC, claim), group, spent, base, now) for claim, group in groups.items()}
        if not entries:
            report[ANTHROPIC][family] = {"minutes_left": None, "next_reset": None, "rate_per_hour": None,
                                         "left_percent": None, "claim": None, "claims": {}, "accounts": usable,
                                         "devices": {}, "note": "no quota readings yet"}
            continue
        claim = binding_claim(entries)
        # Every family that spends the claim: 7d and 5h count every Claude request, 7d_oi Fable ones.
        families = [f for f, fc in CLAUDE_FAMILY_CLAIMS.items() if claim in fc]
        report[ANTHROPIC][family] = entries[claim] | {
            "claim": claim, "claims": entries, "accounts": len(groups[claim]),
            "devices": device_shares(now, {(ANTHROPIC, f) for f in families})}
    for (provider, limit), group in members.items():
        if provider == ANTHROPIC:
            continue
        report.setdefault(provider, {})[limit] = runway_entry((provider, limit), group, spent, base, now) | {
            "window_minutes": group[limit]["window_minutes"], "devices": device_shares(now, {(provider, None)})}
    return report


def status_claims(info: dict, now: float) -> dict:
    applicable = {family: applicable_claims(info, family) for family in MODEL_FAMILIES}
    thresholds = claim_thresholds()
    out = {}
    for claim, reading in account_claims(info).items():
        reset = reading.get("reset")
        rejected = reading.get("status") == "rejected"
        until = claim_block_until(reading)
        current = current_util(reading, now)
        if (reset is not None and reset <= now) or (current is None and not reading.get("status")):
            freshness = "awaiting_reading"
        else:
            freshness = "current"
        out[claim] = {
            "label": CLAIM_LABELS.get(claim, claim),
            "families": [family for family in MODEL_FAMILIES if claim in applicable[family]],
            "utilization": reading.get("utilization"), "effective_utilization": current,
            "reset": reset, "seen_at": reading.get("seen_at"), "status": reading.get("status"),
            "freshness": freshness, "threshold": thresholds.get(claim),
            "block_reason": ("rejected" if rejected else "exhausted") if until > now else None,
            "blocked_until": until if until > now else None,
        }
    return out


DAYS_REFUSED = {"error": "days must be a whole number from 1 to 365"}


def history_days(request: Request) -> int | None:
    """The optional ?days=N that limits the history served (the panel asks for its range); None serves all of it."""
    raw = request.query_params.get("days")
    if raw is None:
        return None
    if not (raw.isascii() and raw.isdigit() and len(raw) <= 3 and 1 <= int(raw) <= 365):
        raise ValueError(raw)
    return int(raw)


def since(points: list, cutoff: float) -> list:
    """Time-sorted points from cutoff on, plus the newest one before it: a line with no reading in
    the range keeps its last one, and with it its band and projection on the panel."""
    first = next((i for i, p in enumerate(points) if p[0] >= cutoff), len(points))
    return points[max(first - 1, 0):]


@app.get("/rotate/status")
async def rotate_status(request: Request):
    if not panel_allowed(request):
        return JSONResponse({"error": "unknown device key"}, status_code=401)
    try:
        days = history_days(request)
    except ValueError:
        return JSONResponse(DAYS_REFUSED, status_code=400)
    now = time.time()
    weekly = weekly_outlook(now)
    if days:
        weekly["series"] = since(weekly["series"], now - days * 86400)
    live = HISTORY[0]["ts"] if HISTORY else now
    if days and days > HISTORY_DAYS:  # the older part from the archive
        start, end = now - days * 86400, providers.history_cutoff(now)
        samples = await read_archived(WEEKLY_ARCHIVE, start, end)
        weekly["series"] = archived_series([s for s in samples if s["ts"] < live]) + weekly["series"]
        weekly["archive_step"] = history_archive.step_for(end - start)
        weekly["archive_until"] = live  # points before it come from the archive, thinned
    weekly["history_from"] = min(t for t in (WEEKLY_ARCHIVE.oldest(), live) if t is not None)
    accounts = {}
    for name in ACCOUNTS:
        info = dict(STATE["accounts"].get(name, {}))
        info["claims"] = status_claims(info, now)
        for claim in GENERAL_CLAIMS:
            reading = info["claims"].get(claim)
            for field, prefix in (("utilization", "util"), ("reset", "reset")):
                key = f"{prefix}_{claim}"
                if reading is not None and reading[field] is not None:
                    info[key] = reading[field]
                else:
                    info.pop(key, None)
            if reading is not None:
                info[f"effective_util_{claim}"] = reading["effective_utilization"] or 0.0
        info["priority"] = priority(name)
        info["disabled"] = disabled(name)
        info["auth_failed"] = bool(info.get("auth_failed"))
        info["auth_failures"] = info.get("auth_failures", 0)
        info["auth_failed_since"] = info.get("auth_failed_since") if info["auth_failed"] else None
        info["last_quota_header_at"] = info.get("last_seen")
        info["answers_without_quota_headers"] = info.get("answers_without_quota_headers", 0)
        info["eligible_by_family"] = {family: usable(name, family) for family in MODEL_FAMILIES}
        info["blocks_by_family"] = {f: b for f, b in info.get("blocks_by_family", {}).items() if b["until"] > now}
        if info.get("reset_5h"):
            info["reset_5h_in_min"] = max(0, round((info["reset_5h"] - now) / 60))
        if info.get("reset_7d"):
            info["reset_7d_in_h"] = max(0, round((info["reset_7d"] - now) / 3600, 1))
        accounts[name] = info
    active = {family: active_route_account(family) for family in MODEL_FAMILIES}
    manual = {family: family_route(family).get("manual_account") if active[family] else None
              for family in MODEL_FAMILIES}
    pins = {}
    for device in CFG["devices"]:
        if granted(device, ANTHROPIC) and not api_key_pin(device, ANTHROPIC):
            pin, source = device_pin(device)
            pins[device] = {"account_pin": pin, "source": source}
    return {
        "active_account": active["default"],
        "pinned": manual["default"] if manual["default"] == active["default"] else None,
        "active_by_family": active,
        "manual_by_family": manual,
        "device_pins": pins,
        "pin_targets": {name: name in ACCOUNTS and not disabled(name)
                        for name in sorted(CFG["configured_accounts"])},
        "switch_threshold": THRESHOLD,
        "switch_threshold_7d": THRESHOLD_7D,
        "strategy": STRATEGY,
        "hold_max_s": HOLD_MAX_S,
        "accounts": accounts,
        "recent_events": STATE["events"][-10:],
        "last_loop_ok": LAST_LOOP_OK,
        "refresh_loop_dead": REFRESH_LOOP_DEAD,
        "quota_by_family": quota_health(now),
        "storage_errors": STORAGE_ERRORS,
        "ratelimits_available": True,
        "weekly": weekly,
        "api_key_sets": {name: route.status() | {"upstream": route.upstream} for name, route in API_KEY_SETS.items()},
        "api_key_providers": api_key_config.API_ORIGINS,
        "grantable_providers": sorted(api_key_config.known_providers(CFG)),
        "restart_available": restart_available(),
        "runway": runway_report(now),
        "usage_resets": usage_resets_view(now),
        "panel_pin_configured": PANEL_PIN is not None,
        "reset_reminders_enabled": reset_reminders_enabled(),
        "usage_resets_unsaved": USAGE_RESETS_UNSAVED,
        "reset_targets": reset_targets(),
        "providers": {name: p.status() | ({"billing": provider_billing_info(name, now)} if name in PROVIDER_BILLING else {})
                      for name, p in PROVIDERS.items()},
    }


@app.get("/rotate/quota-history")
async def rotate_quota_history(request: Request):
    if not panel_allowed(request):
        return JSONResponse({"error": "unknown device key"}, status_code=401)
    try:
        days = history_days(request)
    except ValueError:
        return JSONResponse(DAYS_REFUSED, status_code=400)
    now = time.time()
    snapshot = quota_history_snapshot(now)
    oldest = [QUOTA_ARCHIVE.oldest()] + [entry["points"][0][0] for series in snapshot.values() for entry in series]
    for series in snapshot.values():
        for entry in series:
            if entry["limit"] == "codex" and entry["minutes"] == WEEK_MINUTES:
                entry.update(codex_projection(entry["points"], now, WEEK_MINUTES))
    extra = {}
    if days and days > HISTORY_DAYS:  # the older part from the archive, for providers still configured
        older: dict = {}
        names = quota_histories()
        start, end = now - days * 86400, providers.history_cutoff(now)
        extra["archive_step"] = history_archive.step_for(end - start)
        for name, limit, minutes, point in await read_archived(QUOTA_ARCHIVE, start, end):
            if name in names:
                older.setdefault((name, limit, minutes), []).append(point)
        for (name, limit, minutes), points in older.items():
            series = snapshot.setdefault(name, [])
            entry = next((e for e in series if e["limit"] == limit and e["minutes"] == minutes), None)
            if entry is None:
                entry = {"limit": limit, "minutes": minutes, "points": []}
                series.append(entry)
                series.sort(key=lambda e: (e["limit"], e["minutes"]))
            first = entry["points"][0][0] if entry["points"] else now
            entry["points"] = [p for p in points if p[0] < first] + entry["points"]
            entry["archive_until"] = first
    if days:  # after the projection, which needs the whole window
        for series in snapshot.values():
            for entry in series:
                entry["points"] = since(entry["points"], now - days * 86400)
    return {"as_of": now, "providers": snapshot,
            "history_from": min((t for t in oldest if t is not None), default=None)} | extra


@app.get("/rotate/quota-rate")
async def rotate_quota_rate(request: Request):
    if not panel_allowed(request):
        return JSONResponse({"error": "unknown device key"}, status_code=401)
    return Response(QUOTA_RATE_REPORT, media_type="application/json")


@app.get("/rotate/ratelimits")
async def rotate_ratelimits(request: Request):
    if not panel_allowed(request):
        return JSONResponse({"error": "unknown device key"}, status_code=401)
    return {"latest_ratelimits": LATEST_RATELIMITS}


@app.post("/rotate/switch")
async def rotate_switch(request: Request):
    """Panel buttons: {"account": name} makes it active, {"auto": true} hands back to
    the strategy. A pick holds until the account crosses a switch threshold, runs out
    of quota or is disabled. An optional "family" ("default" or "fable") limits either
    to that route; without it both routes change."""
    if refusal := panel_write_refusal(request):
        return refusal
    try:
        body = json.loads(await bounded_body(request) or b"{}")
    except ValueError:
        body = None
    if not isinstance(body, dict):
        return JSONResponse({"error": "body must be a JSON object"}, status_code=400)
    only = body.get("family")
    if only is not None and only not in MODEL_FAMILIES:
        return JSONResponse({"error": "family must be one of " + ", ".join(MODEL_FAMILIES)}, status_code=400)
    families = (only,) if only else MODEL_FAMILIES
    async with state_lock:
        if body.get("auto"):
            for family in families:
                family_route(family)["manual_account"] = None
            project_default_route()
            save_state()
            return {"active_account": active_route_account("default"), "pinned": None}
        target = body.get("account")
        if not isinstance(target, str) or target not in ACCOUNTS:
            return JSONResponse({"error": "unknown account"}, status_code=404)
        if STATE["accounts"].get(target, {}).get("auth_failed"):
            return JSONResponse({"error": f"{target} token rejected"}, status_code=409)
        eligible = [family for family in families if usable(target, family)]
        if not eligible:
            return JSONResponse({"error": f"{target} is disabled or at a switch threshold"},
                                status_code=409)
        now = time.time()
        for family in eligible:
            route = family_route(family)
            if target != route["active_account"]:
                switch_route(family, target, "manual", now)
            route["manual_account"] = target
        project_default_route()
        save_state()
    return {"active_account": active_route_account("default"), "pinned": STATE.get("pinned")}


def same_origin_json(request: Request) -> bool:
    return (request.headers.get("content-type", "").split(";")[0].strip().lower() == "application/json"
            and request.headers.get("sec-fetch-site", "same-origin") == "same-origin")


# The panel PIN code gates every panel write. Unlocking issues a token for 5 minutes from
# entry, bound to who unlocked, in an HttpOnly cookie; tokens live in memory only.
UNLOCK_COOKIE = "claude_rotate_unlock"
UNLOCK_S = 300
PIN_MAX_FAILURES = 5  # wrong codes from one identity within PIN_WINDOW_S lock that identity out
PIN_MAX_FAILURES_ALL = 20  # wrong codes from all identities within PIN_WINDOW_S lock everyone out
PIN_WINDOW_S = PIN_LOCKOUT_S = 900
MAX_UNLOCKS = 64
UNLOCKS: dict[str, tuple[str, float]] = {}  # token -> (identity, expiry)


class PinThrottle:
    """Wrong panel PIN codes, kept in memory: a restart clears them and any lockout."""

    def __init__(self):
        self.failures: dict[str, deque] = {}  # identity -> times of its recent wrong codes
        self.recent: deque = deque()  # times of everyone's recent wrong codes
        self.locked: dict[str, float] = {}  # identity -> end of its lockout
        self.everyone_until = 0.0

    def locked_until(self, identity: str, now: float) -> float:
        until = max(self.everyone_until, self.locked.get(identity, 0))
        return until if until > now else 0

    def failed(self, identity: str, now: float) -> str | None:
        """Count a wrong code; returns the scope of a lockout it starts: the identity or "all"."""
        self.recent.append(now)
        self.failures.setdefault(identity, deque()).append(now)
        for times in (self.recent, *self.failures.values()):
            while times and times[0] <= now - PIN_WINDOW_S:
                times.popleft()
        for name in [name for name, times in self.failures.items() if not times]:
            del self.failures[name]
        for name, until in list(self.locked.items()):
            if until <= now:
                del self.locked[name]
        if len(self.recent) >= PIN_MAX_FAILURES_ALL:
            self.recent.clear()
            self.everyone_until = now + PIN_LOCKOUT_S
            return "all"
        if len(self.failures[identity]) >= PIN_MAX_FAILURES:
            del self.failures[identity]
            self.locked[identity] = now + PIN_LOCKOUT_S
            return identity
        return None

    def succeeded(self, identity: str) -> None:
        self.failures.pop(identity, None)


PIN_THROTTLE = PinThrottle()
PIN_LOCK = asyncio.Lock()  # one check at a time, so concurrent guesses cannot pass the limit
NO_PIN_MESSAGE = "Panel changes need a panel PIN code: run sudo claude-rotate-admin set-panel-pin."
LOCKED_MESSAGE = "Enter the panel PIN code to unlock changes for 5 minutes."


def panel_identity(request: Request) -> str | None:
    login = request.headers.get("tailscale-user-login") if PANEL_TAILNET else None
    if login:
        return "tailnet:" + login
    device = device_from_request(request)
    return "device:" + device if device is not None and granted(device, ANTHROPIC) else None


def unlocked(request: Request, now: float) -> bool:
    entry = UNLOCKS.get(request.cookies.get(UNLOCK_COOKIE, ""))
    identity = panel_identity(request)
    return entry is not None and identity is not None and entry[0] == identity and now < entry[1]


def panel_write_refusal(request: Request) -> JSONResponse | None:
    """None when a panel write may proceed: an allowed viewer, same-origin JSON and an unlock."""
    if not panel_allowed(request):
        return JSONResponse({"error": "unknown device key"}, status_code=401)
    # Serve adds the tailnet identity to any request, a cross-site form post included:
    # only same-origin JSON, which another page cannot send without a CORS preflight.
    if not same_origin_json(request):
        return JSONResponse({"error": "send same-origin JSON"}, status_code=403)
    if PANEL_PIN is None:
        return JSONResponse({"error": NO_PIN_MESSAGE, "reason": "no_pin"}, status_code=403)
    if not unlocked(request, time.time()):
        return JSONResponse({"error": LOCKED_MESSAGE, "reason": "locked"}, status_code=401)
    return None


def audit_admin(rec: dict) -> None:
    """An administrative action in the audit log; the usage figures skip records with "admin"."""
    try:
        _write_audit(rec)
    except (OSError, ValueError) as exc:
        storage_error("audit_write", exc)


def request_over_https(request: Request) -> bool:
    forwarded = request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
    return request.url.scheme == "https" or forwarded == "https"


async def json_object(request: Request) -> dict | None:
    try:
        body = json.loads(await bounded_body(request, 64 * 1024))
    except (ValueError, RecursionError, HTTPException):
        return None
    return body if isinstance(body, dict) else None


@app.post("/rotate/unlock")
async def rotate_unlock(request: Request):
    """{"pin": CODE} unlocks the panel's writes for 5 minutes from now."""
    if not panel_allowed(request):
        return JSONResponse({"error": "unknown device key"}, status_code=401)
    if not same_origin_json(request):
        return JSONResponse({"error": "send same-origin JSON"}, status_code=403)
    if PANEL_PIN is None:
        return JSONResponse({"error": NO_PIN_MESSAGE, "reason": "no_pin"}, status_code=403)
    body = await json_object(request)
    pin = body.get("pin") if body else None
    if not isinstance(pin, str) or len(pin) > 128:
        return JSONResponse({"error": "send {\"pin\": \"...\"}"}, status_code=400)
    identity = panel_identity(request)
    async with PIN_LOCK:
        now = time.time()
        if until := PIN_THROTTLE.locked_until(identity, now):
            return pin_throttled(until, now)
        matches = await asyncio.to_thread(panel_pin_matches, pin, PANEL_PIN)
        now = time.time()
        if not matches:
            scope = PIN_THROTTLE.failed(identity, now)
            audit_admin({"admin": "panel_unlock_failed", "identity": identity})
            if scope is None:
                return JSONResponse({"error": "wrong PIN code", "reason": "wrong_pin"}, status_code=401)
            reason = (f"{PIN_MAX_FAILURES_ALL} wrong panel PIN codes in {PIN_WINDOW_S // 60} min" if scope == "all"
                      else f"{PIN_MAX_FAILURES} wrong panel PIN codes from {identity}")
            print(f"warning: {reason}; unlocking refused for {'everyone' if scope == 'all' else 'it'} "
                  f"for {PIN_LOCKOUT_S // 60} min", file=sys.stderr)
            audit_admin({"admin": "panel_pin_locked", "identity": identity, "scope": scope,
                         "until": now + PIN_LOCKOUT_S})
            STATE["events"].append({"ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "type": "panel_pin_locked",
                                    "reason": reason, "until": now + PIN_LOCKOUT_S})
            STATE["events"] = STATE["events"][-200:]
            save_state()
            return pin_throttled(now + PIN_LOCKOUT_S, now)
        PIN_THROTTLE.succeeded(identity)
        for token in [t for t, (_, until) in UNLOCKS.items() if until <= now]:
            del UNLOCKS[token]
        while len(UNLOCKS) >= MAX_UNLOCKS:
            del UNLOCKS[min(UNLOCKS, key=lambda t: UNLOCKS[t][1])]
        token = secrets.token_urlsafe(32)
        UNLOCKS[token] = (identity, now + UNLOCK_S)
    audit_admin({"admin": "panel_unlocked", "identity": identity})
    response = JSONResponse({"unlocked_until": now + UNLOCK_S})
    response.set_cookie(UNLOCK_COOKIE, token, max_age=UNLOCK_S, path="/rotate", secure=request_over_https(request),
                        httponly=True, samesite="strict")
    return response


RESET_FIELDS = {"target", "type", "expires_at", "note"}
RESET_MAX_AHEAD_S = 366 * 86400
# What applying a reset of each type refills: the claim readings and family blocks it clears.
RESET_CLEARS = {"5h": (("5h",), ()), "weekly": (("7d",), MODEL_FAMILIES), "fable": (("7d_oi",), ("fable",))}
_RESET_TASKS: set = set()


def reset_refusal(error: str, status: int = 400, reason: str | None = None) -> JSONResponse:
    return JSONResponse({"error": error} | ({"reason": reason} if reason else {}), status_code=status)


def reset_saved(result: dict, saved: bool) -> dict | JSONResponse:
    """The answer to a reset write, from this request's save: 500 when it did not save."""
    if saved:
        return result
    why = ("usage_resets.json could not be read at startup and is not overwritten" if USAGE_RESETS_BLOCKED
           else "writing usage_resets.json failed, check the data disk")
    return JSONResponse(result | {"error": f"Recorded in memory, not saved: {why}; lost if the gateway restarts.",
                                  "reason": "storage", "storage_error": why}, status_code=500)


@app.post("/rotate/resets")
async def rotate_add_reset(request: Request):
    """Record a usage reset: {"target", "type", "expires_at" (Unix seconds), optional "note"}."""
    if refusal := panel_write_refusal(request):
        return refusal
    body = await json_object(request)
    if body is None or set(body) - RESET_FIELDS:
        return reset_refusal("send target, type, expires_at and an optional note")
    now = time.time()
    kind = reset_targets().get(body.get("target")) if isinstance(body.get("target"), str) else None
    if kind is None:
        return reset_refusal("target must be a Claude account or an openai-siwc provider")
    if body.get("type") not in RESET_TYPES or (kind != "claude" and body["type"] == "fable"):
        return reset_refusal("type must be 5h or weekly, or fable for a Claude account")
    expires = body.get("expires_at")
    if not providers.number(expires) or isinstance(expires, bool) or not now < expires <= now + RESET_MAX_AHEAD_S:
        return reset_refusal("expires_at must be a time in the coming year, in Unix seconds")
    note = body.get("note")
    note = note.strip() or None if isinstance(note, str) else note
    if note is not None and (not isinstance(note, str) or len(note) > RESET_NOTE_MAX or not note.isprintable()):
        return reset_refusal(f"note must be printable text of at most {RESET_NOTE_MAX} characters")
    sweep_usage_resets(now)
    if len(USAGE_RESETS) >= MAX_USAGE_RESETS:
        return reset_refusal("too many usage resets recorded; delete some first", 409)
    rec = {"id": secrets.token_hex(6), "target": body["target"], "kind": kind, "type": body["type"],
           "expires_at": expires, "note": note, "created_at": now, "status": "pending", "applied_at": None,
           "reminders_sent": []}
    USAGE_RESETS[rec["id"]] = rec
    saved = save_usage_resets()
    audit_admin({"admin": "usage_reset_added", "identity": panel_identity(request), "reset_id": rec["id"],
                 "target": rec["target"], "type": rec["type"], "expires_at": expires})
    return reset_saved({"reset": reset_view(rec, now), "reset_reminders_enabled": reset_reminders_enabled()}, saved)


async def confirmed_reset(request: Request) -> tuple[dict | None, JSONResponse | None]:
    """The record a confirmed applied or delete action names."""
    if refusal := panel_write_refusal(request):
        return None, refusal
    body = await json_object(request)
    if body is None or not isinstance(body.get("id"), str) or set(body) - {"id", "confirm"}:
        return None, reset_refusal("send {\"id\": ..., \"confirm\": true}")
    if body.get("confirm") is not True:
        return None, reset_refusal("confirm the action with \"confirm\": true", reason="confirm")
    rec = USAGE_RESETS.get(body["id"])
    return (rec, None) if rec else (None, reset_refusal("no such usage reset", 404))


@app.post("/rotate/resets/applied")
async def rotate_reset_applied(request: Request):
    """Mark a reset applied, then re-read the account so routing sees the refilled quota."""
    rec, refusal = await confirmed_reset(request)
    if refusal:
        return refusal
    if rec["status"] == "applied":
        return reset_refusal("this usage reset is already marked applied", 409)
    now = time.time()
    rec.update(status="applied", applied_at=now)
    saved = save_usage_resets()
    refresh = await refresh_after_reset(rec)
    audit_admin({"admin": "usage_reset_applied", "identity": panel_identity(request), "reset_id": rec["id"],
                 "target": rec["target"], "type": rec["type"], "refresh": refresh})
    return reset_saved({"reset": reset_view(rec, now), "refresh": refresh}, saved)


@app.post("/rotate/resets/delete")
async def rotate_reset_delete(request: Request):
    rec, refusal = await confirmed_reset(request)
    if refusal:
        return refusal
    USAGE_RESETS.pop(rec["id"], None)
    saved = save_usage_resets()
    audit_admin({"admin": "usage_reset_deleted", "identity": panel_identity(request), "reset_id": rec["id"],
                 "target": rec["target"], "type": rec["type"], "status": rec["status"]})
    return reset_saved({"deleted": rec["id"]}, saved)


def clear_reset_quota(name: str, reset_type: str) -> None:
    """Forget what an applied reset refilled. Idle probes use Haiku and report no 7d_oi,
    and routing sends no Fable request to a blocked account, so without this a Fable block
    would last until the old reset. If the reset was not really applied, the next request
    gets a 429 and the block comes back."""
    info = STATE["accounts"].setdefault(name, {})
    claims, families = RESET_CLEARS[reset_type]
    info["claims"] = account_claims(info)
    for claim in claims:
        info["claims"].pop(claim, None)
    for family in families:
        # A weekly reset need not refill Fable. A Fable block from the 7d_oi claim (a full
        # reading, or a block held until the claim's reset: only those carry "quota") stays
        # until a fable reset is marked applied.
        block = info.get("blocks_by_family", {}).get(family, {})
        if family == "fable" and reset_type != "fable" and (
                claim_block_until(info["claims"].get("7d_oi", {})) or block.get("quota") is True):
            continue
        info.get("blocks_by_family", {}).pop(family, None)
    sync_legacy_claims(info)


def start_reset_task(coro) -> None:
    def done(task: asyncio.Task) -> None:
        _RESET_TASKS.discard(task)
        if not task.cancelled() and (exc := task.exception()):
            print(f"warning: refresh after a usage reset failed ({type(exc).__name__})", file=sys.stderr)

    task = asyncio.create_task(coro)
    _RESET_TASKS.add(task)
    task.add_done_callback(done)


async def refresh_after_reset(rec: dict) -> str:
    """Re-read the target now; returns what was started."""
    if rec["kind"] == "claude":
        if rec["target"] not in ACCOUNTS:
            return "account_gone"
        async with state_lock:
            clear_reset_quota(rec["target"], rec["type"])
            save_state()
        start_reset_task(probe_account(rec["target"]))
        return "probe"
    provider = PROVIDERS.get(rec["target"])
    if getattr(provider, "kind", None) != "openai-siwc":
        return "provider_gone"
    if not getattr(provider, "images", True):
        return "no_usage_query"
    start_reset_task(provider.refresh_usage())
    return "usage_query"


def pin_throttled(until: float, now: float) -> JSONResponse:
    minutes = max(1, round((until - now) / 60))
    return JSONResponse({"error": f"Too many wrong PIN codes; try again in {minutes} min.", "reason": "throttled"},
                        status_code=429)


@app.post("/rotate/device-pin")
async def rotate_device_pin(request: Request):
    """Set account_pin (null means Auto) or use_config for one device until restart."""
    if refusal := panel_write_refusal(request):
        return refusal
    try:
        body = json.loads(await bounded_body(request))
    except (ValueError, RecursionError):
        body = None
    if not isinstance(body, dict) or not isinstance(body.get("device"), str):
        return JSONResponse({"error": "device and pin action are required"}, status_code=400)
    name = body["device"]
    use_config = set(body) == {"device", "use_config"} and body["use_config"] is True
    if not use_config and (set(body) != {"device", "account_pin"}
                           or (body["account_pin"] is not None
                               and not valid_account_pin(body["account_pin"], CFG["configured_accounts"]))):
        return JSONResponse({"error": "send a valid account_pin, null for Auto, or use_config"},
                            status_code=400)
    async with state_lock:
        if name not in CFG["devices"]:
            return JSONResponse({"error": "unknown device"}, status_code=404)
        if not granted(name, ANTHROPIC):
            return JSONResponse({"error": "device needs the anthropic grant"}, status_code=403)
        if api_key_pin(name, ANTHROPIC):
            return JSONResponse({"error": "device uses an Anthropic API key set"}, status_code=409)
        if use_config:
            DEVICE_PIN_OVERRIDES.pop(name, None)
        else:
            DEVICE_PIN_OVERRIDES[name] = body["account_pin"]
        pin, source = device_pin(name)
    return {"device": name, "account_pin": pin, "source": source}


# Live device and API key administration: one read-modify-write of access.json at a time.
ACCESS_LOCK = asyncio.Lock()
ACCESS_AUDIT_FIELDS = ("device", "providers", "account_pin", "api_key_pins", "set", "api_key", "replacing",
                       "provider", "upstream", "position", "set_created", "set_removed", "removed_placeholders")


def stored_access() -> dict:
    """access.json, or before the first change the configuration's entries the gateway runs on."""
    if ACCESS_PATH.exists():
        return api_key_config.parse_access(ACCESS_PATH.read_text())
    return copy.deepcopy(CFG["access_doc"])


def checked_access(doc: dict, keys_dir: Path) -> dict:
    """The tables of an access document, as load_config builds them; raises ConfigError."""
    cfg = {"providers": CFG.get("providers", {}), "accounts": CFG["account_entries"], "api_keys_dir": keys_dir,
           **copy.deepcopy({field: doc[field] for field in api_key_config.ACCESS_FIELDS})}
    check_access(cfg, CFG["configured_accounts"])
    check_device_grants([*PROVIDERS, *(spec["provider"] for spec in cfg["api_key_sets"].values())], cfg)
    return cfg


def access_tables(doc: dict, keys_dir: Path) -> tuple[dict, dict]:
    """Validated tables of an access document, built without touching the running ones."""
    cfg = checked_access(doc, keys_dir)
    try:
        sets = load_api_key_sets(cfg)
    except SystemExit as exc:
        raise api_key_config.ConfigError(str(exc)) from None
    check_device_grants([*PROVIDERS, *(route.name for route in sets.values())], cfg)
    unused = []
    for name, route in sets.items():
        old = API_KEY_SETS.get(name)
        if old is not None and (old.name, old.upstream, old.keys) == (route.name, route.upstream, route.keys):
            sets[name] = old  # keeps its rejected keys and its connections
            unused.append(route.client)
    # shortcut: a replaced set's own client is left to the garbage collector, since a stream may
    # still use it for longer than any grace period; close it after streams end if sets churn.
    return cfg, sets, unused


def use_access(cfg: dict, sets: dict, unused=()) -> None:
    global DEVICE_BY_KEY, DEVICE_GRANTS, API_KEY_SETS, API_KEY_PREFIXES
    for field in ("devices", "device_grants", "account_pins", "api_key_pins", "shared_api_keys", "access_doc",
                  "api_key_sets", "api_keys_dir"):
        CFG[field] = cfg[field]
    CFG["access_migrated"] = True
    DEVICE_BY_KEY = {v: k for k, v in CFG["devices"].items()}
    DEVICE_GRANTS = {d: frozenset(n) for d, n in CFG["device_grants"].items()}
    API_KEY_SETS = sets
    API_KEY_PREFIXES = {p.name for p in sets.values()} - {ANTHROPIC}
    for device in [d for d in DEVICE_PIN_OVERRIDES
                   if d not in CFG["devices"] or not granted(d, ANTHROPIC) or api_key_pin(d, ANTHROPIC)]:
        del DEVICE_PIN_OVERRIDES[device]


def lockout_refusal(request: Request, devices: dict) -> JSONResponse | None:
    """The panel keeps a way back in: it never takes the Claude grant from the device it runs as,
    nor from the last device that has it. Root's claude-rotate-admin can."""
    admins = {name for name, entry in devices.items() if ANTHROPIC in (api_key_config.device_providers(entry) or ())}
    me = device_from_request(request)
    if me is not None and me not in admins:
        return access_refusal(f"the panel cannot revoke the key or Claude grant of '{me}', the device it runs as; "
                              "use another device or claude-rotate-admin on the host", 409, "own_device")
    if not admins:
        return access_refusal("that would leave no device with the anthropic grant, and no way into the panel; "
                              "use claude-rotate-admin on the host", 409, "last_admin")
    return None


def access_refusal(error: str, status: int = 400, reason: str | None = None) -> JSONResponse:
    return JSONResponse({"error": error} | ({"reason": reason} if reason else {}), status_code=status)


@app.post("/rotate/access")
async def rotate_access(request: Request):
    """Add or revoke devices, change their grants and pins, add or remove API keys:
    {"action": ..., fields}, see api_key_config.ACTIONS. Applies at once and is stored in
    access.json; destructive actions need "confirm": true. Only a new device's key is ever
    sent back, once."""
    if refusal := panel_write_refusal(request):
        return refusal
    body = await json_object(request)
    if body is None:
        return access_refusal("body must be a JSON object")
    confirm, secret = body.pop("confirm", None), body.pop("secret", None)
    action = body.get("action")
    if not isinstance(action, str) or action not in api_key_config.ACTIONS:
        return access_refusal(f"action must be one of: {', '.join(api_key_config.ACTIONS)}")
    if (secret is None) != (action != "add_api_key") or (secret is not None and not api_key_config.valid_secret(secret)):
        return access_refusal("add_api_key needs a secret of printable ASCII without spaces, at most 8192 bytes; "
                              "no other action takes one")
    if action in api_key_config.DESTRUCTIVE and confirm is not True:
        return access_refusal("confirm the action with \"confirm\": true", reason="confirm")
    keys_dir = STATE_PATH.parent / api_key_config.KEYS_DIR_NAME
    async with ACCESS_LOCK:
        tables = None
        try:
            cfg = stored_access()
            cfg = {"providers": CFG.get("providers", {}), "accounts": CFG["account_entries"],
                   "public_url": CFG.get("public_url"), **cfg}
            result = api_key_config.apply(cfg, body)
            if result.get("replacing") and confirm is not True:
                return access_refusal(f"API key '{result['api_key']}' exists; confirm replacing its secret "
                                      "with \"confirm\": true", reason="confirm")
            if not result["changed"]:
                return {"message": result["message"], "changed": False}
            if action in ("remove_device", "ungrant") and (refusal := lockout_refusal(request, cfg["devices"])):
                return refusal
            doc = api_key_config.access_doc(cfg)
            checked_access(doc, keys_dir)
            if not keys_dir.is_dir():
                keys_dir.mkdir(mode=0o700)
            if not ACCESS_PATH.exists():
                # First change: the secrets the gateway loaded from the config directory move here.
                for route in API_KEY_SETS.values():
                    for name, key in route.keys.items():
                        if key is not None:
                            providers.write_private(keys_dir / api_key_config.token_name(name), key, backup=False)
            if secret is not None:
                providers.write_private(keys_dir / api_key_config.token_name(result["api_key"]), secret, backup=False)
            tables = access_tables(doc, keys_dir)
            if action == "remove_api_key":  # first, so a failure below leaves it listed and the removal can rerun
                (keys_dir / api_key_config.token_name(result["api_key"])).unlink(missing_ok=True)
            providers.write_private(ACCESS_PATH, api_key_config.access_text(doc), backup=False)
        except ValueError as exc:
            return access_refusal(str(exc))
        except OSError as exc:
            for unused in (tables or ((), (), ()))[2]:  # built for the comparison, never used
                await unused.aclose()
            storage_error("access_write", exc)
            return access_refusal(f"writing {ACCESS_PATH.name} failed ({type(exc).__name__}): the gateway still runs "
                                  "on the previous devices and keys, but a new or replaced API key secret may already "
                                  "be on disk and a removed one already deleted; check the data disk and send the "
                                  "change again", 500, "storage")
        use_access(*tables)
        for unused in tables[2]:  # built for the comparison, never used
            await unused.aclose()
    audit_admin({"admin": "access_" + action, "identity": panel_identity(request)}
                | {field: result[field] for field in ACCESS_AUDIT_FIELDS if field in result})
    answer = {field: result[field] for field in ("message", "changed", *ACCESS_AUDIT_FIELDS, "keys") if field in result}
    if action == "add_device":
        answer |= {"key": result["key"], "lines": api_key_config.device_lines(cfg, result["device"], result["key"],
                                                                              result["providers"])}
    return answer


LAUNCHD_LABEL = "com.example.claude-rotate"  # deploy/com.example.claude-rotate.plist, KeepAlive true


def restart_available() -> bool:
    """Only under a supervisor that starts the process again: deploy/systemd_runner.py says so, or
    launchd runs our plist. INVOCATION_ID and XPC_SERVICE_NAME alone are set in ordinary shells too."""
    return (os.environ.get("CLAUDE_ROTATE_SUPERVISOR") == "systemd"
            or os.environ.get("XPC_SERVICE_NAME") == LAUNCHD_LABEL)


def request_shutdown() -> None:
    """uvicorn's own SIGTERM handling: lifespan shutdown flushes state, then the process exits."""
    os.kill(os.getpid(), signal.SIGTERM)


@app.post("/rotate/restart")
async def rotate_restart(request: Request):
    """{"confirm": true}: answer, then shut down cleanly; systemd (Restart=always) starts it again."""
    if refusal := panel_write_refusal(request):
        return refusal
    body = await json_object(request)
    if not restart_available():
        return access_refusal("no service manager would start the gateway again; restart it where it runs",
                              409, "no_supervisor")
    if body != {"confirm": True}:
        return access_refusal("confirm the restart with {\"confirm\": true}", reason="confirm")
    audit_admin({"admin": "restart", "identity": panel_identity(request)})
    print(f"restart requested from the panel by {panel_identity(request)}", file=sys.stderr)
    return JSONResponse({"restarting": True}, background=BackgroundTask(request_shutdown))


def panel_allowed(request: Request) -> bool:
    # Tailscale Serve sets Tailscale-User-Login for tailnet users and strips client
    # copies, but the header is trusted from any loopback client (an SSH tunnel or cloudflared
    # passes a client-sent one through): panel_tailnet is safe only with Serve alone in front (CR-028).
    # The panel runs the Claude accounts, so a key needs that grant to open it.
    device = device_from_request(request)
    return ((PANEL_TAILNET and bool(request.headers.get("tailscale-user-login")))
            or (device is not None and granted(device, ANTHROPIC)))


def device_from_request(request: Request) -> str | None:
    auth = request.headers.get("authorization", "")
    key = auth[7:] if auth.lower().startswith("bearer ") else request.headers.get("x-api-key", "")
    if not key:
        key = request.query_params.get("key", "")
    if not key:
        return None
    return DEVICE_BY_KEY.get(key)


def shed_audit(scope, size: int | None) -> None:
    """Audit a request refused for memory pressure, when its device is known."""
    device = device_from_request(Request(scope))
    if device is None:
        return
    path = scope["path"]
    rec = {"device": device, "path": path, "method": scope["method"], "status": 503,
           "refused": "memory pressure", "request_bytes": size}
    segment = path.lstrip("/").partition("/")[0]
    if segment in PREFIXES and segment not in API_KEY_PREFIXES:
        rec["provider"] = PREFIXES[segment].name
    audit(rec)


# Seconds an upload holding a share of the large-body budget may send nothing.
BODY_IDLE_S = 30


async def bounded_body(request: Request, limit: int | None = None, idle: float | None = None) -> bytes:
    """Bound actual bytes, including bodies without a Content-Length header; a declared
    length over the limit is refused unread. With `idle`, a body that sends nothing for
    that long gets 408."""
    body, limit = bytearray(), limit or MAX_REQUEST_BYTES
    declared = declared_body(request.scope)
    if declared is not None and declared > limit:
        raise HTTPException(status_code=413, detail="request body too large")
    chunks = request.stream().__aiter__()
    while True:
        try:
            chunk = await (asyncio.wait_for(anext(chunks), idle) if idle else anext(chunks))
        except StopAsyncIteration:
            break
        except asyncio.TimeoutError:
            raise HTTPException(status_code=408, detail="request body stalled") from None
        if len(body) + len(chunk) > limit:
            raise HTTPException(status_code=413, detail="request body too large")
        body.extend(chunk)
    return bytes(body)


async def bounded_response(upstream: httpx.Response, limit: int | None = None) -> bytes:
    """Limit buffered upstream responses; streaming responses stay streaming."""
    body, limit = bytearray(), limit or MAX_RESPONSE_BYTES
    try:
        async for chunk in upstream.aiter_bytes(chunk_size=65536):
            if len(body) + len(chunk) > limit:
                raise HTTPException(status_code=502, detail="upstream response too large")
            body.extend(chunk)
    finally:
        await upstream.aclose()
    return bytes(body)


class JsonNumber:
    """A number token already validated by the JSON decoder."""

    __slots__ = ("text",)

    def __init__(self, text: str):
        self.text = text


def model_json_int(value: str):
    try:
        return int(value)
    except ValueError:
        return JsonNumber(value)


def invalid_json_constant(value: str):
    raise ValueError(f"invalid JSON constant {value}")


def load_model_json(body: bytes):
    # Match the JSON grammar, but keep numbers that cannot round-trip through float or int.
    return json.loads(body, parse_float=JsonNumber, parse_int=model_json_int,
                      parse_constant=invalid_json_constant)


def model_json_chunks(value, quote_string):
    if isinstance(value, dict):
        yield "{"
        for i, (key, item) in enumerate(value.items()):
            if i:
                yield ","
            yield quote_string(key)
            yield ":"
            yield from model_json_chunks(item, quote_string)
        yield "}"
    elif isinstance(value, list):
        yield "["
        for i, item in enumerate(value):
            if i:
                yield ","
            yield from model_json_chunks(item, quote_string)
        yield "]"
    elif isinstance(value, JsonNumber):
        yield value.text
    elif isinstance(value, str):
        yield quote_string(value)
    else:
        yield json.dumps(value, allow_nan=False)


def encode_model_json(data: dict, *, ensure_ascii: bool, limit: int | None = None) -> bytes:
    body = bytearray()
    quote_string = json.encoder.encode_basestring_ascii if ensure_ascii else json.encoder.encode_basestring
    for chunk in model_json_chunks(data, quote_string):
        encoded = chunk.encode("utf-8", "backslashreplace")
        if limit is not None and len(body) + len(encoded) > limit:
            raise HTTPException(status_code=502, detail="rewritten model catalog is too large")
        body.extend(encoded)
    return bytes(body)


async def buffered_search(request: Request, upstream: httpx.Response) -> bytes:
    async def wait_for_disconnect():
        # The request body was consumed before forwarding.
        while (await request.receive())["type"] != "http.disconnect":
            pass

    read = asyncio.create_task(bounded_response(upstream, min(MAX_RESPONSE_BYTES, MAX_SEARCH_RESPONSE_BYTES)))
    disconnected = asyncio.create_task(wait_for_disconnect())
    try:
        await asyncio.wait((read, disconnected), return_when=asyncio.FIRST_COMPLETED)
        if disconnected.done():
            disconnected.result()
            raise HTTPException(status_code=499, detail="client disconnected")
        return read.result()
    finally:
        read.cancel()
        disconnected.cancel()
        await asyncio.gather(read, disconnected, return_exceptions=True)
        await upstream.aclose()


def load_prices() -> dict:
    return pricing.load_prices(CFG.get("prices_per_mtok", {}))


PRICES = load_prices()
QUOTA_RATE_PENDING = b'{"status":"computing","computed_at":null,"summary":[],"fits":[],"source_errors":{}}'
QUOTA_RATE_REPORT = QUOTA_RATE_PENDING


QUOTA_CACHE_PATH = STATE_PATH.with_name(quota_rate.CACHE_NAME)
QUOTA_CACHE = None  # (sources, quota_rate.QuotaCache, saved at), used by the quota-rate worker thread only
QUOTA_CACHE_SAVE_S = 3600  # a restart then reads at most an hour of audit again
QUOTA_QUICK = None  # (sources, cache of the last 15 days) while the whole cache is still to be built
QUOTA_QUICK_DAYS = 15


def compute_quota_rate(stop):
    """The panel's quota-rate report. The stretch cache is loaded from QUOTA_CACHE_PATH on the first run,
    extended with what was written since, saved after a build and then hourly, and reported over 14
    days. When it is missing or out of date, a run builds the last 15 days and reports them, and the
    next run, started at once, builds the whole cache. Reading is paced (rests about as long as it
    works) so a build of months of audit leaves the event loop the GIL half the time."""
    global QUOTA_CACHE, QUOTA_QUICK
    accounts = {account["name"] for account in CFG["accounts"]}
    provider_names = set(quota_histories())
    now = time.time()
    sources = quota_rate.Sources(AUDIT_PATH, HISTORY_PATH, QUOTA_HISTORY_PATH, ARCHIVE_DIR)
    known, cache, saved_at = QUOTA_CACHE or (None, None, None)
    QUOTA_CACHE = None  # until this update completes: one stopped part way is not reused
    pace = quota_rate.pacer(stop)
    key = quota_rate.fingerprint(accounts, provider_names, PRICES)
    if cache is None or known != sources:
        cache = quota_rate.load_cache(QUOTA_CACHE_PATH, accounts, provider_names, PRICES, key=key)
        saved_at = cache and cache.updated_at
    rebuilt = False
    if cache is not None and cache.fingerprint == key:
        try:
            cache.extend(sources, now, stop, pace=pace)
        except quota_rate.CacheStale:
            cache = None
    else:
        cache = None
    quick = QUOTA_QUICK
    QUOTA_QUICK = None
    if cache is None and (quick is None or quick[0] != sources or quick[1].fingerprint != key):
        cache = quota_rate.build(sources, accounts, provider_names, PRICES, now, horizon=now - QUOTA_QUICK_DAYS * 86400,
                                 stop=stop, key=key, pace=pace)
        QUOTA_QUICK = sources, cache
        return quota_rate_payload(cache, now, stop) + (None,)
    if cache is None:
        cache = quota_rate.build(sources, accounts, provider_names, PRICES, now, stop=stop, key=key, pace=pace)
        rebuilt = True
    write_error = None
    if not cache.incomplete and (rebuilt or saved_at is None or not now - QUOTA_CACHE_SAVE_S < saved_at <= now):
        try:
            providers.write_private(QUOTA_CACHE_PATH, cache.dumps(), backup=False)
            saved_at = now
        except OSError as exc:
            write_error = exc
    if not cache.incomplete:  # one built without the audit is reported, then built again next run
        QUOTA_CACHE = sources, cache, saved_at
    return quota_rate_payload(cache, now, stop) + (write_error,)


def quota_rate_payload(cache, now, stop):
    """(the panel's JSON, source errors) for a 14-day report of `cache`."""
    plans, timelines, _ = pricing.load_billing(CFG.get("plans"), CFG["accounts"], providers=CFG.get("providers"))
    report = cache.report(now, billing=(plans, timelines), stop=stop)
    fits = [dict(row["fable_fit"], account=row["name"]) for row in report["series"]
            if row.get("fable_fit", {}).get("fable_usd_per_percent") is not None]
    source_errors = report["source_errors"]
    payload = {"status": "ready", "computed_at": time.time(), "summary": report["summary"],
               "fits": fits, "source_errors": source_errors}
    return json.dumps(payload, allow_nan=False).encode(), source_errors


def finish_quota_rate(stop, result, error):
    global QUOTA_RATE_REPORT
    if stop.is_set():
        return
    if error is not None:
        storage_error("quota_rate", error)
        if QUOTA_RATE_REPORT == QUOTA_RATE_PENDING:
            QUOTA_RATE_REPORT = json.dumps({
                "status": "ready", "computed_at": time.time(), "summary": [], "fits": [],
                "source_errors": {"quota-rate": ["Quota report could not be computed"]},
            }).encode()
        return
    QUOTA_RATE_REPORT, source_errors, write_error = result
    for source, errors in source_errors.items():
        storage_error("quota_rate_" + source, ValueError("; ".join(errors)))
    if write_error is not None:
        storage_error("quota_rate_cache", write_error)


def quota_rate_worker(loop, stop, start_delay, interval):
    stop.wait(start_delay)
    while not stop.is_set() and not ROLLUP_IDLE.wait(1):
        pass  # a rollup rebuild reads the same audit files: one long read at a time
    while not stop.is_set():
        result = error = None
        try:
            result = compute_quota_rate(stop)
        except quota_rate.ScanStopped:
            return
        except Exception as exc:
            error = exc.with_traceback(None)
        if stop.is_set():
            return
        try:
            loop.call_soon_threadsafe(finish_quota_rate, stop, result, error)
        except RuntimeError:
            if stop.is_set():
                return
            raise
        stop.wait(1 if QUOTA_QUICK is not None else interval)  # after the 15-day report, the whole build


def start_quota_rate_worker(start_delay=2, interval=600):
    stop = threading.Event()
    threading.Thread(target=quota_rate_worker, args=(asyncio.get_running_loop(), stop, start_delay, interval),
                     name="quota-rate", daemon=True).start()
    return stop


def price_for(model: str | None, default=DEFAULT_PRICE) -> list[float] | None:
    return pricing.price_for(model, PRICES, default)


def api_cost(model: str | None, usage: dict, provider=None) -> float:
    return pricing.api_cost(model, usage, provider, prices=PRICES)


# Incremental, bounded tail of the current audit file. Counts become partial
# after rotation or either retention limit; the API/panel explicitly says so.
_AUDIT_CACHE: dict = {"offset": 0, "records": deque(), "sig": b""}


def _tail_audit() -> None:
    import datetime as dt

    cache = _AUDIT_CACHE
    cache.setdefault("bytes", 0)
    cache.setdefault("limited_until", 0)
    now = time.time()
    if not AUDIT_PATH.exists():
        if cache["offset"]:
            cache["limited_until"] = now + 86400
        cache["offset"] = 0
        cache["sig"] = b""
        cache["bytes"] = 0
        cache["identity"] = None
        cache["records"].clear()
        return
    day_ago = now - 86400
    with AUDIT_PATH.open("rb") as f:
        stat = os.fstat(f.fileno())
        size = stat.st_size
        identity = (stat.st_dev, stat.st_ino)
        head = f.read(64)
        # A shrunken file, or changed leading bytes, means audit.jsonl was
        # rotated or rewritten out from under us — the cached window no
        # longer describes this file, so rebuild from the top. (Size alone
        # can't catch truncate-and-rewrite-bigger; the head fingerprint can.)
        if (cache.get("identity", identity) != identity
                or size < cache["offset"] or not head.startswith(cache["sig"])):
            cache["limited_until"] = now + 86400
            cache["offset"] = 0
            cache["bytes"] = 0
            cache["records"].clear()
        cache["identity"] = identity
        cache["sig"] = head
        # After restart, recent rotated files mean the current log is not the
        # whole 24h history. Retained archives remain available for offline use.
        rotated = latest_audit_rotation()
        if rotated is not None:
            cache["limited_until"] = max(cache["limited_until"], rotated + 86400)
        if size == cache["offset"]:
            return
        if size - cache["offset"] > AUDIT_CACHE_BYTES:
            cache["offset"] = size - AUDIT_CACHE_BYTES
            cache["limited_until"] = now + 86400
            cache["bytes"] = 0
            cache["records"].clear()
            f.seek(cache["offset"] - 1)
            # Skip a first fragment without reading an unbounded long line.
            begins_mid_line = f.read(1) != b"\n"
        else:
            begins_mid_line = False
        f.seek(cache["offset"])
        chunk = f.read(min(AUDIT_CACHE_BYTES, size - cache["offset"]))
    if begins_mid_line:
        start = chunk.find(b"\n") + 1
        if not start:
            # The tail is one oversized fragment; consume it without caching.
            cache["offset"] += len(chunk)
            return
        cache["offset"] += start
        chunk = chunk[start:]
    # Consume complete lines only; a trailing partial line (an append in
    # flight from a writer outside this process) is left for the next call.
    end = chunk.rfind(b"\n") + 1
    cache["offset"] += end
    for line in chunk[:end].splitlines():
        try:
            rec = json.loads(line)
        except (json.JSONDecodeError, UnicodeDecodeError):
            cache["limited_until"] = now + 86400
            continue
        if not isinstance(rec, dict):
            cache["limited_until"] = now + 86400
            continue
        try:
            rec["_ts"] = dt.datetime.strptime(
                rec.get("ts", ""), "%Y-%m-%dT%H:%M:%S%z").timestamp()
        except (ValueError, TypeError):
            cache["limited_until"] = now + 86400
            continue
        if rec["_ts"] >= day_ago:
            rec["_bytes"] = len(line) + 1
            cache["records"].append(rec)
            cache["bytes"] += rec["_bytes"]
            while (len(cache["records"]) > AUDIT_CACHE_RECORDS
                   or cache["bytes"] > AUDIT_CACHE_BYTES):
                removed = cache["records"].popleft()
                cache["bytes"] -= removed["_bytes"]
                cache["limited_until"] = max(cache["limited_until"],
                                             removed["_ts"] + 86400)


BUMP_FIELDS = (("input_tokens", "input_tokens"), ("output_tokens", "output_tokens"),
               ("cache_read", "cache_read_input_tokens"), ("cache_write", "cache_creation_input_tokens"))


def bump(bucket, key, usage, cost):
    b = bucket.setdefault(key, {"requests": 0, "input_tokens": 0, "output_tokens": 0,
                                "cache_read": 0, "cache_write": 0, "cost_usd": 0.0})
    b["requests"] += 1
    for field, name in BUMP_FIELDS:
        b[field] += usage.get(name, 0)
    b["cost_usd"] += cost


def unbump(bucket, key, usage, cost):
    """Take one request back out of a bucket, never below zero."""
    b = bucket.get(key)
    if not b or b["requests"] < 1:
        return
    if b["requests"] == 1:
        del bucket[key]
        return
    b["requests"] -= 1
    for field, name in BUMP_FIELDS:
        b[field] = max(0, b[field] - usage.get(name, 0))
    b["cost_usd"] = max(0.0, b["cost_usd"] - cost)


def merge_key_cost(bucket: dict, name: str, row: dict) -> None:
    b = bucket.setdefault(name, {"requests": 0, "list_cost_usd": None, "billed_cost_usd": None,
                                 "estimated_requests": 0, "unreported_requests": 0})
    for field in ("requests", "estimated_requests", "unreported_requests"):
        b[field] += row[field]
    for field in ("list_cost_usd", "billed_cost_usd"):
        if providers.number(value := row.get(field)) and value >= 0:
            b[field] = round((b[field] or 0) + value, 12)


def record_key_cost(buckets: dict, rec: dict) -> None:
    row = rec | {"requests": 1, "estimated_requests": int(rec.get("billed_cost_source") == "list-price"),
                 "unreported_requests": int(rec.get("billed_cost_usd") is None and bool(rec.get("model"))
                                            and rec.get("status") == 200)}
    if isinstance(name := rec.get("api_key"), str):
        merge_key_cost(buckets["by_key"], name, row)
    merge_key_cost(buckets["by_device"], str(rec.get("device", "?")), row)


def aggregate_audit() -> dict:
    """Roll up the last 24h of audit.jsonl by device/model/account, with alerts."""
    now = time.time()
    hour_ago = now - 3600
    day_ago = now - 86400
    by_device: dict = {}
    by_model: dict = {}
    by_account: dict = {}
    by_provider: dict = {}
    by_api_key, api_keys_by_device = {}, {}
    device_hour_tokens: dict = {}
    device_hour_reqs: dict = {}
    device_meta: dict = {}

    _tail_audit()
    records = _AUDIT_CACHE["records"]
    while records and records[0]["_ts"] < day_ago:
        _AUDIT_CACHE["bytes"] -= records.popleft().get("_bytes", 0)
    for rec in records:
        if "admin" in rec:
            continue
        # Old logs may contain arbitrary JSON values supplied as `model`.
        model = rec.get("model")
        model = model if isinstance(model, str) else None
        usage = rec.get("usage") or {}
        ts = rec["_ts"]
        provider = rec.get("provider") if isinstance(rec.get("provider"), str) else None
        dev = rec.get("device", "?")
        meta = device_meta.setdefault(dev, {})
        if ts >= meta.get("last_ts", 0):
            variant = rec.get("model_variant")
            meta.update({"last_ts": ts, "last_model": model,
                         "last_model_variant": variant if isinstance(variant, str) else None,
                         "last_account": rec.get("account"), "last_provider": provider})
        if "api_key_set" in rec:
            record_key_cost({"by_key": by_api_key, "by_device": api_keys_by_device}, rec)
        else:
            cost = api_cost(model, usage, provider)
            bump(by_device, dev, usage, cost)
            bump(by_model, model or "?", usage, cost)
            if provider:
                bump(by_provider, provider, usage, cost)
            else:
                bump(by_account, rec.get("account", "?"), usage, cost)
        if ts >= hour_ago:
            total = sum(usage.get(k, 0) for k in (
                "input_tokens", "output_tokens", "cache_creation_input_tokens"))
            device_hour_tokens[rec.get("device", "?")] = (
                device_hour_tokens.get(rec.get("device", "?"), 0) + total)
            device_hour_reqs[dev] = device_hour_reqs.get(dev, 0) + 1

    limited = now < _AUDIT_CACHE.get("limited_until", 0)
    alerts = ([{"level": "warn", "text": "Statistics are partial: older history was "
                "rotated, skipped or dropped to stay within resource limits."}] if limited else [])
    api_key_status = {name: route.status() for name, route in API_KEY_SETS.items()}
    for name, info in api_key_status.items():
        if info["unavailable"]:
            alerts.append({"level": "warn", "text": f"API key set {name}: {info['state']} · "
                                                     + ", ".join(info["unavailable"])})
    for dev, toks in device_hour_tokens.items():
        if toks > ALERT_CFG["device_tokens_per_hour"]:
            alerts.append({"level": "warn",
                           "text": f"{dev} consumed {toks:,} tokens in the last hour "
                                   f"(threshold {ALERT_CFG['device_tokens_per_hour']:,})"})
    for name in ACCOUNTS:
        for claim in status_claims(STATE["accounts"].get(name, {}), now).values():
            u = claim["effective_utilization"]
            threshold = claim["threshold"]
            text = f"{name} {claim['label']} window"
            if u is not None and u >= ALERT_CFG["util_warn"]:
                text += f" at {u:.0%}"
                if threshold is not None:
                    text += f" (switch threshold {threshold:.0%})"
            elif not claim["block_reason"]:
                continue
            if claim["block_reason"]:
                text += f" · {claim['block_reason']}"
            alerts.append({"level": "warn", "text": text})

    # Roster covers every registered device, traffic or not.
    devices = {}
    for name, key in CFG["devices"].items():
        meta = device_meta.get(name, {})
        last_ts = meta.get("last_ts")
        devices[name] = {
            "key_suffix": "…" + key[-4:] if len(key) >= 8 else None,  # a short key would show whole
            "online": bool(last_ts and now - last_ts < 600),
            "last_seen_min": round((now - last_ts) / 60) if last_ts else None,
            "last_model": meta.get("last_model"),
            "last_model_variant": meta.get("last_model_variant"),
            "last_account": meta.get("last_account"),
            "last_provider": meta.get("last_provider"),
            "providers": sorted(DEVICE_GRANTS.get(name, (ANTHROPIC,))),
            "api_key_pins": CFG["api_key_pins"].get(name, {}),
            "account_pin": CFG["account_pins"].get(name),
            "req_1h": device_hour_reqs.get(name, 0),
            "tokens_1h": device_hour_tokens.get(name, 0),
        }

    return {"window": "last 24h (partial)" if limited else "last 24h",
            "history_limited": limited, "retained_records": len(records),
            "devices": devices, "by_device": by_device,
            "by_model": by_model, "by_account": by_account, "by_provider": by_provider, "alerts": alerts,
            "api_keys": {"by_key": by_api_key, "by_device": api_keys_by_device,
                         "sets": api_key_status}}


USAGE_PATH = STATE_PATH.with_name("device_usage.json")
ROLLUP_DAYS, LEDGER_DAYS = 31, 400
ROLLUP: dict = {"days": {}, "total": {"device": {}, "model": {}}, "since": None,
                "accounts": {}, "providers": {}, "quota": {}, "blocked": {}, "api_keys": {}}
ROLLUP_DIRTY = False


def roll_up(rec: dict, day: str, ledger_only: bool = False, *, provider_only: bool = False) -> None:
    """Add one audit record to the per-day and all-time totals by device and model, and
    to the account's day in the billing ledger. The audit log rotates and the stats
    cache holds 24 h; this keeps the longer view."""
    global ROLLUP_DIRTY
    if "api_key_set" in rec:
        if not provider_only:
            buckets = ROLLUP.setdefault("api_keys", {}).setdefault(day, {"by_key": {}, "by_device": {}})
            record_key_cost(buckets, rec)
            ROLLUP_DIRTY = True
        return
    provider = rec.get("provider")
    provider = provider if isinstance(provider, str) else None
    provider_model = isinstance(PROVIDERS.get(provider), providers.OpenAISiwc) and quota_rate.openai_model_request(rec)
    if provider_only and not provider_model:
        return
    model = rec.get("model")
    model = model if isinstance(model, str) else None
    usage = rec.get("usage") or {}
    cost = api_cost(model, usage, provider)
    if provider_model:
        bump(ROLLUP.setdefault("providers", {}).setdefault(day, {}), provider, usage, cost)
        ROLLUP_DIRTY = True
    if provider_only:
        return
    if isinstance(rec.get("account"), str):
        bump(ROLLUP.setdefault("accounts", {}).setdefault(day, {}), rec["account"], usage, cost)
    if not ledger_only:
        buckets = ROLLUP["days"].setdefault(day, {"device": {}, "model": {}})
        for kind, key in (("device", str(rec.get("device", "?"))), ("model", model or "?")):
            bump(buckets[kind], key, usage, cost)
            bump(ROLLUP["total"][kind], key, usage, cost)
        ROLLUP["since"] = min(ROLLUP["since"] or day, day)
    ROLLUP_DIRTY = True


def separate_api_key(rec: dict, day: str) -> None:
    """Take an API key request out of the saved device and model totals, which code
    before the API key ledger added it to."""
    provider = rec.get("provider")
    model = rec.get("model")
    model = model if isinstance(model, str) else None
    usage = rec.get("usage") or {}
    cost = api_cost(model, usage, provider if isinstance(provider, str) else None)
    buckets = ROLLUP["days"].get(day, {})
    device = str(rec.get("device", "?"))
    for bucket, key in ((buckets.get("device", {}), device), (buckets.get("model", {}), model or "?"),
                        (ROLLUP["total"]["device"], device), (ROLLUP["total"]["model"], model or "?")):
        unbump(bucket, key, usage, cost)


def ledger_sample(prev: dict | None, cur: dict) -> None:
    """Credit each account's weekly-quota rise since the previous history sample to its
    day ([rise in % of its weekly quota, seconds at its weekly limit]), and the time
    every account was at its limit to the pool's day."""
    global ROLLUP_DIRTY
    day = time.strftime("%Y-%m-%d", time.localtime(cur["ts"]))
    gap = cur["ts"] - prev["ts"] if prev else 0
    gap = gap if gap <= 2 * SAMPLE_S else 0  # downtime is not time at the limit
    quota = ROLLUP.setdefault("quota", {}).setdefault(day, {})
    for name, (u, reset) in cur["accounts"].items():
        last = (prev or {"accounts": {}})["accounts"].get(name)
        rise = 0.0 if not last else u if reset > last[1] + 3600 else max(0.0, u - last[0])
        q = quota.setdefault(name, [0.0, 0])
        q[0], q[1] = round(q[0] + rise * 100, 2), q[1] + (gap if u >= 1 else 0)
    if cur["accounts"] and all(u >= 1 for u, _ in cur["accounts"].values()):
        blocked = ROLLUP.setdefault("blocked", {})
        blocked[day] = blocked.get(day, 0) + gap
    ROLLUP_DIRTY = True


ROLLUP_REBUILD: dict | None = None  # a rebuild from the audit logs not yet run, from load_rollup
ROLLUP_BATCH = 500  # records parsed in the rebuild thread per step on the event loop
ROLLUP_SKIPPED = {"records": 0}  # records the rebuild could not add
ROLLUP_WARN_S = 300
ROLLUP_SYNC_BYTES = 32 * 1024 * 1024  # less audit than this (uncompressed, about) is rebuilt before startup


def load_rollup(background: bool = False) -> None:
    """Load the totals; without a usable file, rebuild them from the audit log and its rotated
    copies, oldest first, and the ledger's quota from the usage history. An older file gets only its
    missing ledgers rebuilt. With `background` the audit part waits for start_rollup_rebuild (a
    thread after startup, which can take minutes with a year of logs) and the totals say
    "rebuilding" meanwhile; a file saved while rebuilding is rebuilt again at the next start."""
    global ROLLUP, ROLLUP_DIRTY, ROLLUP_REBUILD
    ledger_only = provider_only = api_keys_only = separate = False
    rebuild_api_keys = True
    try:
        loaded = json.loads(USAGE_PATH.read_text())
        if (isinstance(loaded, dict) and {"days", "total", "since"} <= loaded.keys()
                and not loaded.get("rebuilding")):
            ROLLUP = loaded
            provider_only = "quota" in loaded
            rebuild_api_keys = "api_keys" not in loaded
            # Totals saved before the API key ledger include API key requests. An
            # earlier build of the ledger flagged them without taking them out.
            separate = rebuild_api_keys or loaded.pop("legacy_mixed_api_keys", False) is True
            if provider_only and "providers" in loaded:
                if not separate:
                    return
                api_keys_only = True
            ledger_only = True
    except FileNotFoundError:
        pass
    except (OSError, ValueError) as exc:
        print(f"warning: rebuilding {USAGE_PATH} from the audit log ({type(exc).__name__})",
              file=sys.stderr)
    ROLLUP.setdefault("quota", {})  # marks the ledger as built, even with no history yet
    ROLLUP.setdefault("providers", {})
    ROLLUP.setdefault("api_keys", {})
    ROLLUP_DIRTY = True
    if not provider_only:
        for prev, cur in zip([None] + HISTORY, HISTORY):
            ledger_sample(prev, cur)
    plan = {"sources": rollup_sources(), "flags": (ledger_only, provider_only, api_keys_only, separate, rebuild_api_keys)}
    if background and audit_bytes(plan["sources"]) > ROLLUP_SYNC_BYTES:
        ROLLUP["rebuilding"] = True
        ROLLUP_REBUILD = plan
    else:
        rebuild_rollup(plan, apply_rollup_batch)


def rollup_sources() -> list:
    """The audit files as they are now, oldest first. The live file and numbered copies (which the
    compression thread renames) are opened now, the live one read only to its current end: what is
    written later is rolled up as it comes. Dated files are opened when read (as .gz if compressed
    meanwhile)."""
    try:
        rotated = quota_rate.rotated_audit_files(AUDIT_PATH.name, os.listdir(AUDIT_PATH.parent))
    except OSError:
        rotated = []
    sources = []
    for name, at in reversed(rotated):
        path = AUDIT_PATH.parent / name
        if at is not None:
            sources.append((path, None, None))
            continue
        try:
            sources.append((path, path.open("rb"), None))
        except OSError:
            continue
    try:
        live = AUDIT_PATH.open("rb")
        sources.append((AUDIT_PATH, live, os.fstat(live.fileno()).st_size))
    except OSError:
        pass
    return sources


def audit_bytes(sources: list) -> int:
    """About how many bytes the rebuild parses: a compressed file counts ten times its size."""
    total = 0
    for path, f, end in sources:
        try:
            size = end if end is not None else os.fstat(f.fileno()).st_size if f else path.stat().st_size
        except OSError:
            continue
        total += size * (10 if path.suffix == ".gz" else 1)
    return total


def rebuild_rollup(plan: dict, apply, stop: threading.Event | None = None) -> None:
    """Read the planned audit files and pass their records to `apply` in batches."""
    flags, started, warned = plan["flags"], time.monotonic(), 0
    batch = []
    for path, f, end in plan["sources"]:
        if stop is not None and stop.is_set():
            break
        try:
            if f is None:
                try:
                    f = gzip.open(path, "rb") if path.suffix == ".gz" else path.open("rb")
                except FileNotFoundError:
                    if path.suffix == ".gz":
                        raise
                    path = path.with_name(path.name + ".gz")  # compressed since the listing
                    f = gzip.open(path, "rb")
            with f:
                read = 0
                for line in f:
                    read += len(line)
                    if end is not None and read > end:
                        break  # written after startup: rolled up live
                    try:
                        rec = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(rec, dict) and isinstance(rec.get("ts"), str) and "admin" not in rec:
                        batch.append(rec)
                    if len(batch) >= ROLLUP_BATCH:
                        held = apply(batch, flags)  # seconds the batch held the event loop, if known
                        batch = []
                        if held:  # as long again for everything else on the loop
                            (stop.wait if stop is not None else time.sleep)(held)
                        if stop is not None and stop.is_set():
                            break
                        if time.monotonic() - started > warned + ROLLUP_WARN_S:
                            warned += ROLLUP_WARN_S
                            print(f"warning: rebuilding {USAGE_PATH.name} from the audit logs for {warned} s; "
                                  f"reading {path.name}", file=sys.stderr)
        except FileNotFoundError:
            continue
        except (OSError, EOFError, zlib.error) as exc:  # the records before the damage are counted once
            print(f"warning: {path.name} is damaged; the rest of it was skipped ({type(exc).__name__})", file=sys.stderr)
    if batch:
        apply(batch, flags)


def apply_rollup_batch(batch: list, flags: tuple) -> None:
    ledger_only, provider_only, api_keys_only, separate, rebuild_api_keys = flags
    for rec in batch:
        try:
            if "api_key_set" in rec:
                if rebuild_api_keys:
                    roll_up(rec, rec["ts"][:10])
                if separate:
                    separate_api_key(rec, rec["ts"][:10])
            elif not api_keys_only:
                roll_up(rec, rec["ts"][:10], ledger_only, provider_only=provider_only)
        except Exception as exc:  # one odd record must not end the rebuild
            ROLLUP_SKIPPED["records"] += 1
            if ROLLUP_SKIPPED["records"] == 1:
                print(f"warning: an audit record was skipped while rebuilding {USAGE_PATH.name} "
                      f"({type(exc).__name__}); later ones are only counted", file=sys.stderr)


ROLLUP_IDLE = threading.Event()  # clear while a rollup rebuild runs; the quota-rate worker waits for it
ROLLUP_IDLE.set()


def start_rollup_rebuild(loop: asyncio.AbstractEventLoop) -> threading.Event:
    """Run a planned rebuild in a thread; the records are added on the event loop, a batch at a
    time, so live requests and the rebuild never touch the totals at once."""
    global ROLLUP_REBUILD
    stop, plan, ROLLUP_REBUILD = threading.Event(), ROLLUP_REBUILD, None
    if plan is None:
        return stop
    ROLLUP_IDLE.clear()

    async def add(batch, flags):
        started = time.perf_counter()
        apply_rollup_batch(batch, flags)
        return time.perf_counter() - started

    def finish():
        global ROLLUP_DIRTY
        ROLLUP.pop("rebuilding", None)
        ROLLUP_DIRTY = True

    def run():
        try:
            rebuild_rollup(plan, lambda batch, flags: asyncio.run_coroutine_threadsafe(
                add(batch, flags), loop).result(), stop)
        except Exception as exc:  # loop closed at shutdown, or a bug: the next start rebuilds again
            print(f"warning: rebuilding {USAGE_PATH.name} stopped ({type(exc).__name__})", file=sys.stderr)
            return
        finally:
            ROLLUP_IDLE.set()
        if not stop.is_set():
            loop.call_soon_threadsafe(finish)

    threading.Thread(target=run, name="rollup-rebuild", daemon=True).start()
    return stop


load_rollup(background=True)


def save_rollup() -> None:
    global ROLLUP_DIRTY
    if not ROLLUP_DIRTY:
        return
    ROLLUP.setdefault("api_keys", {})
    import datetime as dt
    cutoff = (dt.date.today() - dt.timedelta(days=ROLLUP_DAYS)).isoformat()
    for day in [d for d in ROLLUP["days"] if d < cutoff]:
        del ROLLUP["days"][day]
    cutoff = (dt.date.today() - dt.timedelta(days=LEDGER_DAYS)).isoformat()
    for kind in ("accounts", "providers", "quota", "blocked", "api_keys"):
        for day in [d for d in ROLLUP.get(kind, {}) if d < cutoff]:
            del ROLLUP[kind][day]
    if ROLLUP.get("rebuilding"):
        # Partial until the rebuild ends: the file from before it stays, so a restart redoes the
        # same rebuild (what came in meanwhile is in the audit log).
        return
    try:
        providers.write_private(USAGE_PATH, json.dumps(ROLLUP), backup=False)
        ROLLUP_DIRTY = False
    except OSError as exc:
        storage_error("usage_write", exc)


def usage_periods() -> dict:
    """7-day, 30-day and all-time totals by device and model, in calendar days with
    today included, plus each device's daily cost-equivalent over the last 30 days."""
    import datetime as dt
    today = dt.date.today()
    days = [(today - dt.timedelta(days=i)).isoformat() for i in range(29, -1, -1)]

    def total(span):
        out = {"device": {}, "model": {}}
        for day in span:
            for kind, buckets in ROLLUP["days"].get(day, {}).items():
                for key, b in buckets.items():
                    acc = out[kind].setdefault(key, dict.fromkeys(b, 0))
                    for field, v in b.items():
                        acc[field] += v
        return out

    trend = {dev: [round(ROLLUP["days"].get(d, {}).get("device", {}).get(dev, {}).get("cost_usd", 0), 2)
                   for d in days] for dev in ROLLUP["total"]["device"]}
    return {"since": ROLLUP["since"], "7d": total(days[-7:]), "30d": total(days),
            "all": ROLLUP["total"], "trend": trend, "rebuilding": bool(ROLLUP.get("rebuilding"))}


def api_key_periods() -> dict:
    import datetime as dt
    today = dt.date.today()
    daily = ROLLUP.get("api_keys", {})
    out = {}
    for span in (7, 30):
        totals = {"by_key": {}, "by_device": {}}
        for i in range(span):
            for grouping, bucket in daily.get((today - dt.timedelta(days=i)).isoformat(), {}).items():
                for name, row in bucket.items():
                    merge_key_cost(totals[grouping], name, row)
        out[f"{span}d"] = totals
    return out


def month_add(d, n: int):
    """d plus n months, on the same day or the month's last one (a 31st renews on the 30th)."""
    import calendar
    import datetime as dt
    y, m = divmod(d.month - 1 + n, 12)
    return dt.date(d.year + y, m + 1, min(d.day, calendar.monthrange(d.year + y, m + 1)[1]))


def billing_periods(timeline: list, today) -> list:
    """(start, end, natural_end) for each period through today, monthly from the first
    entry or the last entry marked renews. Keep the scheduled end for proration."""
    starts = [e[1] for i, e in enumerate(timeline) if i == 0 or e[3]]
    out = []
    for i, first in enumerate(starts):
        stop = starts[i + 1] if i + 1 < len(starts) else None
        n = 0
        while True:
            start, natural_end = month_add(first, n), month_add(first, n + 1)
            if stop and natural_end >= stop:
                out.append((start, stop, natural_end))
                break
            out.append((start, natural_end, natural_end))
            if not stop and natural_end > today:
                break
            n += 1
    return [p for p in out if p[0] <= today]


def share(days: list):
    """Used over capacity, in %, for [(used, capacity)] per day."""
    cap = sum(c for _, c in days)
    return round(100 * sum(u for u, _ in days) / cap, 1) if cap else None


def busiest_week(days: list):
    """The highest share over any 7 recorded days in a row (fewer if that is all there is)."""
    n = min(7, len(days))
    return max((share(days[i:i + n]) for i in range(len(days) - n + 1)), default=None)


def subscription_period_rows(name, timeline, today, ledger):
    import datetime as dt
    for start, end, natural_end in billing_periods(timeline, today)[-13:]:
        span = [start + dt.timedelta(days=n) for n in range((end - start).days)]
        plans = [pricing.plan_at(timeline, time.mktime(day.timetuple()))[2] for day in span]
        elapsed = [(day, plan) for day, plan in zip(span, plans) if day <= today]
        usage = {}
        for day, _ in elapsed:
            for field, value in ledger.get(day.isoformat(), {}).get(name, {}).items():
                usage[field] = usage.get(field, 0) + value
        row = {"start": start.isoformat(), "end": end.isoformat(), "days": len(span),
               "elapsed": len(elapsed), "plans": list(dict.fromkeys(plans)), "usage": usage,
               "price": round(sum(PLANS[p]["price"] for p in plans) / (natural_end - start).days, 2)}
        yield row, elapsed, plans[-1]


def billing_report(today=None) -> dict:
    """Per account with billing: its plan, the next renewal and the last 13 billing
    periods. Each period has the prorated price, the account's weekly use and time at
    its weekly limit, the pool's share of its weekly capacity used (period average and
    busiest 7 days) and time with every account at its limit, the requests and their
    cost-equivalent, and the pool's shares had this account been on the next plan down
    or up. A 7-day span across weekly resets can use more than 100%; an average over
    100% cannot last. Days without history are skipped and counted as not covered."""
    import datetime as dt
    today = today or dt.date.today()
    ranked = sorted((p for p in PLANS if "weight" in PLANS[p]),
                    key=lambda p: (PLANS[p]["weight"], PLANS[p]["price"]))
    out = {}
    for name, timeline in BILLING.items():
        periods = []
        for row, elapsed, final_plan in subscription_period_rows(name, timeline, today, ROLLUP.get("accounts", {})):
            i = ranked.index(final_plan)
            alts = ranked[max(0, i - 1):i] + ranked[i + 1:i + 2]
            row.update(covered=0, limited_h=0.0, blocked_h=0.0)
            own, pool, alt = [], [], {p: [] for p in alts}  # per recorded day: (used, capacity)
            for d, plan in elapsed:
                key, ts = d.isoformat(), time.mktime(d.timetuple())
                quota = {a: q for a, q in ROLLUP.get("quota", {}).get(key, {}).items() if a in ACCOUNTS}
                if name not in quota:
                    continue
                row["covered"] += 1
                row["limited_h"] += quota[name][1] / 3600
                row["blocked_h"] += ROLLUP.get("blocked", {}).get(key, 0) / 3600
                w = PLANS[plan]["weight"]
                own.append((quota[name][0] * w, w * 100 / 7))
                used = sum(q[0] * weight(a, ts) for a, q in quota.items())
                cap = sum(weight(a, ts) for a in quota) * 100 / 7
                pool.append((used, cap))
                for p in alts:
                    alt[p].append((used, cap + (PLANS[p]["weight"] - w) * 100 / 7))
            row.update(used=share(own), peak=busiest_week(own), pool_used=share(pool),
                       pool_peak=busiest_week(pool), limited_h=round(row["limited_h"], 1),
                       blocked_h=round(row["blocked_h"], 1),
                       whatif=[{"plan": p, "price": PLANS[p]["price"] - PLANS[final_plan]["price"],
                                "pool_used": share(alt[p]), "pool_peak": busiest_week(alt[p])} for p in alts])
            periods.append(row)
        plan = plan_at(name, time.time())[2]
        out[name] = {"plan": plan, "price": PLANS[plan]["price"],
                     "renews": periods[-1]["end"] if periods else None, "periods": periods[::-1]}
    return out


def provider_billing_report(today=None) -> dict:
    import datetime as dt
    today = today or dt.date.today()
    now = time.time()
    out = {}
    for name, timeline in PROVIDER_BILLING.items():
        periods = [row | {"used": None, "limited_h": None} for row, _, _ in
                   subscription_period_rows(name, timeline, today, ROLLUP.get("providers", {}))]
        out[name] = provider_billing_info(name, now) | {
            "renews": periods[-1]["end"] if periods else None, "periods": periods[::-1]}
    return out


@app.get("/rotate/stats")
async def rotate_stats(request: Request):
    if not panel_allowed(request):
        return JSONResponse({"error": "unknown device key"}, status_code=401)
    out = aggregate_audit() | {"periods": usage_periods(), "billing": billing_report(),
                               "provider_billing": provider_billing_report()}
    out["api_keys"]["periods"] = api_key_periods()
    out["alerts"] = out["alerts"] + [{"level": "warn", "text": f"billing ignored: {e}"} for e in BILLING_ERRORS]
    for name, p in PROVIDERS.items():
        s = p.status()
        if s.get("unsaved"):
            out["alerts"].append({"level": "warn", "text": f"provider {name}: credential not on disk: {s['unsaved']}"})
        if s["reason"]:
            out["alerts"].append({"level": "warn", "text": f"provider {name} is {s['state']}: {s['reason']}"})
        elif s.get("last_error"):
            out["alerts"].append({"level": "warn", "text": f"provider {name}: token refresh failing "
                                  f"({s['last_error']}); the access token in hand lasts {s['access_token_min']} min"})
        im = s.get("images") or {}
        if im.get("unsaved"):
            out["alerts"].append({"level": "warn", "text": f"provider {name}: images login not on disk: {im['unsaved']}"})
        if im.get("reason"):
            out["alerts"].append({"level": "warn", "text": f"provider {name}: image generation is {im['state']}: {im['reason']}"})
        elif im.get("last_error"):
            out["alerts"].append({"level": "warn", "text": f"provider {name}: images login refresh failing "
                                  f"({im['last_error']}); its access token lasts {im['access_token_min']} min"})
        for limit, q in (s.get("quotas") or {}).items():
            for which in ("primary", "secondary"):
                w = q.get(which) or {}
                if (w.get("used_percent") or 0) >= 90:
                    left = w.get("resets_at") and max(0, w["resets_at"] - time.time())
                    out["alerts"].append({"level": "warn", "text": f"provider {name}: quota {limit} at "
                                          f"{w['used_percent']:.0f}%" + (f", resets in {left / 3600:.1f} h" if left else "")})
    return out


PANEL_HTML = """<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>claude-rotate</title>
<link rel="icon" type="image/svg+xml" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'%3E%3Crect width='32' height='32' rx='7' fill='%231a1a19'/%3E%3Cpath d='M6.73 11.07A10.5 10.5 0 0 1 23.80 8.97' stroke='%233987e5' stroke-width='4.2' fill='none' stroke-linecap='round'/%3E%3Cpath d='M25.59 11.73L19.12 11.71L25.23 3.30Z' fill='%233987e5' stroke='%233987e5' stroke-width='.8' stroke-linejoin='round'/%3E%3Cpath d='M25.27 20.93A10.5 10.5 0 0 1 8.20 23.03' stroke='%23d95926' stroke-width='4.2' fill='none' stroke-linecap='round'/%3E%3Cpath d='M6.41 20.27L12.88 20.29L6.77 28.70Z' fill='%23d95926' stroke='%23d95926' stroke-width='.8' stroke-linejoin='round'/%3E%3Ccircle cx='5.50' cy='16.00' r='3.2' fill='%23f0efec'/%3E%3Ccircle cx='26.50' cy='16.00' r='3.2' fill='%23f0efec'/%3E%3C/svg%3E">
<style>
 :root{color-scheme:dark;--page:#0d0d0d;--surface:#1a1a19;--ink:#f0efec;--ink2:#c3c2b7;--muted:#898781;--grid:#2c2c2a;--axis:#383835;
  --border:rgba(255,255,255,.10);--s1:#3987e5;--track:#0d366b;--good:#0ca30c;--warn:#fab219;--crit:#d03b3b;
  --anthropic:#e66767;--openai:#3987e5}
 *{box-sizing:border-box} body{margin:0;background:var(--page);color:var(--ink);font:14px/1.45 system-ui,-apple-system,"Segoe UI",sans-serif;-webkit-text-size-adjust:100%;text-size-adjust:100%}
 main{max-width:1180px;margin:0 auto;padding:20px 24px 40px;display:grid;gap:16px}
 header{display:flex;align-items:center;gap:12px;flex-wrap:wrap} h1{font-size:18px;margin:0;font-weight:600}
 .pill{border:1px solid var(--border);border-radius:999px;padding:2px 10px;color:var(--ink2);font-size:13px} #pills{display:flex;flex-wrap:wrap;align-items:center;gap:6px}
 .dot{display:inline-block;width:8px;height:8px;border-radius:50%;margin-right:6px;vertical-align:1px}
 .spacer{flex:1} .muted{color:var(--muted)} .small{font-size:12px}
 .card{position:relative;background:var(--surface);border:1px solid var(--border);border-radius:10px;padding:16px 18px;overflow-x:auto}
 .card h2{font-size:13px;font-weight:600;color:var(--ink2);margin:0 0 12px;display:flex;align-items:center;gap:10px;flex-wrap:wrap}
 .banner{display:flex;gap:10px;padding:10px 14px;border-radius:10px;border:1px solid var(--border);color:var(--ink2);margin-bottom:8px}
 .banner.warn{border-color:rgba(250,178,25,.35);background:rgba(250,178,25,.06)} .banner.warn b{color:var(--warn)}
 .kpis{display:grid;grid-template-columns:1.6fr repeat(4,1fr);gap:16px}
 .hero .v{font-size:48px;font-weight:600;line-height:1.1;margin:4px 0} .label{color:var(--ink2);font-size:13px}
 .tile .v{font-size:26px;font-weight:600;margin:6px 0 2px}
 .accounts{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(380px,100%),1fr));gap:16px}
 .acct-head{display:flex;align-items:baseline;gap:8px;margin-bottom:12px;flex-wrap:wrap} .acct-head b{font-size:16px}
 .acct-side{margin-left:auto;display:flex;align-items:baseline;gap:8px}
 .acct-badges{display:flex;flex-wrap:wrap;gap:6px;margin-top:12px}
 .acct-badges .badge{overflow-wrap:anywhere}
 .badge{font-size:12px;border-radius:999px;padding:1px 8px;border:1px solid var(--border);color:var(--ink2)}
 .meter-row{display:grid;grid-template-columns:28px 1fr 250px;gap:10px;align-items:center;margin:8px 0}
 .meter{position:relative;height:8px;border-radius:4px;background:var(--track)} .meter i{position:absolute;inset:0 auto 0 0;border-radius:4px}
 .meter .tick{position:absolute;top:-3px;bottom:-3px;width:2px;background:var(--ink2);opacity:.6}
 .claim-meter .meter-row{grid-template-columns:66px minmax(48px,1fr) minmax(130px,1.4fr);row-gap:4px}
 .claim-meter .meter-row>span{overflow-wrap:anywhere}
 .legend{display:flex;gap:4px 16px;flex-wrap:wrap;font-size:12px;color:var(--ink2);margin:8px 0}
 .key{display:inline-block;width:16px;border-top:2px solid;vertical-align:4px;margin-right:6px}
 .key.dash{border-top-style:dashed} .key.band{height:10px;border:0;vertical-align:-1px}
 .key.band.anthropic{background:repeating-linear-gradient(135deg,var(--anthropic) 0 1.5px,transparent 1.5px 5px)}
 .key.band.openai{background:repeating-linear-gradient(45deg,var(--openai) 0 1.5px,transparent 1.5px 5px)}
 .wk svg{display:block;touch-action:pan-y;user-select:none;-webkit-user-select:none;cursor:grab} .wk:focus-visible{outline:1px solid var(--ink2);outline-offset:2px} svg text{fill:var(--muted);font-size:12px;font-family:inherit}
 .wk text.lbl{fill:var(--ink);paint-order:stroke;stroke:var(--surface);stroke-width:3px;stroke-linejoin:round}
 .tip{position:absolute;z-index:1;pointer-events:none;background:var(--surface);color:var(--ink);box-shadow:0 4px 16px #0008;border:1px solid var(--axis);border-radius:8px;padding:8px 10px;font-size:12px;min-width:170px;max-width:calc(100% - 16px);display:none}
 .tip .row{display:flex;justify-content:space-between;gap:12px} .tip .v{color:var(--ink);font-weight:600}
 #weekly :is(th,td:first-child){white-space:normal}
 .sentence{margin:0 0 4px;color:var(--ink2);overflow-wrap:anywhere}
 table{border-collapse:collapse;width:100%} th,td{padding:8px 10px;border-bottom:1px solid var(--grid);text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}
 th{color:var(--muted);font-weight:500;font-size:12px} td:first-child,th:first-child,.l{text-align:left} tr:last-child td{border-bottom:0}
 td .sub{display:block;color:var(--muted);font-size:11px} tr.removed td{color:var(--muted)}
 #quota-rates :is(th,td):nth-child(2){text-align:left}
 #quota-rates td:nth-child(n+4):not(:last-child){order:0}
 #quota-rates td:is(:nth-child(-n+2),:nth-child(7)){white-space:normal;overflow-wrap:anywhere}
 #quota-rate-fits{overflow-wrap:anywhere}
 #quota-rate-fits div{margin-top:6px}
 .info{width:24px;height:24px;padding:0;border-radius:50%;border:1px solid var(--axis);background:none;color:var(--ink2);font:italic 600 12px/1 Georgia,serif;cursor:pointer}
 .info[aria-expanded="true"]{background:var(--grid);color:var(--ink)} .info:focus-visible{outline:2px solid var(--s1);outline-offset:1px}
 .help{margin:-4px 0 12px;max-width:80ch}
 .seg{display:inline-flex;border:1px solid var(--border);border-radius:8px;overflow:hidden;margin-left:auto}
 #wk-since{margin-left:auto;font-weight:400} #wk-since:not(:empty)+.seg{margin-left:0}
 .seg button{background:none;border:0;color:var(--ink2);padding:4px 12px;font:inherit;font-size:12px;cursor:pointer} .seg button.on{background:var(--grid);color:var(--ink);font-weight:600}
 .split{display:grid;grid-template-columns:1.3fr 1fr;gap:16px}
 .timeline div{display:flex;gap:12px;padding:6px 0;border-bottom:1px solid var(--grid);color:var(--ink2)} .timeline div:last-child{border-bottom:0}
 #billing table+.acct-head{margin-top:20px}
 .linkbtn{background:rgba(57,135,229,.10);border:1px solid rgba(57,135,229,.55);border-radius:6px;color:#8ab8f0;font:inherit;font-size:12px;padding:2px 8px;cursor:pointer}
 .linkbtn:hover:not(:disabled){background:rgba(57,135,229,.22)} .linkbtn:focus-visible{outline:2px solid var(--s1);outline-offset:1px}
 .linkbtn:disabled{opacity:.4;cursor:default} .linkbtn.primary{background:var(--s1);border-color:var(--s1);color:#fff;font-weight:600}
 dialog{background:var(--surface);color:var(--ink);border:1px solid var(--border);border-radius:10px;padding:18px;max-width:min(440px,calc(100% - 24px))} dialog::backdrop{background:rgba(0,0,0,.6)}
 .acts{display:flex;justify-content:flex-end;gap:8px;margin-top:16px} .acts .linkbtn{font-size:13px;padding:5px 14px}
 #pin-form{width:360px} #pin-title{font-weight:600;overflow-wrap:anywhere}
 #pin-form label:not([hidden]){display:grid;gap:4px;margin-top:12px}
 #pin-form select{width:100%;font:inherit;padding:4px}
 [hidden]{display:none!important}
 .admin-form{display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin-top:12px} .admin-form :is(input,select),#access-form select{font:inherit;padding:4px 6px;background:var(--page);color:var(--ink);border:1px solid var(--border);border-radius:6px} .admin-form :is(input,select):disabled{color:var(--muted);border-style:dashed} #key-upstream{flex:1 1 16em;min-width:0} #access-form{width:400px} #access-form label{display:grid;gap:4px;margin-top:12px} #access-form fieldset{border:1px solid var(--border);border-radius:6px;margin-top:12px} #device-new pre{white-space:pre-wrap;overflow-wrap:anywhere;user-select:all}
 #unlock-pin,#reset-form :is(input,select){font:inherit;padding:4px 6px;background:var(--page);color:var(--ink);border:1px solid var(--border);border-radius:6px}
 #unlock-pin{width:100%;margin-top:8px} #reset-form{display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin-top:12px}
 #reset-note{flex:1;min-width:140px} #resets td{white-space:normal;overflow-wrap:anywhere} #resets td:last-child{white-space:nowrap}
 @media (max-width:900px){.kpis{grid-template-columns:1fr 1fr}.hero{grid-column:1/-1}.split{grid-template-columns:1fr}
  .meter-row{grid-template-columns:28px 1fr;row-gap:4px}.meter-row>span:last-child{grid-column:2}
  .cards,.cards tbody{display:block} .cards tr:first-child{display:none}
  .cards tr{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:8px 12px;padding:12px 0;border-bottom:1px solid var(--grid)} .cards tr:last-child{border-bottom:0}
  .cards td{padding:0;border:0;text-align:left;white-space:normal} .cards td:nth-child(n+4):not(:last-child){order:1}
  .cards td[data-l]::before{content:attr(data-l);display:block;color:var(--muted);font-size:11px}}
 @media (max-width:600px){main{padding:12px 12px 32px;gap:12px}.card{padding:14px} .card h2{gap:6px} .seg button{padding:4px 7px}.cards tr{grid-template-columns:repeat(2,minmax(0,1fr))}
  th,td{padding:8px 6px} .split :is(th,td):nth-child(4){display:none}}
 @media (max-width:900px){.claim-meter .meter-row{grid-template-columns:66px 1fr}}
 @media (max-width:400px){.card h2{gap:4px} .seg button{padding:4px 5px}}
</style></head><body><main>
<header><h1>claude-rotate</h1><span class="muted" id="host"></span><span id="pills"></span><span class="spacer"></span><span class="muted small" id="upd"></span></header>
<div id="alerts"></div>
<section class="kpis">
 <div class="card hero"><div class="label">General weekly quota runs out in</div><div class="v" id="hero">–</div><div class="muted" id="hero-sub"></div><div class="muted small" id="hero-runway"></div></div>
 <div class="card tile"><div class="label">Weekly quota left</div><div class="v" id="k-left">–</div><div class="muted small" id="k-left-sub"></div></div>
 <div class="card tile"><div class="label">Burn rate</div><div class="v" id="k-rate">–</div><div class="muted small">of a weekly quota per day</div></div>
 <div class="card tile"><div class="label">Requests, 24 h</div><div class="v" id="k-req">–</div><div class="muted small" id="k-req-sub"></div></div>
 <div class="card tile"><div class="label">Cost-equivalent, 7 d</div><div class="v" id="k-cost">–</div><div class="muted small" id="k-cost-sub"></div></div>
</section>
<section class="accounts" id="accounts"></section>
<section class="accounts" id="oai"></section>
<section class="card"><h2>Weekly quota <button class="info" id="i-weekly" aria-expanded="false" aria-controls="h-weekly" aria-label="About the weekly quota chart">i</button>
 <span class="muted small" id="wk-since"></span><span class="seg" id="wk-range" role="group" aria-label="Chart range"><button id="wk-r3" data-r="3 d" aria-pressed="false">3 d</button><button id="wk-r7" data-r="7 d" aria-pressed="false">7 d</button><button id="wk-r14" data-r="14 d" aria-pressed="false">14 d</button><button id="wk-r30" data-r="30 d" aria-pressed="false">30 d</button></span><button class="linkbtn" id="tbl">Table</button></h2>
 <div class="help muted small" id="h-weekly" hidden>Each band is one provider's weekly quota, its height in proportion to the provider's capacity: a Claude Max week is 1, Ultra 2, and an OpenAI provider counts its weight from config.json. The lines show the share of each provider's own weekly limit used, with the latest value at the end. Anthropic sums its enabled accounts. Dashed: the last 24 h rate carried forward, spending the account whose weekly reset comes first. Hatched: every Anthropic account at its limit, or an OpenAI provider at 100%. Drag to move back in time, scroll or pinch to zoom, double-click or double-tap to return to the range; with the chart focused, the arrow keys move and + and - zoom.</div>
 <div id="weekly">collecting data</div><div class="tip" id="tip"></div></section>
<section class="card"><h2>Quota rates <button class="info" id="i-rates" aria-expanded="false" aria-controls="h-rates" aria-label="About quota rates">i</button> <span id="quota-rate-age" class="muted" style="font-weight:400"></span></h2>
 <div class="help muted small" id="h-rates" hidden>Value is API-equivalent dollars at list prices per subscription dollar at full use of the window. Fable 7d assumes Fable-only use of the Fable allowance. Estimates skip detected outside-only rises and split at mid-window credits. Add billing to an account or OpenAI provider in config.json to show its value. See claude-rotate-admin quota-rate for details. The images row appears above 5% used.</div>
 <p id="quota-rate-empty" class="muted">Computing…</p>
 <table id="quota-rates" class="cards"></table><div id="quota-rate-fits" class="muted small"></div>
 <div id="quota-rate-errors" class="muted small"></div>
</section>
<section class="card"><h2>Subscriptions <button class="info" id="i-billing" aria-expanded="false" aria-controls="h-billing" aria-label="About subscriptions">i</button></h2>
 <div class="help muted small" id="h-billing" hidden>Billing periods at USD list prices. Weekly use: the share of its weekly quota the account used over the period, and in its busiest 7 days. All accounts: the same for the combined weekly quota, then with this account on the next plan down or up. An average over 100% cannot last (&#9888;); a busiest week over 100% can fit across weekly resets but means time at the limit.</div><div id="billing"></div></section>
<section class="card"><h2>Devices</h2><table id="devices" class="cards"></table>
 <div class="admin-form"><input id="device-name" maxlength="64" placeholder="New device name" aria-label="New device name">
  <span id="device-grants" role="group" aria-label="Providers the new key may reach"></span>
  <button class="linkbtn primary" id="device-add">Add device</button></div>
 <div class="small" id="device-error" role="alert" style="color:var(--crit)"></div>
 <div id="device-new" hidden><p class="small"><b>Shown once.</b> Copy these settings to the device now; the key is not shown again.</p>
  <pre id="device-new-lines"></pre><button class="linkbtn" id="device-new-done">Done</button></div>
</section>
<section class="card"><h2>API keys <button class="info" id="i-keys" aria-expanded="false" aria-controls="h-keys" aria-label="About API keys">i</button></h2>
 <div class="help muted small" id="h-keys" hidden>Ordered sets of paid API keys; a device pinned to a set uses its keys in order. Secrets are never shown. Changes apply at once and need the panel PIN code.</div>
 <table id="key-sets" class="cards"></table>
 <div class="admin-form"><select id="key-set" aria-label="Key set"><option value="">New set&hellip;</option></select>
  <input id="key-set-name" maxlength="64" placeholder="New set name" aria-label="New set name">
  <select id="key-provider" aria-label="Provider"></select>
  <input id="key-provider-name" maxlength="32" placeholder="Provider name" aria-label="Provider name, for an OpenAI-compatible provider" hidden>
  <input id="key-upstream" maxlength="2048" placeholder="Base URL, before /v1 (OpenAI-compatible)" aria-label="Upstream URL, before /v1">
  <input id="key-name" maxlength="64" placeholder="Key name" aria-label="Key name">
  <input id="key-secret" type="password" autocomplete="off" placeholder="Secret" aria-label="Secret">
  <input id="key-position" type="number" min="1" step="1" placeholder="Order (blank: last)" aria-label="Order in the set, 1 first">
  <button class="linkbtn primary" id="key-add">Add key</button></div>
 <div class="small" id="key-error" role="alert" style="color:var(--crit)"></div><div class="small muted" id="key-done" role="status"></div>
</section>
<section class="card"><h2>Gateway <button class="info" id="i-gateway" aria-expanded="false" aria-controls="h-gateway" aria-label="About restarting the gateway">i</button></h2>
 <div class="help muted small" id="h-gateway" hidden>Device, grant, pin and API key changes apply at once, without a restart. A restart lets requests in flight finish for up to 30 s, then the gateway is down for 10 s plus its startup while systemd starts it again. It needs the panel PIN code.</div>
 <button class="linkbtn" id="restart">Restart gateway</button> <span class="muted small" id="restart-state"></span></section>
<section class="split" id="api-key-costs" hidden>
 <div class="card"><h2>By API key, 24 h</h2><table id="api-keys" class="cards"></table></div>
 <div class="card"><h2>API key use by device, 24 h</h2><table id="api-key-devices" class="cards"></table></div>
</section>
<section class="split">
 <div class="card"><h2>By model <button class="info" id="i-costs" aria-expanded="false" aria-controls="h-costs" aria-label="About cost-equivalent figures">i</button> <span class="seg" id="period"></span></h2>
 <div class="help muted small" id="h-costs" hidden>Cost-equivalent uses API list prices. The 24 h view uses current prices. Stored daily and all-time totals and billing periods keep prices from when requests were recorded. If the usage file is lost, startup rebuilds these figures from retained audit logs at current prices.</div><table id="models"></table></div>
 <div class="card"><h2>By account, 24 h</h2><table id="by-account"></table><h2 style="margin-top:20px">Recent switches</h2><div class="timeline" id="events"></div></div>
</section>
<section class="card"><h2>Usage resets <button class="info" id="i-resets" aria-expanded="false" aria-controls="h-resets" aria-label="About usage resets">i</button></h2>
 <div class="help muted small" id="h-resets" hidden>Banked resets recorded by hand, with reminders before they expire. Changes need the panel PIN code; one entry unlocks them for 5 minutes.</div>
 <table id="resets" class="cards"></table>
 <div id="reset-form"><select id="reset-target" aria-label="Account or provider"></select>
  <select id="reset-type" aria-label="Type"><option value="5h">5h</option><option value="weekly">weekly</option><option value="fable">Fable</option></select>
  <input id="reset-expires" type="datetime-local" aria-label="Expires (local time)"><input id="reset-note" maxlength="200" placeholder="Note (optional)" aria-label="Note">
  <button class="linkbtn primary" id="reset-add">Add reset</button></div>
 <div class="small" id="reset-error" role="alert" style="color:var(--crit)"></div>
 <div class="small" id="reset-warning" style="color:var(--warn)"></div>
</section>
</main>
<dialog id="confirm"><div id="cf-text"></div><div class="small" id="cf-err" style="color:var(--crit)"></div>
 <div class="acts"><button class="linkbtn" id="cf-no">Cancel</button><button class="linkbtn primary" id="cf-yes">Switch</button></div></dialog>
<dialog id="unlock-form" aria-labelledby="unlock-title"><div id="unlock-title"><b>Enter the panel PIN code</b></div>
 <p class="small muted">It unlocks panel changes for 5 minutes.</p>
 <input id="unlock-pin" type="password" inputmode="numeric" autocomplete="off" maxlength="64" aria-label="Panel PIN code">
 <div class="small" id="unlock-error" role="alert" style="color:var(--crit)"></div>
 <div class="acts"><button class="linkbtn" id="unlock-cancel">Cancel</button><button class="linkbtn primary" id="unlock-ok">Unlock</button></div></dialog>
<dialog id="access-form" aria-labelledby="access-title"><div id="access-title" style="font-weight:600"></div>
 <p class="small muted">Saved and applied at once.</p>
 <fieldset><legend class="small">Providers</legend><div id="access-grants"></div></fieldset>
 <label id="access-pin-label">Saved Claude account pin<select id="access-pin"></select></label>
 <div id="access-key-pins"></div>
 <div class="small" id="access-error" role="alert" style="color:var(--crit)"></div>
 <div class="acts"><button class="linkbtn" id="access-cancel">Cancel</button><button class="linkbtn primary" id="access-save">Save</button></div></dialog>
<dialog id="pin-form" aria-labelledby="pin-title"><div id="pin-title"></div>
 <p class="small muted">This choice lasts until restart.</p>
 <label>Routing<select id="pin-mode">
  <option value="use_config">Use config</option><option value="auto">Auto until restart</option>
  <option value="strict">Strict pin</option><option value="fallback">Fallback pin</option>
 </select></label>
 <label id="pin-target">Claude account<select id="pin-account"></select></label>
 <div class="small" id="pin-error" role="alert" style="color:var(--crit)"></div>
 <div class="acts"><button class="linkbtn" id="pin-cancel">Cancel</button><button class="linkbtn primary" id="pin-save">Save</button></div></dialog>
<script>
const KEY = new URLSearchParams(location.search).get('key');
const cleanURL = new URL(location.href);
cleanURL.searchParams.delete('key');
history.replaceState(null, '', cleanURL.pathname + cleanURL.search + cleanURL.hash);
const $=id=>document.getElementById(id), H=3600, D=86400, PERIODS={'24 h':'24h','7 d':'7d','30 d':'30d','All time':'all'};
const RANGES={'3 d':3,'7 d':7,'14 d':14,'30 d':30};
let range=null;  // the weekly chart's range; null picks by width
try{const stored=localStorage.getItem('claude-rotate.weekly-range'); range=Object.hasOwn(RANGES,stored)?stored:null}catch(err){}
let period='7 d', showTable=false, WK=null, ST={}, PENDING=null, weeklySelection=null;
// The weekly chart's window after a pan or zoom, [from, to]; null shows the range. wantDays: history asked for beyond it.
let view=null, wantDays=0, moreTimer=null, moreDays=0;
let quotaHistory=null, quotaHistoryFailed=false, quotaSent=0, quotaShown=0;  // as refreshSent and refreshShown
let quotaRateComputedAt=null;
function esc(value){return String(value??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))}
function fmt(n){n=n||0;return n>=1e6?(n/1e6).toFixed(n>=1e7?0:1)+'M':n>=1e3?(n/1e3).toFixed(n>=1e4?0:1)+'k':''+Math.round(n)}
function money(v){v=v||0;return '$'+(v>=100?Math.round(v).toLocaleString():v.toFixed(2))}
const apiKeyMoney=new Intl.NumberFormat('en-US',{style:'currency',currency:'USD',maximumFractionDigits:6});
function refreshApiKeyCosts(data){
  const keys=new Map(Object.entries(data.by_key||{}));
  for(const [set,s] of Object.entries(data.sets||{})){
    for(const key of s.keys){keys.set(key,{...keys.get(key),set,provider:s.provider});}
  }
  const devices=Object.entries(data.by_device||{});
  $('api-key-costs').hidden=!keys.size&&!devices.length;
  const cost=v=>v==null?'–':apiKeyMoney.format(v);
  const table=(label,entries)=>`<tr><th>${label}</th><th>Requests</th><th>Billed</th><th>List price</th></tr>`
    +Array.from(entries,([name,row])=>`<tr><td>${esc(name)}${row.set?`<span class="sub">${esc(row.provider)} · ${esc(row.set)}</span>`:''}</td>`
      +`<td data-l="Requests">${fmt(row.requests||0)}</td><td data-l="Billed">${cost(row.billed_cost_usd)}`
      +(row.estimated_requests?`<span class="sub">${fmt(row.estimated_requests)} estimated</span>`:'')
      +(row.unreported_requests?`<span class="sub">${fmt(row.unreported_requests)} unreported</span>`:'')
      +`</td><td data-l="List price">${cost(row.list_cost_usd)}</td></tr>`).join('');
  $('api-keys').innerHTML=table('Key',keys);
  $('api-key-devices').innerHTML=table('Device',devices);
}
function tok(b){return (b.input_tokens||0)+(b.output_tokens||0)+(b.cache_write||0)}
function sum(o,f){return Object.values(o||{}).reduce((a,b)=>a+(f(b)||0),0)}
function when(ts){return new Date(ts*1000).toLocaleString([],{weekday:'short',hour:'2-digit',minute:'2-digit'})}
function dayHour(ts){return new Date(ts*1000).toLocaleString([],{month:'short',day:'numeric',hour:'numeric'})}
function day(ts){return new Date(ts*1000).toLocaleDateString([],{month:'short',day:'numeric'})}
function dur(s){return s<5400?Math.round(s/60)+' min':s<2*D?(s/H).toFixed(s<10*H?1:0)+' h':(s/D).toFixed(1)+' d'}
function ago(min){return min==null?'never':min<1?'just now':min<60?min+' min ago':(min/60).toFixed(1)+' h ago'}
function cell(b,l){return b?`<td data-l="${l}">${money(b.cost_usd)}<span class="sub">${fmt(tok(b))} tok &middot; ${fmt(b.requests)} req</span></td>`:`<td data-l="${l}" class="muted">&ndash;</td>`}
function meter(label,u,thr,reset,block){
  const sev=block==='rejected'?['var(--crit)',' &#10005; rejected']
    :block||u>=1?['var(--crit)',' &#10005; limit reached']:thr!=null&&u>=thr?['var(--warn)',' &#9888; past switch point']:['var(--s1)',''];
  const fill=u==null?'':`<i style="width:${Math.min(100,u*100)}%;background:${sev[0]}"></i>`;
  const tick=thr==null?'':`<span class="tick" style="left:${thr*100}%"></span>`;
  return `<div class="meter-row"><span class="muted">${label}</span><div class="meter">${fill}${tick}</div>`
    +`<span>${u==null?'':`<b>${Math.round(u*100)}%</b> `}<span class="muted small">${reset}</span><span class="small">${sev[1]}</span></span></div>`}
const familyLabel=family=>family==='fable'?'Fable':'Default';
function claimMeters(account,now){
  const rows=Object.entries(account.claims||{}).filter(([,c])=>c.freshness!=='awaiting_reading'||c.block_reason).map(([id,c])=>{
    const meta=[];
    if(c.status&&c.status!=='allowed'&&!c.block_reason)meta.push(c.status);
    if(c.reset>now)meta.push('resets in '+dur(c.reset-now));
    if(c.blocked_until&&c.blocked_until!==c.reset)meta.push('recheck '+when(c.blocked_until));
    if(c.seen_at&&account.last_seen-c.seen_at>600)meta.push('seen '+ago(Math.round((now-c.seen_at)/60)));
    return meter(esc(c.label||id),c.effective_utilization,c.threshold,esc(meta.filter(Boolean).join(' · ')),c.block_reason)});
  for(const [f,b] of Object.entries(account.blocks_by_family||{}))
    rows.push(`<div class="small muted">${familyLabel(f)} blocked until ${esc(when(b.until))} · ${b.reason==='repeated_429'?'repeated 429s':'rejected'}</div>`);
  return `<div class="claim-meter">${rows.join('')||'<span class="muted">Awaiting quota readings</span>'}</div>`;
}
function wlabel(m){return m==null?'':m%10080===0?(m/10080===1?'7d':m/10080+'w'):m%1440===0?(m/1440===1?'24h':m/1440+'d'):m%60===0?m/60+'h':m+'min'}
function quotas(name,p){const now=Date.now()/1000, q=p.quotas||{}, im=p.images;
  const plan=p.reported_plan||p.billing?.reported_plan||(Object.values(q).find(f=>f&&f.plan)||{}).plan;
  const wins=f=>['primary','secondary'].map(k=>f&&f[k]).filter(Boolean).sort((a,b)=>(a.window_minutes||0)-(b.window_minutes||0));
  // A window that has reset since the figure counts as 0, as for the Claude accounts.
  const row=(what,f,w)=>{const past=w.resets_at&&w.resets_at<=now;
    return meter(esc(wlabel(w.window_minutes)||'–'),past?0:(w.used_percent||0)/100,0.9,
      esc([what,past?'window reset since':w.resets_at?'resets in '+dur(w.resets_at-now):'','seen '+ago(Math.round((now-(w.seen_at??f.seen_at??now))/60))].filter(Boolean).join(' · ')))};
  const empty=(label,text)=>`<div class="meter-row"><span class="muted">${esc(label)}</span><div class="meter"></div><span class="muted small">${esc(text)}</span></div>`;
  const ids=Object.keys(q), images=ids.filter(id=>/^image/.test(id));
  let rows=q.codex?wins(q.codex).map(w=>row('model',q.codex,w)).join(''):empty('–',im?'model · no figure yet: read every 5 min':'model · read only with an images login');
  // An images window shows only above 5% used; the badge says whether images work.
  const busy=w=>!(w.resets_at&&w.resets_at<=now)&&w.used_percent>5;
  if(im)rows+=images.map(id=>wins(q[id]).filter(busy).map(w=>row('images',q[id],w)).join('')).join('');
  rows+=ids.filter(id=>id!=='codex'&&!images.includes(id)).map(id=>wins(q[id]).map(w=>row(id,q[id],w)).join('')).join('');
  const dot=im?(['down','unavailable'].includes(im.state)?'crit':im.unsaved||im.usage_error||im.last_error?'warn':'good'):'';
  return `<div class="acct-head"><b>${esc(name)}</b><span class="badge">ChatGPT plan${plan?' '+esc(plan):''}</span>`
    +(p.billing?`<span class="badge">Configured ${esc(p.billing.plan)}</span>`:'')
    +(im?`<span class="badge" title="${esc(im.reason||im.unsaved||im.last_error||im.usage_error||'')}"><span class="dot" style="background:var(--${dot})"></span>images ${esc(im.state)}</span>`:'')
    +`<span class="acct-side"><span class="muted small">upstream: ${esc(p.state)}</span></span></div>`+rows}
function panelFetch(path,body){
  const headers=KEY?{Authorization:'Bearer '+KEY}:{};
  const opts={headers,cache:'no-store'};
  if(body){headers['Content-Type']='application/json'; opts.method='POST'; opts.body=JSON.stringify(body)}
  return fetch(path,opts);
}
// Every panel write needs the panel PIN code: a locked answer asks for it, unlocks, and retries.
async function panelWrite(path,body){
  const r=await panelFetch(path,body), data=await r.json().catch(()=>({}));
  if(r.status===401&&data.reason==='locked')
    return new Promise(resolve=>askPin(()=>panelWrite(path,body).then(resolve),()=>resolve({ok:false,status:401,data:{error:''}})));
  return {ok:r.ok,status:r.status,data};
}
let unlocked=null, unlockCancelled=null;
function askPin(then,cancel){
  unlocked=then; unlockCancelled=cancel;
  $('unlock-pin').value=''; $('unlock-error').textContent=''; $('unlock-form').showModal();
}
// Every way the dialog closes (Esc, Cancel) settles the waiting write as cancelled; a
// successful unlock clears the callbacks first, so its close cancels nothing.
$('unlock-form').onclose=()=>{const c=unlockCancelled; unlocked=unlockCancelled=null; if(c)c()};
$('unlock-cancel').onclick=()=>$('unlock-form').close();
$('unlock-ok').onclick=async()=>{
  if($('unlock-ok').disabled) return;  // one request at a time
  $('unlock-ok').disabled=true;
  let then=null;
  try{
    const r=await panelFetch('/rotate/unlock',{pin:$('unlock-pin').value}), data=await r.json().catch(()=>({}));
    $('unlock-pin').value='';
    if(r.ok){then=unlocked; unlocked=unlockCancelled=null; $('unlock-form').close()}
    else $('unlock-error').textContent=data.error||'error '+r.status;
  }catch(err){$('unlock-error').textContent='request failed'}finally{$('unlock-ok').disabled=false}
  if(then) await then();
};
$('unlock-pin').onkeydown=e=>{if(e.key==='Enter'&&!e.repeat)$('unlock-ok').onclick()};
async function refreshQuotaHistory(){
  try{
    const sent=++quotaSent, response=await panelFetch('/rotate/quota-history'+daysQuery());
    if(!response.ok) throw new Error('history request failed');
    const data=await response.json();
    if(!Number.isFinite(data.as_of)||!data.providers||typeof data.providers!=='object') return;
    if(sent<quotaShown||quotaHistory&&data.as_of<quotaHistory.as_of) return;  // an older answer, maybe for fewer days
    quotaShown=sent; quotaHistory=data;
  }catch(err){
    if(quotaHistory) return;
    quotaHistoryFailed=true;
  }
  refreshWeekly();
}
function updateQuotaRateAge(){
  if(quotaRateComputedAt!==null) $('quota-rate-age').textContent=
    'computed '+Math.max(0,Math.floor((Date.now()/1000-quotaRateComputedAt)/60))+' min ago';
}
function quotaRateTime(t){
  if(t?.stale===true) return 'Projection stale';
  if(t?.lasts_until_reset===true&&Number.isFinite(t.reset_in_hours))
    return "won't run out before the reset in "+(t.reset_in_hours/24).toFixed(2)+' d';
  if(Number.isFinite(t?.hours)) return t.hours>48?(t.hours/24).toFixed(2)+' d':t.hours.toFixed(2)+' h';
  return t?.pace_points_per_day===0?'no rise observed':'';
}
async function refreshQuotaRate(){
  try{
    const response=await panelFetch('/rotate/quota-rate');
    if(!response.ok) return;
    const data=await response.json();
    if(!Number.isFinite(data?.computed_at)||!Array.isArray(data.summary)||data.computed_at<quotaRateComputedAt) return;
    const columns=['Account','Limit','Used','Value ($/$)','Output tok / 1%','$ left','Time left','Samples'];
    const dollars=n=>'$'+(n>=1000?Math.round(n).toLocaleString():n.toFixed(2));
    const multiple=n=>n.toFixed(1)+'x';
    const value=(n,format)=>Number.isFinite(n)?esc(format(n)):'&ndash;';
    const none='<span class="muted small">Not enough data</span>';
    // The images row only above 5% used in a window that has not reset (time_left is null after it), as on the OpenAI card.
    const rows=data.summary.filter(row=>!/^images( |$)/.test(row.limit)||row.used_percent>5&&row.time_left!=null).map(row=>{
      const c=row.value_multiple;
      const iqr=Number.isFinite(c?.q1)&&Number.isFinite(c?.q3)?
        '<span class="sub">IQR '+esc(c.q1.toFixed(1)+'–'+multiple(c.q3))+'</span>':'';
      const cells=['<b>'+esc(row.account)+'</b>',esc(row.limit),value(row.used_percent,n=>n+'%'),
        Number.isFinite(c?.median)?esc(multiple(c.median))+iqr:Number.isFinite(row.subscription_window_usd)?none:'-',
        value(row.output_tokens_per_percent,n=>Math.round(n).toLocaleString()),value(row.usd_left,dollars),
        esc(quotaRateTime(row.time_left))||'&ndash;',value(row.samples,String)];
      return '<tr>'+cells.map((cell,i)=>`<td data-l="${esc(columns[i])}">${cell}</td>`).join('')+'</tr>';
    });
    const fits=(Array.isArray(data.fits)?data.fits:[]).filter(f=>Number.isFinite(f.relative_quota_per_dollar)).map(f=>{
      let text='Fable '+multiple(f.relative_quota_per_dollar)+' the quota per $ of other models';
      if(Number.isFinite(f.fable_value_multiple)&&Number.isFinite(f.other_value_multiple)){
        text+=' · Fable '+multiple(f.fable_value_multiple)+', other '+multiple(f.other_value_multiple)+' API $ per subscription $';
      }
      return '<div><b>'+esc(f.account)+'</b> &middot; '+esc(text)+'</div>';
    });
    const sourceNames=new Map([['claude','Claude'],['openai','OpenAI'],['audit','Audit']]);
    const errors=Object.entries(data.source_errors||{}).filter(([,messages])=>Array.isArray(messages))
      .map(([source,messages])=>(sourceNames.get(source)||source)+': '+messages.join(', '));
    if(data.summary.some(row=>row.legacy_history_samples>0)) errors.push('Older weekly samples use snapshot times');
    $('quota-rates').innerHTML=rows.length?'<tr>'+columns.map(c=>'<th scope="col">'+esc(c)+'</th>').join('')+'</tr>'+rows.join(''):'';
    $('quota-rate-fits').innerHTML=fits.join('');
    $('quota-rate-errors').textContent=errors.join(' · ');
    $('quota-rate-empty').textContent='Not enough data';
    $('quota-rate-empty').hidden=rows.length>0;
    quotaRateComputedAt=data.computed_at;
    updateQuotaRateAge();
  }catch(err){ /* keep the last report */ }
}
async function pollQuotaRate(){
  await refreshQuotaRate();
  setTimeout(pollQuotaRate,quotaRateComputedAt===null?30000:300000);
}
function spark(v){if(!v||!v.length)return '';const w=96,h=24,m=Math.max(...v)||1,y=x=>(h-2-x/m*(h-4)).toFixed(1);
  return `<svg width="${w}" height="${h}"><polyline points="${v.map((x,i)=>(i/(v.length-1)*w).toFixed(1)+','+y(x)).join(' ')}" fill="none" stroke="var(--muted)" stroke-width="1.5"/><circle cx="${w}" cy="${y(v[v.length-1])}" r="3" fill="var(--s1)"/></svg>`}
function billing(b, providers){
  const rows=[...Object.entries(b||{}),...Object.entries(providers||{}).map(([name,bill])=>[name,bill,true])];
  const pct=v=>v==null?'–':esc(Math.round(v))+'%', date=s=>esc(day(Date.parse(s+'T00:00')/1000));
  const price=v=>Number.isFinite(v)?'$'+esc(v.toLocaleString(undefined,{
    minimumFractionDigits:Number.isInteger(v)?0:2,maximumFractionDigits:2})):'–';
  if(!rows.length) return '<span class="muted small">Add <code>billing</code> to an account or OpenAI provider in config.json to see its plan, renewal date and monthly use.</span>';
  return rows.map(([n,a,openai])=>{const left=Math.ceil((Date.parse(a.renews+'T00:00')-Date.now())/D/1000);
    let h=`<div class="acct-head"><b>${esc(n)}</b><span class="badge">${esc(a.plan)} &middot; ${price(a.price)}/mo</span>`
      +(openai?`<span class="badge">ChatGPT plan${a.reported_plan?' '+esc(a.reported_plan):''}</span>`:'')
      +(openai&&a.plan_mismatch?'<span class="small" style="color:var(--warn)">Plan differs</span>':'')
      +(a.renews?`<span class="muted small">renews ${date(a.renews)}${left>=0?' &middot; in '+left+' d':''}</span>`:'')+'</div>'
      +'<table class="cards"><tr><th>Period</th><th class="l">Plan</th><th>Price</th><th>Weekly use</th><th>At its limit</th><th>$ equiv</th>'
      +(openai?'':'<th>All accounts</th>')+'</tr>';
    for(const p of a.periods||[]){const u=p.usage||{}, notes=[p.elapsed<p.days?`so far: ${esc(p.elapsed)} of ${esc(p.days)} d`:'',!openai&&p.covered<p.elapsed?`${esc(p.covered)} of ${esc(p.elapsed)} d recorded`:''].filter(Boolean);
      h+=`<tr><td>${date(p.start)} &ndash; ${date(p.end)}${notes.length?'<span class="sub">'+notes.join(' &middot; ')+'</span>':''}</td>`
        +`<td class="l" data-l="Plan">${(p.plans||[]).map(esc).join(' &rarr; ')}</td><td data-l="Price">${price(p.price)}</td>`
        +`<td data-l="Weekly use">${pct(p.used)}${p.used==null?'':'<span class="sub">busiest week '+pct(p.peak)+'</span>'}</td>`
        +`<td data-l="At its limit">${openai?'&ndash;':esc(p.limited_h)+' h<span class="sub">all accounts '+esc(p.blocked_h)+' h</span>'}</td>`
        +`<td data-l="$ equiv">${money(u.cost_usd)}<span class="sub">${p.price?((u.cost_usd||0)/p.price).toFixed(1)+'&times; the price':''}</span></td>`
        +(openai?'':`<td data-l="All accounts">${p.pool_used==null?'&ndash;':pct(p.pool_used)+(p.pool_used>100?' &#9888;':'')+' &middot; busiest week '+pct(p.pool_peak)+(p.whatif||[]).map(w=>`<span class="sub">on ${esc(w.plan)} (${w.price<0?'&minus;':'+'}$${esc(Math.abs(w.price))}/mo): ${pct(w.pool_used)} &middot; ${pct(w.pool_peak)}${w.pool_used>100?' &#9888;':''}</span>`).join('')}</td>`)+'</tr>'}
    return h+'</table>'}).join('')}
const GAP=2*H;  // a sample farther than this from a time does not stand for it; for archived ones, 1.5 archive steps
const gapAt=(l,t)=>t<l.archiveUntil?l.gap:GAP;
function codexWeek(q){return ['primary','secondary'].map(k=>q?.codex?.[k]).find(w=>w?.window_minutes===10080)}
const weekPassed=w=>w?.resets_at&&w.resets_at<=Date.now()/1000;  // reset since the last reading
function oaiSentence(name,p,line){
  const w=codexWeek(p.quotas), past=weekPassed(w), eta=line?.eta;
  if(!w) return `${esc(name)}: no weekly quota figure yet.`;
  // the projection's note says why there is none, as the Anthropic sentence does
  const end=[past?'the window has reset since the last reading':w.resets_at?'resets '+esc(when(w.resets_at)):'reset time unknown',
             line?.note&&esc(line.note)].filter((x,i,a)=>x&&a.indexOf(x)===i).join('; ');
  return `${esc(name)}: ${past?0:Math.round(w.used_percent||0)}% of the weekly quota used, `
    +(!past&&eta>Date.now()/1000+60&&eta<w.resets_at?`at the current rate runs out at <b>${esc(when(eta))}</b>, `:'')+end+'.'}
// [from,to] stretches at the limit, from [t, at the limit, reset]: each reading at it holds until the next reading or its reset
function atLimit(pts){
  const out=[];
  pts.forEach((q,i)=>{const b=Math.min(pts[i+1]?.[0]??q[0],q[2]??Infinity);
    if(!q[1]||b<=q[0]) return;
    if(out.at(-1)?.[1]===q[0]) out.at(-1)[1]=b; else out.push([q[0],b])});
  return out}
// The chart's lines in % of each provider's own weekly quota: Anthropic summed usage over summed
// limit, then each openai-siwc provider's Codex weekly window from the quota history. `cap` is the
// provider's weekly capacity in % of a Claude Max week: the summed account weights, or the provider's weight.
function weeklyLines(){
  const wk=ST.weekly||{}, pct=q=>[q[0],Math.min(100,q[1]/q[2]*100),q[2]-q[1]<=0.1,q[1],q[2]];  // the table also shows used and limit
  const names=Object.keys(ST.providers||{}).filter(n=>ST.providers[n].kind==='openai-siwc'), lines=[];
  const points=(wk.series||[]).filter(q=>q[2]>0).map(pct);
  if(points.length){const projection=(wk.projection||[]).filter(q=>q[2]>0).map(pct);
    lines.push({key:'anthropic',label:'Anthropic',gap:Math.max(GAP,1.5*(wk.archive_step||0)),archiveUntil:wk.archive_until??-Infinity,cap:wk.capacity||points.at(-1)[4],points,projection,limited:atLimit(points.concat(projection).map(q=>[q[0],q[2]]))})}
  const oai=names.map(n=>[n,(quotaHistory?.providers?.[n]||[]).find(s=>s.limit==='codex'&&s.minutes===10080)]).filter(([,s])=>s?.points?.length);
  for(const [n,s] of oai){const projection=(s.projection||[]).map(q=>[q[0],q[1]]), w=ST.providers[n].weight;
    lines.push({key:'openai',name:n,label:names.length>1?n:'OpenAI',gap:Math.max(GAP,1.5*(quotaHistory.archive_step||0)),archiveUntil:s.archive_until??-Infinity,cap:(Number.isFinite(w)&&w>0?w:1)*100,points:s.points.map(p=>[p[0],p[1]]),projection,eta:s.eta,note:s.note,
      limited:atLimit(s.points.map(p=>[p[0],p[1]>=100,p[2]]).concat(projection.map(q=>[q[0],q[1]>=100])))})}
  return {wk,names,lines};
}
function weeklyAt(l,t,now,i=1){  // field i at t: the projection interpolates; history takes the nearest sample within its gap
  const p=l.projection;
  if(p.length>1&&t>p[0][0]){
    for(let k=1;k<p.length;k++) if(t<=p[k][0]){const a=p[k-1],b=p[k]; return b[0]===a[0]?b[i]:a[i]+(b[i]-a[i])*(t-a[0])/(b[0]-a[0])}
    return null}
  if(t>now) return null;  // only a projection speaks for times after now
  let best=null;
  for(const q of l.points) if(Math.abs(q[0]-t)<=gapAt(l,q[0])&&(!best||Math.abs(q[0]-t)<Math.abs(best[0]-t))) best=q;
  return best&&best[i];
}
const pctText=v=>v==null?'–':Math.round(v)+'%';
const rangeShown=()=>range||(($('weekly').clientWidth||600)<600?'3 d':'7 d');
// The chart's history requests ask for its range plus a day, so a line reaches the left edge, or more once a pan or
// zoom reaches past that.
const MAX_DAYS=365, MIN_SPAN=3*H;
const loadedDays=()=>Math.min(MAX_DAYS,Math.max(RANGES[rangeShown()]+1,wantDays));
const daysQuery=()=>'?days='+loadedDays();
// Window maths: a window [x0,x1] kept inside [lo,hi] (the oldest reading to the end of the projection), at least
// MIN_SPAN wide. A zoom by k keeps time t where it is on screen.
function clampWindow([x0,x1],lo,hi){
  const span=Math.min(Math.max(x1-x0,MIN_SPAN),hi-lo);
  x0=Math.min(Math.max(x0,lo),hi-span);
  return [x0,x0+span]}
const panWindow=([x0,x1],dt,lo,hi)=>clampWindow([x0+dt,x1+dt],lo,hi);
function zoomWindow([x0,x1],k,t,lo,hi){
  const span=Math.min(Math.max((x1-x0)*k,MIN_SPAN),hi-lo), a=t-(t-x0)/(x1-x0)*span;
  return clampWindow([a,a+span],lo,hi)}
// Days to ask for so a window starting at x0 has its history, or 0 when the loaded days cover it or nothing older
// exists. Asks at least twice the loaded days, so a pan into the past fetches seldom.
function daysNeeded(x0,now,loaded,from){
  const covered=now-(loaded-1)*D;
  if(x0>=covered||from>=covered||loaded>=MAX_DAYS) return 0;
  return Math.min(MAX_DAYS,Math.max(Math.ceil((now-x0)/D)+1,2*loaded))}
// Band heights in px for capacities `caps` sharing `room`: proportional, none under `min`. Each band raised to
// the floor shrinks the others, which can push another under it, so repeat until none is. If the floors alone
// fill the room every band gets an equal share.
function bandHeights(caps,room,min){
  if(min*caps.length>=room) return caps.map(()=>room/caps.length);
  const floored=new Set();
  for(;;){
    const free=caps.reduce((a,c,i)=>floored.has(i)?a:a+c,0), left=room-min*floored.size;
    const h=caps.map((c,i)=>floored.has(i)?min:left*c/free), under=h.flatMap((x,i)=>x<min&&!floored.has(i)?[i]:[]);
    if(!under.length) return h;
    under.forEach(i=>floored.add(i))}}
function weekly(){
  const {wk,names,lines}=weeklyLines(), anth=lines.find(l=>l.key==='anthropic');
  const W=$('weekly').clientWidth||600, narrow=W<600, shown=rangeShown(), days=RANGES[shown];
  for(const [r,d] of Object.entries(RANGES)){const on=!view&&r===shown, b=$('wk-r'+d); b.className=on?'on':''; b.setAttribute('aria-pressed',String(on))}
  let text=(anth?sentence(wk,wk.series.at(-1)[0]):'')+names.map(n=>`<div class="sentence">${oaiSentence(n,ST.providers[n],lines.find(l=>l.name===n))}</div>`).join('');
  if(names.length&&!lines.some(l=>l.key==='openai'))
    text+=`<div class="muted small">${quotaHistory?'No OpenAI weekly history yet':quotaHistoryFailed?'OpenAI history unavailable':'Loading OpenAI history…'}</div>`;
  if(!lines.length) return text+'<div class="muted">collecting data</div>';
  // Fit the container: the chosen range back from the first reading on, and the projection up to that range or 7.5
  // days ahead; or the panned and zoomed window, kept between the first reading and the end of the projection.
  const Hh=narrow?240:320, L=40, R=narrow?8:12, T=24, B=26, SEP=14;
  const now=wk.series?.length?wk.series.at(-1)[0]:quotaHistory.as_of, projected=lines.filter(l=>l.projection.length>1),
    end=Math.max(now,...projected.map(l=>l.projection.at(-1)[0]));
  const from=Math.min(...[wk.history_from,quotaHistory?.history_from,...lines.map(l=>l.points[0][0])].filter(Number.isFinite));
  const lo=Math.min(now-H,Math.max(from,now-(MAX_DAYS-1)*D)), hi=Math.max(now+1,Math.min(end,now+7.5*D));
  $('wk-range').title='History since '+day(from);
  const [x0,x1]=view?clampWindow(view,lo,hi):[Math.max(now-days*D,lo),Math.max(now+1,Math.min(end,now+Math.min(days,7.5)*D))];
  if(view) view=[x0,x1];  // clamped stays clamped: a later, longer projection does not move it back
  // Shown, not only as a hover title, when the history is shorter than the range.
  $('wk-since').textContent=!view&&from>now-days*D+H?'since '+day(from):'';
  // One band per provider, OpenAI at the bottom and Anthropic above, each as tall as its weekly capacity, so
  // equal heights are equal quota; within a band 0 to 100% of that provider's own limit.
  // Too many bands for 24 px each and the gaps: floors and gaps shrink together.
  const stack=lines.filter(l=>l.key==='openai').concat(anth||[]), n=stack.length;
  const k=Math.min(1,(Hh-T-B)/(24*n+SEP*(n-1))), sep=SEP*k, heights=bandHeights(stack.map(l=>l.cap),Hh-T-B-sep*(n-1),24*k);
  let bottom=Hh-B;
  stack.forEach((l,i)=>{l.h=heights[i]; l.bottom=bottom; l.top=bottom-l.h; bottom=l.top-sep});
  const X=t=>L+(W-L-R)*(t-x0)/(x1-x0), Y=(v,l)=>l.bottom-v*l.h/100, f=n=>n.toFixed(1);
  const times=new Set();
  for(const l of lines) for(const q of l.points) if(q[0]>=x0&&q[0]<=x1) times.add(q[0]);
  // hover stops along the projection, on absolute 3 h marks so a refresh with a later now keeps them
  if(projected.length) for(let t=Math.ceil(Math.max(now,x0)/(3*H))*3*H;t<=x1;t+=3*H) times.add(t);
  WK={W,L,R,X,x0,x1,lo,hi,from,now,days,lines,times:[...times].sort((a,b)=>a-b)};
  if(showTable){  // the chart's window, in rows coarser for longer ones; Anthropic also in absolute terms
    const back=(Math.min(x1,now)-x0)/D, step=(back<=3.01?3:back<=7.01?6:back<=14.01?12:24*Math.ceil(back/31.01))*H;
    const cells=(l,t,u=weeklyAt(l,t,now,3))=>`<td>${pctText(weeklyAt(l,t,now))}</td>`
      +(l===anth?`<td>${u==null?'–':pctText(u)+' of '+pctText(weeklyAt(l,t,now,4))}</td>`:'');
    let h='<table><tr><th>Time</th>'+lines.map(l=>`<th>${esc(l.label)} %</th>`+(l===anth?'<th>Anthropic used</th>':'')).join('')+'</tr>';
    for(let t=Math.ceil(Math.max(x0,Math.min(...lines.map(l=>l.points[0][0])))/step)*step;t<=x1;t+=step)
      h+=`<tr><td>${esc(dayHour(t))}${t>now?' (projected)':''}</td>`+lines.map(l=>cells(l,t)).join('')+'</tr>';
    return text+h+'</table>'}
  // Hatched while every Anthropic account is at its weekly limit (red, 45°) or an OpenAI provider at 100% (blue, 135°).
  const band=(l,[a,b])=>{a=Math.max(a,x0); b=Math.min(b,x1);
    return a<b?`<rect class="limit-band ${l.key}" x="${f(X(a))}" y="${f(l.top)}" width="${f(X(b)-X(a))}" height="${f(l.h)}" fill="url(#wk-hatch-${l.key})"/>`:''};
  const bands=lines.flatMap(l=>l.limited.map(r=>band(l,r))).join(''), hatched=k=>bands.includes(`limit-band ${k}"`);
  const pattern=(key,angle)=>`<pattern id="wk-hatch-${key}" width="6" height="6" patternUnits="userSpaceOnUse" patternTransform="rotate(${angle})"><rect width="1.5" height="6" fill="var(--${key})" opacity=".55"/></pattern>`;
  let s=`<svg width="${W}" height="${Hh}" viewBox="0 0 ${W} ${Hh}" role="img" aria-label="Weekly quota used, % of each provider's quota, one band per provider">`
    +`<defs><clipPath id="wk-clip"><rect x="${L}" y="0" width="${W-L-R}" height="${Hh}"/></clipPath>`
    +pattern('anthropic',45)+pattern('openai',135)+'</defs>'
    +(now<x1?`<rect x="${f(Math.max(L,X(now)))}" y="${T}" width="${f(X(x1)-Math.max(L,X(now)))}" height="${Hh-T-B}" fill="#fff" opacity=".025"/>`:'');
  // Each band: its baseline, 50% when there is room, and its limit in the provider's colour.
  // A band squeezed under 24 px labels only its limit, so labels stay 12 px apart.
  for(const l of stack) for(const v of l.h>=40?[0,50,100]:[0,100]){const y=f(Y(v,l));
    s+=`<line class="${v===100?'limit':v?'grid':'base'} ${l.key}" x1="${L}" x2="${W-R}" y1="${y}" y2="${y}" stroke="${v===100?`var(--${l.key})`:`var(${v?'--grid':'--axis'})`}"${v===100?' opacity=".7"':''}/>`
      +(v===100||l.h>=23.9?`<text x="${L-6}" y="${f(Y(v,l)+4)}" text-anchor="end">${v}%</text>`:'')}
  // 3 to 5 date labels at least 64 px apart; a centred label needs about 20 px on each side. Under two days, hours.
  const hours=x1-x0<2*D&&[1,2,3,6,12].find(h=>h*H*(W-L-R)/(x1-x0)>=64), d=new Date(x0*1000);
  const step=Math.max(1,Math.ceil((x1-x0)/D/5),Math.ceil(64*(x1-x0)/D/(W-L-R)));
  if(hours) d.setMinutes(60,0,0); else d.setHours(24,0,0,0);
  for(;d/1000<x1;hours?d.setHours(d.getHours()+1):d.setDate(d.getDate()+step)){const x=X(d/1000);
    if(hours&&d.getHours()%hours) continue;
    const label=d.getHours()?d.toLocaleTimeString([],{hour:'numeric',minute:'2-digit'}):day(d/1000);
    if(x>=L&&x<=W-22) s+=`<text class="date" x="${f(x)}" y="${Hh-8}" text-anchor="middle">${esc(label)}</text>`}
  if(now>=x0&&now<=x1) s+=`<line class="now-line" x1="${f(X(now))}" x2="${f(X(now))}" y1="${T}" y2="${Hh-B}" stroke="var(--ink2)" opacity=".5"/>`
    +`<text x="${f(X(now))}" y="${T-8}" text-anchor="${X(now)>W-R-16?'end':'middle'}">now</text>`;
  if(X(x1)-Math.max(L,X(now))>90) s+=`<text x="${W-R}" y="${T-8}" text-anchor="end">projected</text>`;
  const path=(pts,l,joined)=>pts.map((q,i)=>(i&&(joined||q[0]-pts[i-1][0]<=gapAt(l,pts[i-1][0]))?'L':'M')+f(X(q[0]))+','+f(Y(q[1],l))).join('');
  s+='<g clip-path="url(#wk-clip)">'+bands;
  for(const l of lines){
    const pts=l.points.filter(q=>q[0]>=x0-l.gap&&q[0]<=x1+l.gap), c=`var(--${l.key})`;
    s+=`<path class="line ${l.key}" d="${path(pts,l)}" fill="none" stroke="${c}" stroke-width="2" stroke-linejoin="round" stroke-linecap="round"/>`;
    // a reading with no neighbour within its gap draws no line: give it a dot
    for(const q of pts.filter((q,i)=>!(i&&q[0]-pts[i-1][0]<=gapAt(l,pts[i-1][0]))&&!(i<pts.length-1&&pts[i+1][0]-q[0]<=gapAt(l,q[0]))))
      s+=`<circle cx="${f(X(q[0]))}" cy="${f(Y(q[1],l))}" r="3" fill="${c}"/>`;
    if(l.projection.length>1) s+=`<path class="proj ${l.key}" d="${path(l.projection,l,true)}" fill="none" stroke="${c}" stroke-width="2" stroke-dasharray="6 5"/>`;
  }
  s+='</g>';
  // The latest value next to each line's end dot, bottom-right so it clears the line coming in from the left
  // (left of the dot at the plot's right edge). Labels that would overlap stack in the order of their dots; one
  // that would fall below its band goes top-right. The legend names the lines. A weekly window that passed since its
  // last reading shows no stale value.
  const ends=[];
  for(const l of lines){const q=l.points.at(-1); if(q[0]<x0||q[0]>x1) continue;
    const x=X(q[0]), y=Y(q[1],l), label=Math.round(q[1])+'%', w=label.length*7, right=x+6+w<=W-R;
    s+=`<circle cx="${f(x)}" cy="${f(y)}" r="4" fill="var(--${l.key})" stroke="var(--surface)" stroke-width="2"/>`;
    if(!(l.name&&weekPassed(codexWeek(ST.providers[l.name].quotas)))) ends.push({x,y,label,w,right,lx:right?x+6:x-6-w,ly:y+16,floor:l.bottom,ceil:l.top+11})}
  const byY=[...ends].sort((a,b)=>a.y-b.y), overlapX=(a,b)=>a.lx<b.lx+b.w&&b.lx<a.lx+a.w;
  byY.forEach((e,i)=>{for(const k of byY.slice(0,i)) if(overlapX(e,k)) e.ly=Math.max(e.ly,k.ly+14)});
  for(let i=byY.length-1;i>=0;i--){const e=byY[i], cap=Math.min(e.floor,...byY.slice(i+1).filter(k=>overlapX(e,k)).map(k=>k.ly-14));
    if(e.ly>cap) e.ly=Math.max(e.ceil,Math.min(cap,e.y-8))}  // above the dot, but not above its band
  for(const e of ends) s+=`<text class="lbl" x="${f(e.right?e.lx:e.x-6)}" y="${f(e.ly)}" text-anchor="${e.right?'start':'end'}">${e.label}</text>`;
  s+=`<line class="crosshair" x1="0" x2="0" y1="${T}" y2="${Hh-B}" stroke="var(--ink)" opacity="0"/></svg>`;
  const keys=lines.map(l=>`<span><span class="key" style="border-color:var(--${l.key})"></span>${esc(l.label)}</span>`);
  if(projected.length) keys.push('<span><span class="key dash" style="border-color:var(--muted)"></span>Projected</span>');
  if(hatched('anthropic')) keys.push('<span><span class="key band anthropic"></span>Every Anthropic account at its limit</span>');
  if(hatched('openai')) keys.push(`<span><span class="key band openai"></span>${names.length>1?'An OpenAI provider':'OpenAI'} at 100%</span>`);
  return text+(keys.length?`<div class="legend">${keys.join('')}</div>`:'')
    +`<div class="wk" id="wk-plot" tabindex="0" aria-label="Weekly chart: left and right arrows move, + and - zoom">${s}</div>`}
function sentence(p,now){
  const rate=p.rate_per_day==null?'':`at the current rate (${p.rate_per_day}% of a weekly quota per day), `;
  if(p.eta) return `<div class="sentence">Anthropic: ${rate}every account ${p.eta<=now+60?'is at 100% now':'is spent at <b>'+esc(when(p.eta))+'</b>'}; quota returns at ${esc(when(p.back))} when ${esc(p.back_account)} resets.</div>`;
  return `<div class="sentence">Anthropic: ${p.note?esc(p.note):rate+'no shortfall in the next 7.5 days.'}</div>`}
function bindTooltip(chart,crosshair,tip,findPoint,format,selected){
  const svg=chart.querySelector('svg');
  let selection=null, tap=null;
  function hide(){
    selection=null; tip.style.display='none'; crosshair.setAttribute('opacity','0');
  }
  function show(found,pointerType){
    if(!found){hide(); return}
    const [point,x]=found, r=svg.getBoundingClientRect(), bounds=chart.getBoundingClientRect();
    if(r.left+x<bounds.left-1||r.left+x>bounds.right+1){hide(); return}
    selection={time:point[0],pointerType};
    crosshair.setAttribute('x1',x); crosshair.setAttribute('x2',x); crosshair.setAttribute('opacity','.6');
    const [title,rows]=format(point);
    tip.replaceChildren();
    const head=document.createElement('div'); head.className='muted'; head.textContent=title; tip.append(head);
    for(const [label,value,color] of rows){
      const row=document.createElement('div'), a=document.createElement('span'), b=document.createElement('span');
      row.className='row'; b.className='v'; b.textContent=value; a.textContent=label;
      if(color){const key=document.createElement('span'); key.className='key'; key.style.borderColor=color; a.prepend(key)}
      row.append(a,b); tip.append(row);
    }
    const c=(tip.offsetParent||tip.parentNode).getBoundingClientRect(), px=r.left+x-c.left;
    tip.style.pointerEvents=pointerType==='touch'?'auto':'none';
    tip.style.display='block'; tip.style.top=(r.top-c.top+8)+'px';
    const left=px+16+tip.offsetWidth>c.width?px-16-tip.offsetWidth:px+16;
    tip.style.left=Math.max(8,Math.min(c.width-8-tip.offsetWidth,left))+'px';
  }
  function select(e){
    const r=svg.getBoundingClientRect();
    show(findPoint(e.clientX-r.left,e.clientY-r.top),e.pointerType);
  }
  const moved=e=>Math.hypot(e.clientX-tap.x,e.clientY-tap.y)>8;
  chart.onpointerdown=e=>{
    if(e.pointerType!=='touch') select(e);
    else if(e.isPrimary!==false) tap={id:e.pointerId,x:e.clientX,y:e.clientY};
  };
  chart.onpointermove=e=>{
    if(e.pointerType!=='touch') select(e);
    else if(tap&&e.pointerId===tap.id&&moved(e)){tap=null; hide()}
  };
  chart.onpointerup=e=>{
    if(!tap||e.pointerId!==tap.id) return;
    if(moved(e)) hide(); else select(e);
    tap=null;
  };
  chart.onpointercancel=()=>{tap=null; hide()};
  chart.onpointerleave=e=>{if(e.pointerType!=='touch') hide()};
  tip.onclick=hide;
  if(selected) show(findPoint(null,null,selected.time),selected.pointerType); else hide();
  return ()=>selection;
}
function refreshWeekly(){
  const selected=weeklySelection&&weeklySelection(), tip=$('tip'), focused=document.activeElement?.id==='wk-plot';
  WK=null;
  $('weekly').innerHTML=weekly();
  const plot=$('wk-plot');
  if(!plot||!WK){tip.style.display='none'; weeklySelection=null; return}
  if(focused) plot.focus({preventScroll:true});  // the redraw replaced it: keep the keys working, not the scroll
  askMore();
  const {W,L,R,X,x0,x1,now,lines,times}=WK;
  weeklySelection=bindTooltip(plot,plot.querySelector('.crosshair'),tip,(x,y,t)=>{
    // the pointer's time, or a restored selection's, moves to the nearest time with readings
    const time=t??x0+(x-L)*(x1-x0)/(W-L-R), near=times.reduce((a,b)=>Math.abs(b-time)<Math.abs(a-time)?b:a,times[0]);
    return near==null?null:[[near],X(near)];
  },([t])=>[expiry(t)+(t>now?' · projected':''),lines.map(l=>[l.label,pctText(weeklyAt(l,t,now)),`var(--${l.key})`])],selected);
}
$('tbl').onclick=()=>{showTable=!showTable; $('tbl').textContent=showTable?'Chart':'Table'; refresh()};
$('period').onclick=e=>{const p=e.target.dataset&&e.target.dataset.p; if(p){period=p; refresh()}};
$('wk-range').onclick=e=>{const r=e.target.dataset&&e.target.dataset.r;
  if(r){range=r; try{localStorage.setItem('claude-rotate.weekly-range',r)}catch(err){} resetView(); refresh(); refreshQuotaHistory()}};
// A window reaching past the loaded history asks for more, once it has been still for 400 ms; meanwhile it draws
// what it has.
function askMore(){
  const need=daysNeeded(WK.x0,WK.now,loadedDays(),WK.from);
  if(!need) return;
  moreDays=need; clearTimeout(moreTimer);  // each move starts the 400 ms again
  moreTimer=setTimeout(()=>{wantDays=Math.max(wantDays,moreDays); moreDays=0; refresh(); refreshQuotaHistory()},400)}
// Pan and zoom, no inertia: a drag (mouse or one finger) pans, the wheel or a pinch zooms around the pointer, a double
// click or tap returns to the range; with the chart focused the arrow keys pan and + and - zoom. Bound once on the
// container, which redraws keep, with the pointer captured on it once a drag starts.
let drawQueued=false;
function setView(w){view=w; if(drawQueued) return; drawQueued=true;
  (window.requestAnimationFrame||(f=>f()))(()=>{drawQueued=false; refreshWeekly()})}
function resetView(){view=null; wantDays=moreDays=0; clearTimeout(moreTimer); refreshWeekly()}
const shown=()=>view||[WK.x0,WK.x1];
const plotX=x=>{const r=$('wk-plot').querySelector('svg').getBoundingClientRect(); return x-r.left};
const timeAt=(x,[x0,x1]=shown())=>x0+(plotX(x)-WK.L)*(x1-x0)/(WK.W-WK.L-WK.R);
const touches=new Map();
let drag=null, pinch=null, lastTap=null;
function onPlot(e){return WK&&e.target?.closest?.('#wk-plot')}
$('weekly').addEventListener('pointerdown',e=>{
  if(!onPlot(e)||e.button>0) return;
  touches.set(e.pointerId,e.clientX);
  drag=touches.size===1?{id:e.pointerId,x:e.clientX,w:shown(),moved:false}:null;
  if(touches.size===2) for(const id of touches.keys()) try{$('weekly').setPointerCapture(id)}catch(err){}
  pinch=null});
$('weekly').addEventListener('pointermove',e=>{
  if(!touches.has(e.pointerId)) return;
  if(e.pointerType==='mouse'&&!e.buttons){touches.delete(e.pointerId); drag=null; return}  // released outside the page
  touches.set(e.pointerId,e.clientX);
  if(touches.size>=2){  // the time under the fingers' midpoint stays under it; their spread sets the zoom
    const [a,b]=[...touches.values()], mid=(a+b)/2, spread=Math.max(20,Math.abs(a-b));
    if(pinch){const w=shown(), t=timeAt(pinch.mid,w), span=(w[1]-w[0])*pinch.spread/spread;
      const start=t-(plotX(mid)-WK.L)*span/(WK.W-WK.L-WK.R); setView(clampWindow([start,start+span],WK.lo,WK.hi))}
    pinch={mid,spread}; return}
  if(!drag||e.pointerId!==drag.id) return;
  if(!drag.moved){if(Math.abs(e.clientX-drag.x)<=8) return;
    drag.moved=true; try{$('weekly').setPointerCapture(e.pointerId)}catch(err){}
    weeklySelection=null; $('tip').style.display='none'}
  const [x0,x1]=drag.w;
  setView(panWindow(drag.w,-(e.clientX-drag.x)*(x1-x0)/(WK.W-WK.L-WK.R),WK.lo,WK.hi))});
for(const type of ['pointerup','pointercancel']) $('weekly').addEventListener(type,e=>{
  if(!touches.delete(e.pointerId)) return;
  if(touches.size<2) pinch=null;
  if(type==='pointerup'&&e.pointerType!=='mouse'&&drag&&!drag.moved&&e.pointerId===drag.id){  // a tap: a second one soon after resets
    if(lastTap&&e.timeStamp-lastTap.t<350&&Math.abs(e.clientX-lastTap.x)<30){lastTap=null; resetView()}
    else lastTap={t:e.timeStamp,x:e.clientX}}
  if(!drag||e.pointerId===drag.id) drag=null});
$('weekly').addEventListener('dblclick',e=>{if(onPlot(e)) resetView()});
$('weekly').addEventListener('wheel',e=>{
  if(!onPlot(e)) return;
  e.preventDefault();
  const unit=e.deltaMode===1?16:e.deltaMode===2?400:1, dx=e.deltaX*unit, dy=e.deltaY*unit, w=shown();
  if(Math.abs(dx)>Math.abs(dy)) setView(panWindow(w,dx*(w[1]-w[0])/(WK.W-WK.L-WK.R),WK.lo,WK.hi));
  else setView(zoomWindow(w,Math.exp(dy*0.002),timeAt(e.clientX,w),WK.lo,WK.hi))},{passive:false});
$('weekly').addEventListener('keydown',e=>{
  if(!WK||e.target.id!=='wk-plot'||e.altKey||e.ctrlKey||e.metaKey) return;
  const w=shown(), span=w[1]-w[0], move={ArrowLeft:-0.1,ArrowRight:0.1}[e.key], zoom={'+':0.8,'=':0.8,'-':1.25,'_':1.25}[e.key];
  if(move) setView(panWindow(w,move*span,WK.lo,WK.hi));
  else if(zoom) setView(zoomWindow(w,zoom,(w[0]+w[1])/2,WK.lo,WK.hi));
  else return;
  e.preventDefault()});
// (i) buttons: each shows or hides its section's explanation, which is also its hover title.
for(const k of ['weekly','rates','billing','costs','resets','keys','gateway']){let open=false; const b=$('i-'+k);
  b.title=$('h-'+k).textContent;
  b.onclick=()=>{open=!open; $('h-'+k).hidden=!open; b.setAttribute('aria-expanded',String(open))}}
const eligible=a=>Object.entries(a.eligible_by_family||{}).filter(([,ok])=>ok).map(([f])=>f);
function confirmWrite(path,body,yes,text,then){
  PENDING={path,body,then}; $('cf-yes').textContent=yes; $('cf-text').innerHTML=text;
  $('cf-err').textContent=''; $('confirm').showModal()}
$('pills').onclick=$('accounts').onclick=e=>{const b=e.target.closest&&e.target.closest('button[data-sw],button[data-auto]'); if(!b||b.disabled) return;
  const body=b.dataset.auto?{auto:true}:{account:b.dataset.sw};
  if(b.dataset.fam) body.family=b.dataset.fam;
  const fams=body.family?[body.family]:eligible(ST.accounts[body.account]||{});
  confirmWrite('/rotate/switch',body,'Switch',body.auto?`Resume the ${esc(ST.strategy)} strategy for both family routes?`
    :`Prefer <b>${esc(body.account)}</b> for ${fams.map(familyLabel).join(' and ')} automatic traffic${body.family?' only':''}? The preference lasts until a switch threshold or quota limit is reached, or the account is disabled.`)};
$('cf-no').onclick=()=>$('confirm').close();
$('cf-yes').onclick=async()=>{$('cf-yes').disabled=true;
  // A list of bodies is one confirmed change sent in order; it stops at the first refusal.
  const bodies=Array.isArray(PENDING.body)?PENDING.body:[PENDING.body];
  try{let r;
    for(const [i,body] of bodies.entries()){r=await panelWrite(PENDING.path,body);
      if(!r.ok){$('cf-err').textContent=(r.data.error??'error '+r.status)+(i?' (the steps before it were saved)':''); if(i)refresh(); return}}
    $('confirm').close(); (PENDING.then||refresh)(r.data)}
  catch(err){$('cf-err').textContent='request failed'} finally{$('cf-yes').disabled=false}};
const RESET_TYPES={'5h':'5h','weekly':'weekly','fable':'Fable'};
function expiry(ts){return new Date(ts*1000).toLocaleString([],{weekday:'short',day:'numeric',month:'short',hour:'2-digit',minute:'2-digit'})}
const resetName=r=>`${RESET_TYPES[r.type]||r.type} reset of ${r.target}`;
function renderResets(st){
  const rows=st.usage_resets||[], now=Date.now()/1000;
  const left=r=>{const s=r.expires_at-now, c=s<600?'crit':s<7200?'warn':'ink2';
    return `<span style="color:var(--${c})">${s>0?'in '+esc(dur(s)):'now'}</span>`};
  const state=r=>r.status==='pending'?left(r):r.status==='applied'?'applied'+(r.applied_at?' '+esc(when(r.applied_at)):''):'expired unused';
  $('resets').innerHTML=rows.length?'<tr><th>Target</th><th class="l">Type</th><th class="l">Expires</th><th class="l">Status</th><th class="l">Note</th><th></th></tr>'
    +rows.map(r=>`<tr class="${r.status==='pending'?'':'removed'}"><td><b>${esc(r.target)}</b><span class="sub">${r.kind==='claude'?'Claude':'Codex'}</span></td>`
      +`<td class="l" data-l="Type">${esc(RESET_TYPES[r.type]||r.type)}</td><td class="l" data-l="Expires">${esc(expiry(r.expires_at))}</td>`
      +`<td class="l" data-l="Status">${state(r)}</td><td class="l" data-l="Note">${esc(r.note||'')}</td><td>`
      +(r.status!=='applied'?`<button class="linkbtn" data-reset-apply="${esc(r.id)}">Mark applied</button> `:'')
      +`<button class="linkbtn" data-reset-delete="${esc(r.id)}">Delete</button></td></tr>`).join('')
    :'<tr><td class="muted">No usage resets recorded</td></tr>';
  const targets=Object.entries(st.reset_targets||{}), select=$('reset-target'), keep=select.value;
  const options=targets.map(([n,k])=>`<option value="${esc(n)}">${esc(n)} (${k==='claude'?'Claude':'Codex'})</option>`).join('');
  if(select.innerHTML!==options){select.innerHTML=options; if(targets.some(([n])=>n===keep))select.value=keep}
  $('reset-warning').textContent=[st.panel_pin_configured===false
    ?'Panel changes need a panel PIN code: run sudo claude-rotate-admin set-panel-pin.':'',st.usage_resets_unsaved
    ?'Changes are in memory only, not saved to usage_resets.json: they are lost if the gateway restarts. Check the data disk.':'',
    st.reset_reminders_enabled===false
    ?'No reminders will be sent: configure alerts.webhook, and add reset_expiring to its events list if it has one.':''
  ].filter(Boolean).join(' ');
}
$('resets').onclick=e=>{const b=e.target.closest&&e.target.closest('button[data-reset-apply],button[data-reset-delete]'); if(!b) return;
  const apply=b.dataset.resetApply!=null, id=apply?b.dataset.resetApply:b.dataset.resetDelete;
  const r=(ST.usage_resets||[]).find(r=>r.id===id); if(!r) return;
  const what=`the ${esc(resetName(r))}, expiring ${esc(expiry(r.expires_at))}`;
  if(apply) confirmWrite('/rotate/resets/applied',{id,confirm:true},'Mark applied',
    `Mark ${what}, as applied? Apply it in Claude or Codex settings first.`);
  else confirmWrite('/rotate/resets/delete',{id,confirm:true},'Delete',`Delete ${what}?`)};
$('reset-add').onclick=async()=>{
  const value=$('reset-expires').value, expires=value?new Date(value).getTime()/1000:NaN, note=$('reset-note').value.trim();
  if(!isFinite(expires)){$('reset-error').textContent='Pick when the reset expires.'; return}
  const body={target:$('reset-target').value,type:$('reset-type').value,expires_at:expires};
  if(note) body.note=note;
  $('reset-add').disabled=true;
  try{const r=await panelWrite('/rotate/resets',body), stored=r.status===500&&r.data.reason==='storage';
    // Recorded in memory but not saved is still recorded: clear the form so a second click adds no duplicate.
    if(r.ok||stored){$('reset-error').textContent=stored?r.data.error:''; $('reset-expires').value=''; $('reset-note').value=''; refresh()}
    else $('reset-error').textContent=r.data.error??'error '+r.status}
  catch(err){$('reset-error').textContent='request failed'} finally{$('reset-add').disabled=false}};
let pinDevice;
const pinMode=()=>$('pin-mode').value;
const wantsPin=()=>['strict','fallback'].includes(pinMode());
$('pin-mode').onchange=()=>{$('pin-target').hidden=!wantsPin()};
$('devices').onclick=e=>{
  const b=e.target.closest&&e.target.closest('button[data-pin],button[data-access],button[data-revoke]');
  if(!b)return;
  if(b.dataset.access!=null)return openAccess(b.dataset.access);
  if(b.dataset.revoke!=null)return confirmWrite('/rotate/access',{action:'remove_device',device:b.dataset.revoke,confirm:true},
    'Revoke',`Revoke the key of <b>${esc(b.dataset.revoke)}</b>? Its next request is refused.`);
  pinDevice=b.dataset.pin;
  const {account_pin:pin,source}=ST.device_pins[pinDevice];
  $('pin-title').textContent='Claude routing for '+pinDevice;
  $('pin-error').textContent='';
  $('pin-mode').value=source==='runtime'?(pin?pin.mode:'auto'):'use_config';
  $('pin-account').innerHTML=Object.entries(ST.pin_targets||{}).map(([name,available])=>
    `<option value="${esc(name)}">${esc(name)}${available?'':' (unavailable)'}</option>`).join('');
  $('pin-account').value=pin?pin.account:Object.keys(ST.pin_targets||{})[0];
  $('pin-mode').onchange();
  $('pin-form').showModal();
};
$('pin-cancel').onclick=()=>$('pin-form').close();
$('pin-save').onclick=async()=>{
  $('pin-save').disabled=true;
  const mode=pinMode(), payload={device:pinDevice};
  if(mode==='use_config')payload.use_config=true;
  else payload.account_pin=wantsPin()?{mode,account:$('pin-account').value}:null;
  try{
    const r=await panelWrite('/rotate/device-pin',payload);
    if(r.ok){$('pin-form').close(); refresh()}
    else $('pin-error').textContent=r.data.error??'error '+r.status;
  }catch(err){$('pin-error').textContent='request failed'}finally{$('pin-save').disabled=false}
};
let refreshSent=0, refreshShown=0;  // an answer older than the one on screen is dropped (it may hold another range)
// Devices, grants, pins and API keys: /rotate/access, applied at once and saved in access.json.
let ROSTER={}, accessDevice=null, DEVICE_GRANTS=[], ACCESS_GRANTS=[], ACCESS_KEY_PROVIDERS=[];
const KEY_LABELS={anthropic:'Anthropic',openai:'OpenAI',openrouter:'OpenRouter'};
let KEY_ORIGINS={}, KEY_SET_OPTIONS=null, KEY_PROVIDER_OPTIONS=null, KEY_SET_WANTED=null, KEY_FILLED={url:false,name:false};
const checkedOf=(prefix,names)=>names.filter((n,i)=>$(prefix+i).checked);
const ACCOUNT_PIN=p=>p?p.account+'|'+p.mode:'';
function renderAdmin(st,roster){
  ROSTER=roster;
  const names=st.grantable_providers||['anthropic'];
  if(DEVICE_GRANTS.join()!==names.join()){DEVICE_GRANTS=names;
    $('device-grants').innerHTML=names.map((n,i)=>`<label class="small"><input type="checkbox" id="device-grant-${i}"${n==='anthropic'?' checked':''}> ${esc(n)}</label>`).join(' ')}
  const sets=Object.entries(st.api_key_sets||{});
  $('restart').hidden=st.restart_available===false;
  if(st.restart_available===false)$('restart-state').textContent='Not available: no systemd or launchd would start the gateway again.';
  $('key-sets').innerHTML=sets.length?'<tr><th>Set</th><th class="l">Provider</th><th class="l">Keys, in order</th></tr>'
    +sets.map(([set,s])=>`<tr><td><b>${esc(set)}</b></td><td class="l" data-l="Provider">${esc(s.provider)}${s.upstream&&s.upstream!==(st.api_key_providers||{})[s.provider]?'<span class="sub">'+esc(s.upstream)+'</span>':''}</td><td class="l" data-l="Keys">`
      +s.keys.map((k,i)=>`<span class="sub">${i+1}. ${esc(k)}${s.unavailable.includes(k)?' (unavailable)':s.rejected.includes(k)?' (rejected)':''} <button class="linkbtn" data-key-set="${esc(set)}" data-key="${esc(k)}" aria-label="Remove ${esc(k)} from ${esc(set)}">Remove</button></span>`).join('')+'</td></tr>').join('')
    :'<tr><td class="muted">No API key sets</td></tr>';
  KEY_ORIGINS=st.api_key_providers||{};
  const setOptions=sets.map(([n])=>`<option value="${esc(n)}">${esc(n)}</option>`).join('')+'<option value="">New set&hellip;</option>';
  if(KEY_SET_OPTIONS!==setOptions){
    const want=KEY_SET_WANTED??(KEY_SET_OPTIONS===null?(sets[0]?.[0]??''):$('key-set').value);
    $('key-set').innerHTML=setOptions; KEY_SET_OPTIONS=setOptions; KEY_SET_WANTED=null;
    $('key-set').value=Object.hasOwn(st.api_key_sets||{},want)?want:''}
  const providerOptions=Object.keys(KEY_ORIGINS).map(p=>`<option value="${esc(p)}">${esc(KEY_LABELS[p]||p)}</option>`).join('')
    +'<option value="">Other (OpenAI-compatible)&hellip;</option>';
  if(KEY_PROVIDER_OPTIONS!==providerOptions){
    const keep=KEY_PROVIDER_OPTIONS===null?(Object.keys(KEY_ORIGINS)[0]??''):$('key-provider').value??'';
    $('key-provider').innerHTML=providerOptions; KEY_PROVIDER_OPTIONS=providerOptions;
    $('key-provider').value=keep===''||Object.hasOwn(KEY_ORIGINS,keep)?keep:''}
  keyForm();
}
// The API key form: an existing set shows its provider and URL read-only; a new set on a
// known provider shows the fixed URL, disabled; only Other takes a provider name and a URL.
function keyForm(){
  const set=(ST.api_key_sets||{})[$('key-set').value], prov=$('key-provider'), name=$('key-provider-name'), url=$('key-upstream');
  $('key-set-name').hidden=!!set; prov.disabled=!!set;
  if(set)prov.value=Object.hasOwn(KEY_ORIGINS,set.provider)?set.provider:'';
  const other=prov.value==='';
  name.hidden=!other; name.disabled=!!set; url.disabled=!!set||!other;
  if(set){name.value=other?set.provider:''; url.value=set.upstream||KEY_ORIGINS[set.provider]||''; KEY_FILLED={url:true,name:other}}
  else if(!other){url.value=keyPeerURL(prov.value); KEY_FILLED.url=true}
  else{if(KEY_FILLED.url)url.value=''; if(KEY_FILLED.name)name.value=''; KEY_FILLED={url:false,name:false}}
}
// Sets on one provider path share an upstream: a new set takes the one already stored there.
function keyPeerURL(provider){const peer=Object.values(ST.api_key_sets||{}).find(s=>s.provider===provider); return peer?.upstream||KEY_ORIGINS[provider]}
$('key-set').onchange=keyForm; $('key-provider').onchange=keyForm;
$('device-add').onclick=async()=>{
  const device=$('device-name').value.trim(), providers=checkedOf('device-grant-',DEVICE_GRANTS);
  if(!device||!providers.length){$('device-error').textContent='Name the device and pick at least one provider.'; return}
  $('device-error').textContent='';
  confirmWrite('/rotate/access',{action:'add_device',device,providers},'Add device',
    `Add device <b>${esc(device)}</b> with a new key reaching ${providers.map(esc).join(', ')}? The key is shown once.`,
    data=>{$('device-name').value=''; $('device-new-lines').textContent=data.lines.join('\\n'); $('device-new').hidden=false; refresh()})};
$('device-new-done').onclick=()=>{$('device-new-lines').textContent=''; $('device-new').hidden=true};
function openAccess(name){
  const d=ROSTER[name]; if(!d)return;
  accessDevice=name;
  $('access-title').textContent='Access of '+name; $('access-error').textContent='';
  ACCESS_GRANTS=ST.grantable_providers||[];
  $('access-grants').innerHTML=ACCESS_GRANTS.map((n,i)=>`<label class="small" style="display:inline;margin:0 8px 0 0"><input type="checkbox" id="access-grant-${i}"${d.providers.includes(n)?' checked':''}> ${esc(n)}</label>`).join('');
  $('access-pin').innerHTML='<option value="">Automatic</option>'+Object.keys(ST.pin_targets||{}).flatMap(a=>['strict','fallback'].map(m=>`<option value="${esc(a+'|'+m)}">${esc(a)} &middot; ${m}</option>`)).join('');
  $('access-pin').value=ACCOUNT_PIN(d.account_pin);
  const byProvider={};
  for(const [set,s] of Object.entries(ST.api_key_sets||{}))(byProvider[s.provider]=byProvider[s.provider]||[]).push(set);
  ACCESS_KEY_PROVIDERS=Object.keys(byProvider);
  $('access-key-pins').innerHTML=ACCESS_KEY_PROVIDERS.map((p,i)=>`<label>API key set for ${esc(p)}<select id="access-key-pin-${i}"><option value="">None</option>${byProvider[p].map(n=>`<option value="${esc(n)}">${esc(n)}</option>`).join('')}</select></label>`).join('');
  ACCESS_KEY_PROVIDERS.forEach((p,i)=>{$('access-key-pin-'+i).value=(d.api_key_pins||{})[p]||''});
  $('access-form').showModal();
}
$('access-cancel').onclick=()=>$('access-form').close();
// The Access dialog's changes as ordered /rotate/access steps, checked before any is sent:
// grants first, unpins before what they block, the ungrant last. Returns [steps, error].
function accessSteps(d,want,keyPins,pin){
  const device=d.name, old=d.api_key_pins||{}, steps=[], text=[];
  if(!want.length)return [[],'Keep at least one provider; Revoke removes the key.'];
  for(const p of Object.keys(keyPins))if(!want.includes(p))return [[],`Grant ${p} to pin a key set on it, or choose None.`];
  if(pin&&keyPins.anthropic)return [[],'Choose a Claude account pin or an Anthropic key set, not both.'];
  const added=want.filter(n=>!d.providers.includes(n)), removed=d.providers.filter(n=>!want.includes(n));
  if(added.length){steps.push({action:'grant',device,providers:added}); text.push('grant '+added.join(', '))}
  for(const p of Object.keys(old))if(old[p]!==keyPins[p]){steps.push({action:'unpin_key_set',device,provider:p}); text.push(`unpin the ${p} key set ${old[p]}`)}
  if(d.account_pin&&ACCOUNT_PIN(d.account_pin)!==pin){steps.push({action:'unpin_account',device}); text.push('clear the Claude account pin')}
  for(const [p,set] of Object.entries(keyPins))if(old[p]!==set){steps.push({action:'pin_key_set',device,set}); text.push(`pin the ${p} key set ${set}`)}
  if(pin&&ACCOUNT_PIN(d.account_pin)!==pin){const [account,mode]=pin.split('|'); steps.push({action:'pin_account',device,account,mode}); text.push(`pin Claude to ${account} (${mode})`)}
  if(removed.length){steps.push({action:'ungrant',device,providers:removed,confirm:true}); text.push('revoke '+removed.join(', '))}
  return [steps,null,text];
}
$('access-save').onclick=()=>{
  const name=accessDevice, d=ROSTER[name]; if(!d)return;
  const want=checkedOf('access-grant-',ACCESS_GRANTS), keyPins={};
  ACCESS_KEY_PROVIDERS.forEach((p,i)=>{const v=$('access-key-pin-'+i).value; if(v&&want.includes(p))keyPins[p]=v});
  const [steps,error,text]=accessSteps({...d,name},want,keyPins,want.includes('anthropic')?$('access-pin').value:'');
  if(error){$('access-error').textContent=error; return}
  if(!steps.length){$('access-form').close(); return}
  $('access-form').close();
  confirmWrite('/rotate/access',steps,'Save',`For <b>${esc(name)}</b>, at once: ${text.map(esc).join('; ')}?`)};
$('key-sets').onclick=e=>{const b=e.target.closest&&e.target.closest('button[data-key]'); if(!b)return;
  confirmWrite('/rotate/access',{action:'remove_api_key',set:b.dataset.keySet,api_key:b.dataset.key,confirm:true},'Remove',
    `Remove API key <b>${esc(b.dataset.key)}</b> from <b>${esc(b.dataset.keySet)}</b> and delete its secret?`)};
function clearKeyForm(){for(const id of ['key-name','key-secret','key-position','key-set-name'])$(id).value=''}
$('key-add').onclick=()=>{
  const chosen=$('key-set').value, sets=ST.api_key_sets||{}, set=sets[chosen], other=!set&&$('key-provider').value==='';
  const body={action:'add_api_key',set:set?chosen:$('key-set-name').value.trim(),api_key:$('key-name').value.trim(),secret:$('key-secret').value};
  const provider=set?set.provider:other?$('key-provider-name').value.trim():$('key-provider').value;
  const url=set?set.upstream||KEY_ORIGINS[provider]||'':other?$('key-upstream').value.trim():keyPeerURL(provider);
  const position=$('key-position').value, fail=text=>{$('key-error').textContent=text};
  if(!body.set||!body.api_key||!body.secret)return fail('Give the set, the key name and its secret.');
  if(!set&&Object.hasOwn(sets,body.set))return fail(`Set ${body.set} exists: choose it in the Set list.`);
  if(other&&(!provider||!url))return fail('Name the provider and give its OpenAI-compatible base URL.');
  if(!set){body.provider=provider; if(other)body.upstream=url}
  if(position)body.position=Number(position)-1;
  $('key-error').textContent=''; $('key-done').textContent='';
  const replacing=!!set&&set.keys.includes(body.api_key);
  if(replacing)body.confirm=true;
  confirmWrite('/rotate/access',body,replacing?'Replace':'Add key',replacing
    ?`Replace the secret of API key <b>${esc(body.api_key)}</b> in <b>${esc(body.set)}</b>?`
    :`Add API key <b>${esc(body.api_key)}</b> to ${set?'':'a new '}set <b>${esc(body.set)}</b>`
      +` (${esc(provider)} at ${esc(url)}${other?'':set?'':', its fixed URL'})`
      +(position?`, position ${esc(position)}`:', last')+'?',data=>{KEY_SET_WANTED=set?null:body.set; clearKeyForm(); $('key-done').textContent=data?.message||''; refresh()})};
// Restart: the gateway answers, shuts down cleanly and systemd (or launchd) starts it again.
async function waitForGateway(){
  const started=Date.now(), sleep=ms=>new Promise(r=>setTimeout(r,ms)); let down=false;
  $('restart').disabled=true;
  while(Date.now()-started<120000){
    $('restart-state').textContent='Restarting… '+Math.round((Date.now()-started)/1000)+' s';
    await sleep(2000);
    try{const r=await panelFetch('/rotate/status'); if(r.ok&&(down||Date.now()-started>15000)){$('restart-state').textContent='Back at '+new Date().toLocaleTimeString(); $('restart').disabled=false; refresh(); return}}
    catch(err){down=true}
  }
  $('restart-state').textContent='No answer after 2 min: check journalctl -u claude-rotate'; $('restart').disabled=false;
}
$('restart').onclick=()=>confirmWrite('/rotate/restart',{confirm:true},'Restart',
  'Restart the gateway? Requests in flight get up to 30 s to finish; then it is down for about 10 s plus its startup. The panel PIN code unlock ends.',waitForGateway);
async function refresh(){
  updateQuotaRateAge();
  const sent=++refreshSent;
  const [st, stats] = await Promise.all([
    panelFetch('/rotate/status'+daysQuery()).then(r=>r.json()), panelFetch('/rotate/stats').then(r=>r.json())]);
  if(sent<refreshShown) return;
  refreshShown=sent;
  const per=stats.periods||{}, wk=st.weekly||{}, accts=Object.entries(st.accounts||{}); ST=st;
  const active=st.active_by_family||{}, manual=st.manual_by_family||{};
  const canRotate=(name,a)=>eligible(a).some(f=>active[f]!==name);
  const i=accts.findIndex(([n])=>n===active.default);
  const nxt=accts.slice(i+1).concat(accts.slice(0,i+1)).find(([n,a])=>canRotate(n,a))?.[0];
  $('host').textContent=location.host||'';
  $('pills').innerHTML=Object.entries(active).map(([f,n])=>`<span class="pill">${familyLabel(f)}: ${esc(n||'no route')}</span>`).join('')
    +`<button class="linkbtn" data-sw="${esc(nxt)}"${nxt?'':' disabled title="no other account is eligible"'}>Rotate</button> <span class="pill">${esc(st.strategy)} &middot; ${accts.length} accounts &middot; ${Object.keys(stats.devices||{}).length} devices</span>`
    +Object.entries(st.providers||{}).map(([n,p])=>`<span class="pill" title="${esc(p.reason||p.unsaved||p.last_error||p.kind)}"><span class="dot" style="background:var(--${['down','unavailable'].includes(p.state)?'crit':p.state!=='ok'||p.unsaved||p.last_error?'warn':'good'})"></span>${esc(n)}</span>`).join('');
  $('alerts').innerHTML=(stats.alerts||[]).map(a=>`<div class="banner ${a.level==='warn'?'warn':''}">&#9888; <span><b>${a.level==='warn'?'Warning':'Note'}</b> ${esc(a.text)}</span></div>`).join('')
    +(per.rebuilding?'<div class="banner">&#9888; <span><b>Note</b> Usage totals are being rebuilt from the audit log: the 7 d, 30 d, all-time and trend columns, billing and API key costs are partial until it ends.</span></div>':'');
  // headline figures
  const last=(wk.series||[]).slice(-1)[0], now=last?last[0]:Date.now()/1000;
  $('hero').textContent=wk.eta?(wk.eta<=now+60?'now':dur(wk.eta-now)):wk.rate_per_day!=null?'> 7.5 days':'–';
  $('hero-sub').textContent=wk.eta?`${when(wk.eta)} · quota returns ${when(wk.back)} when ${wk.back_account} resets`:(wk.note||'no shortfall projected');
  const runway=[];
  for(const [p,fams] of Object.entries(st.runway||{}))for(const [f,e] of Object.entries(fams||{}))
    if(e&&typeof e.minutes_left==='number')runway.push((p==='anthropic'?(f==='fable'?'Fable':'Claude'):p+' '+f)+' '+dur(e.minutes_left*60));
  $('hero-runway').textContent=runway.length?'Runway at the last 30 min rate (headline: 24 h): '+runway.join(' · '):'';
  $('k-left').textContent=last?Math.round(last[2]-last[1])+'%':'–'; $('k-left-sub').textContent=`of ${wk.capacity||0}% · ${accts.length} accounts`;
  $('k-rate').textContent=wk.rate_per_day!=null?wk.rate_per_day+'%':'–';
  $('k-req').textContent=fmt(sum(stats.by_device,b=>b.requests)); $('k-req-sub').textContent=fmt(sum(stats.by_device,tok))+' tokens';
  $('k-cost').textContent=money(sum((per['7d']||{}).model,b=>b.cost_usd)); $('k-cost-sub').textContent=money(sum(stats.by_model,b=>b.cost_usd))+' in the last 24 h';
  // accounts
  $('accounts').innerHTML=accts.map(([name,a])=>{const bl=(stats.billing||{})[name];
    const seen=a.last_seen?ago(Math.round((Date.now()/1000-a.last_seen)/60)):'never';
    const badges=Object.entries(active).filter(([,n])=>n===name).map(([f])=>
      `<span class="badge"><span class="dot" style="background:var(--good)"></span>${familyLabel(f)} active${manual[f]===name?' &middot; manual':''}</span>`);
    if(bl)badges.push(`<span class="badge">${esc(bl.plan)}${bl.renews?' &middot; renews '+esc(day(Date.parse(bl.renews+'T00:00')/1000)):''}</span>`);
    if(a.disabled)badges.push('<span class="badge">disabled</span>');
    if(a.auth_failed)badges.push(`<span class="badge" style="color:var(--crit)" title="${esc(a.auth_failures)} consecutive upstream 401s">Token rejected${a.auth_failed_since?' since '+esc(when(a.auth_failed_since)):''}</span>`);
    if(a.priority!==100)badges.push(`<span class="badge">prio ${esc(a.priority)}</span>`);
    return `<div class="card"><div class="acct-head"><b>${esc(name)}</b>`
      +`<span class="acct-side"><span class="muted small">upstream: ${esc(a.status||'n/a')} &middot; seen ${seen}</span>`
      +(eligible(a).some(f=>manual[f]!==name)?`<button class="linkbtn" data-sw="${esc(name)}">Select</button>`:'')
      +(eligible(a).length>1?eligible(a).filter(f=>manual[f]!==name).map(f=>`<button class="linkbtn" data-sw="${esc(name)}" data-fam="${esc(f)}" title="switch only the ${esc(familyLabel(f))} route">${esc(familyLabel(f))} only</button>`).join(''):'')
      +(Object.values(manual).includes(name)?'<button class="linkbtn" data-auto="1">Resume auto</button>':'')+'</span></div>'
      +claimMeters(a,Date.now()/1000)
      +(badges.length?`<div class="acct-badges">${badges.join('')}</div>`:'')+'</div>'}).join('');
  $('oai').innerHTML=Object.entries(st.providers||{}).filter(([,p])=>p.kind==='openai-siwc')
    .map(([name,p])=>`<div class="card">${quotas(name,p)}</div>`).join('');
  renderResets(st);
  refreshWeekly();
  $('billing').innerHTML=billing(stats.billing,stats.provider_billing);
  refreshApiKeyCosts(stats.api_keys||{});
  // devices: configured ones, then removed ones that still have history
  const roster=stats.devices||{}, gone=Object.keys((per.all||{}).device||{}).filter(n=>!(n in roster)&&n!=='?');
  let dh=`<tr><th>Device</th><th class="l">Status</th><th class="l">Last model</th><th>24 h</th><th>7 d</th><th>30 d</th><th>All time${per.since?' <span class="muted">since '+esc(per.since)+'</span>':''}</th><th>30-day trend</th></tr>`;
  for(const name of Object.keys(roster).concat(gone)){const d=roster[name], removed=!d;
    const status=removed?'removed':d.online?'<span class="dot" style="background:var(--good)"></span>online':'<span class="dot" style="background:var(--muted)"></span>idle';
    const pins=st.device_pins||{}, pin=d&&Object.hasOwn(pins,name)?pins[name]:null;
    const route=pin?.account_pin, source=pin?.source;
    const routing=route?route.account+' · '+route.mode+' ('+source+')':source==='runtime'?'Auto until restart':'Automatic';
    const apiPins=Object.entries(d?.api_key_pins||{}).map(([provider,set])=>`<span class="sub">API key: ${esc(provider)} · ${esc(set)}</span>`).join('');
    dh+=`<tr class="${removed?'removed':''}"><td><b>${esc(name)}</b>${d?'<span class="sub">key '+esc(d.key_suffix)+((d.providers||[]).join()!=='anthropic'?' &middot; '+esc((d.providers||[]).join(', ')):'')+'</span>':''}${pin?`<span class="sub">${esc(routing)} <button class="linkbtn" data-pin="${esc(name)}" aria-label="Edit Claude routing for ${esc(name)}">Edit</button></span>`:''}${apiPins}${d?`<span class="sub"><button class="linkbtn" data-access="${esc(name)}" aria-label="Providers and pins of ${esc(name)}">Access</button> <button class="linkbtn" data-revoke="${esc(name)}" aria-label="Revoke the key of ${esc(name)}">Revoke</button></span>`:''}</td><td class="l">${status}${d?'<span class="sub">'+ago(d.last_seen_min)+'</span>':''}</td><td class="l" data-l="Last model">${d&&d.last_provider?esc(d.last_provider)+' &middot; ':''}${esc(d&&d.last_model||'–')}</td>`
      +cell((stats.by_device||{})[name],'24 h')+cell(((per['7d']||{}).device||{})[name],'7 d')+cell(((per['30d']||{}).device||{})[name],'30 d')
      +cell(((per.all||{}).device||{})[name],'All time'+(per.since?' since '+esc(per.since):''))+`<td data-l="30-day trend">${spark((per.trend||{})[name])}</td></tr>`}
  $('devices').innerHTML=dh;
  renderAdmin(st,roster);
  // models over the chosen period; accounts over 24 h
  $('period').innerHTML=Object.keys(PERIODS).map(p=>`<button data-p="${p}" class="${p===period?'on':''}">${p}</button>`).join('');
  const rows=o=>Object.entries(o||{}).sort((a,b)=>(b[1].cost_usd||0)-(a[1].cost_usd||0)).map(([n,b])=>{const prompt=(b.input_tokens||0)+(b.cache_read||0)+(b.cache_write||0);
    return `<tr><td>${esc(n)}</td><td>${fmt(b.requests)}</td><td>${fmt(tok(b))}</td><td>${prompt?Math.round((b.cache_read||0)/prompt*100):0}%</td><td>${money(b.cost_usd)}</td></tr>`}).join('');
  const head='<tr><th>{}</th><th>Requests</th><th>Tokens</th><th>From cache</th><th>$ equiv</th></tr>';
  $('models').innerHTML=head.replace('{}','Model')+rows(PERIODS[period]==='24h'?stats.by_model:(per[PERIODS[period]]||{}).model);
  $('by-account').innerHTML=head.replace('{}','Account')+rows(stats.by_account)
    +rows(Object.fromEntries(Object.entries(stats.by_provider||{}).map(([n,b])=>[n+' (provider)',b])));
  $('events').innerHTML=(st.recent_events||[]).slice().reverse().map(e=>{
    const label=e.type==='auth_failed'?`${esc(e.account)} · Token rejected`:e.type==='panel_pin_locked'?'Panel PIN code locked for 15 min':
      `${e.family?familyLabel(e.family)+' · ':''}${esc(e.from)} &rarr; ${esc(e.to)}`;
    return `<div><span class="muted">${esc(String(e.ts||'').slice(5,16).replace('T',' '))}</span><span>${label}</span><span class="badge" style="margin-left:auto">${esc(e.reason)}</span></div>`;
  }).join('')||'<span class="muted">none</span>';
  $('upd').textContent='updated '+new Date().toLocaleTimeString();
}
refresh(); setInterval(refresh, 10000);
refreshQuotaHistory(); setInterval(refreshQuotaHistory, 60000);
pollQuotaRate();
window.addEventListener('resize',()=>{if(!WK||WK.W===$('weekly').clientWidth) return;
  const before=WK.days; refreshWeekly(); if(WK&&WK.days>before){refresh(); refreshQuotaHistory()}});
</script></body></html>"""


@app.get("/rotate/panel")
async def rotate_panel(request: Request):
    if not panel_allowed(request):
        return JSONResponse({"error": "unknown device key — open /rotate/panel?key=<device key>"},
                            status_code=401)
    # The panel can switch accounts: no other page may frame it and steer a click.
    return Response(content=PANEL_HTML, media_type="text/html",
                    headers={"Content-Security-Policy": "frame-ancestors 'none'", "X-Frame-Options": "DENY"})


async def retry_wait(seconds: float, request: Request | None) -> None:
    """Release held request bodies promptly when their caller has left."""
    deadline = time.monotonic() + seconds
    while True:
        if request is not None and await request.is_disconnected():
            raise HTTPException(status_code=499, detail="client disconnected")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        interval = min(remaining, 1.0) if request is not None else remaining
        await asyncio.sleep(interval)


RATE_LIMIT_PREFIX = "anthropic-ratelimit-"
MAX_RATE_LIMIT_ATTEMPTS = 10
MAX_RATE_LIMIT_ERROR_BYTES = 64 * 1024


def rate_limit_headers(headers: httpx.Headers) -> dict:
    out = {}
    for name, value in headers.items():
        if name.startswith(RATE_LIMIT_PREFIX):
            out.setdefault(name.removeprefix(RATE_LIMIT_PREFIX)[:100], value[:200])
            if len(out) == 40:
                break
    return out


def rate_limit_error(entry: dict, content: bytes | bytearray, headers: httpx.Headers) -> None:
    if len(content) > MAX_RATE_LIMIT_ERROR_BYTES:
        return
    if "text/event-stream" in headers.get("content-type", ""):
        content = next((line[5:].lstrip() for line in content.splitlines() if line.startswith(b"data:")), content)
    try:
        data = json.loads(content)
    except (ValueError, RecursionError):
        return
    error = data.get("error") if isinstance(data, dict) else None
    if isinstance(error, dict):
        fields = {key: error[key][:limit] for key, limit in (("type", 100), ("message", 300))
                  if isinstance(error.get(key), str)}
        if fields:
            entry["error"] = fields


def add_claude_audit_fields(rec: dict, upstream: httpx.Response, account: str, retries: int) -> None:
    rec.update(account=account, status=upstream.status_code)
    if retries:
        rec["retries"] = retries


async def send_upstream(method: str, url: str, fwd_headers: dict, body: bytes, rec: dict,
                        request: Request | None = None, *, family: str | None = None):
    """Choose an account on every attempt and observe its headers before handing off the body."""
    global STATE_DIRTY
    route_family = family or "default"
    hold_deadline = time.monotonic() + HOLD_MAX_S
    retries = 0
    verdict = None
    account = observed_account = None
    burst_accounts = set()
    retrying = False
    try:
        while True:
            await retry_wait(0, request)
            async with state_lock:
                now = time.time()
                pin, _ = device_pin(rec["device"])
                policy = pin["mode"] if pin else "automatic"
                account = None
                if pin:
                    target = pin["account"]
                    available = target in ACCOUNTS and not disabled(target) and bool(ACCOUNTS[target].get("token"))
                    if policy == "strict" and not available:
                        raise HTTPException(status_code=503, detail=f"strict pin target '{target}' is unavailable")
                    if available and (policy == "strict" or (
                            routable(target) and blocker_deadline(target, route_family, now) <= now)):
                        account = target
                if account is None:
                    account = select_account(route_family, now, update=policy == "automatic")
                all_blocked = account is None
                all_rejected = False
                if all_blocked:
                    enabled = [name for name in ACCOUNTS if routable(name)]
                    all_rejected = not enabled
                    if all_rejected:
                        enabled = [name for name in ACCOUNTS if not disabled(name)]
                        if not enabled:
                            raise HTTPException(status_code=503, detail="no enabled accounts")
                    wait = 0 if all_rejected else min(earliest_relief(route_family, now) - now,
                                                     hold_deadline - time.monotonic())
                    if wait > 0:
                        source = family_route(route_family)["active_account"]
                        STATE["events"].append({
                            "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "type": "hold", "family": route_family,
                            "from": source, "to": source, "reason": f"all accounts spent; holding {round(wait)}s"})
                        STATE["events"] = STATE["events"][-200:]
                        STATE_DIRTY = True
                    else:
                        account = next_blocked_account(family, enabled, now)
                elif policy != "strict":
                    LAST_BLOCKED_ACCOUNT.pop(family, None)
                if account is not None:
                    info = STATE["accounts"].get(account, {})
                    pace = (0 if policy == "strict" or all_blocked else
                            info.get("pace_by_family", {}).get(route_family, info.get("pace_until", 0)) - now)
                    token = ACCOUNTS[account]["token"]
            if account is None:
                await retry_wait(wait, request)
                continue
            if pace > 0:
                await retry_wait(min(pace, 60), request)
                continue
            if retrying:
                retries += 1
            fwd_headers["authorization"] = f"Bearer {token}"
            outbound = client.build_request(method, url, **providers.upload(fwd_headers, body))
            started_at = time.time()
            upstream = await client.send(outbound, stream=True)
            received_at = time.time()
            try:
                verdict = await note_response(account, upstream.headers, upstream.status_code, family=family,
                                              repeated_burst=account in burst_accounts, policy=policy,
                                              model=rec["model"], path=outbound.url.path, rec=rec,
                                              received_at=received_at, started_at=started_at)
                if upstream.status_code == 401 and family is not None:
                    queue_auth_confirmation(account)
            except BaseException:
                await upstream.aclose()
                raise
            observed_account = account
            if upstream.status_code != 429:
                return upstream, account, retries, verdict
            if policy == "strict":
                verdict = "strict"
            retry_after = upstream.headers.get("retry-after")
            entry = {"account": account, "verdict": verdict, "at": received_at,
                     "retry_after": retry_after[:200] if retry_after is not None else None,
                     "headers": {}}
            try:
                entry["headers"] = rate_limit_headers(upstream.headers)
            except Exception as exc:
                storage_error("ratelimit_diagnostics", exc)
            entries = rec.setdefault("rate_limits", [])
            if len(entries) < MAX_RATE_LIMIT_ATTEMPTS:
                entries.append(entry)
            else:
                entries[-1] = entry
                rec["rate_limits_omitted"] = rec.get("rate_limits_omitted", 0) + 1

            retry = (verdict == "exhausted" and time.monotonic() < hold_deadline
                     or verdict in ("switched", "burst") and retries < 5)
            if all_blocked or not retry:
                return upstream, account, retries, None if all_rejected else verdict
            content = await bounded_response(upstream)
            rate_limit_error(entry, content, upstream.headers)
            if verdict == "burst":
                burst_accounts.add(account)
            else:
                burst_accounts.discard(account)
            retrying = True
    except (Exception, asyncio.CancelledError) as exc:
        if rec.get("rate_limits"):
            status = 500
            if isinstance(exc, HTTPException):
                status = exc.status_code
            elif isinstance(exc, httpx.HTTPError):
                status = 502
            elif isinstance(exc, asyncio.CancelledError):
                status = 499
            rec.update(account=account or rec["rate_limits"][-1]["account"], status=status)
            if rec["account"] != observed_account:
                rec["util"] = {}
                rec.pop("util_at", None)
                rec.pop("ratelimit", None)
            if retries:
                rec["retries"] = retries
            try:
                audit(rec)
            except Exception as audit_error:
                storage_error("audit_write", audit_error)
        raise


@app.post("/v1/chat/completions")
async def openai_chat(request: Request):
    """OpenAI-compatible front door (Phase 3): any OpenAI-format client or router
    rides the rotated Max capacity through here. Translation to /v1/messages with
    the oauth beta header; NO client headers are forwarded, so caller identity
    stops at this proxy — upstream sees one consumer per device key. When every
    account's window is spent this returns 503 + Retry-After (a breaker-friendly
    signal for routers), unlike the transparent proxy below, which stays
    transparent because Claude Code handles Anthropic's own 429s natively."""
    device = device_from_request(request)
    if device is None:
        return JSONResponse({"error": {"message": "claude-rotate: unknown device key",
                                       "type": "authentication_error"}}, status_code=401)
    if not granted(device, ANTHROPIC):
        return JSONResponse({"error": {"message": f"claude-rotate: device '{device}' may not use "
                                                  "the Claude accounts", "type": "permission_error"}},
                            status_code=403)
    if route := api_key_pin(device, ANTHROPIC):
        return await api_key_proxy(request, route, device)
    try:
        oai = json.loads(await bounded_body(request))
    except (ValueError, RecursionError):
        return JSONResponse({"error": {"message": "body is not valid JSON",
                                       "type": "invalid_request_error"}}, status_code=400)
    abody, err = oai_to_anthropic(oai)
    if err:
        return JSONResponse({"error": {"message": err, "type": "invalid_request_error"}},
                            status_code=400)
    fwd = {"content-type": "application/json", "accept-encoding": "identity",
           "anthropic-version": "2023-06-01", "anthropic-beta": "oauth-2025-04-20"}
    rec = {"device": device, "path": "/v1/chat/completions", "method": "POST", "model": abody.get("model")}
    family = model_family(rec["model"])
    upstream, account, retries, verdict = await send_upstream(
        "POST", "/v1/messages", fwd, json.dumps(abody).encode(), rec, request, family=family)

    add_claude_audit_fields(rec, upstream, account, retries)
    resp_headers = {"x-rotate-account": account} if account else {}
    for h in ("anthropic-ratelimit-unified-5h-utilization",
              "anthropic-ratelimit-unified-7d-utilization",
              "anthropic-ratelimit-unified-5h-reset",
              "anthropic-ratelimit-unified-status"):
        if upstream.headers.get(h):
            resp_headers[h] = upstream.headers[h]
    if upstream.status_code == 429 and upstream.headers.get("retry-after") is not None:
        resp_headers["retry-after"] = upstream.headers["retry-after"]

    if upstream.status_code == 429 and verdict == "exhausted":
        content = await bounded_response(upstream)
        rate_limit_error(rec["rate_limits"][-1], content, upstream.headers)
        now = time.time()
        retry_after = max(1, round(earliest_relief(family, now) - now))
        rec["status"] = 503
        audit(rec)
        return JSONResponse(
            {"error": {"message": "claude-rotate: every account's window is spent; "
                                  f"retry in {retry_after}s",
                       "type": "overloaded_error"}},
            status_code=503, headers=resp_headers | {"retry-after": str(retry_after)})

    if abody.get("stream") and upstream.status_code == 200 \
            and "text/event-stream" in upstream.headers.get("content-type", ""):
        tr = SseToOai()

        async def relay():
            try:
                async for chunk in upstream.aiter_bytes():
                    out = tr.feed(chunk.decode("utf-8", errors="replace"))
                    if out:
                        yield out.encode()
                yield tr.tail().encode()
            finally:
                await upstream.aclose()
                rec["usage"] = summarize_usage(tr.usage)
                audit(rec)

        return StreamingResponse(relay(), status_code=200, headers=resp_headers,
                                 media_type="text/event-stream")

    content = await bounded_response(upstream)
    if upstream.status_code == 429:
        rate_limit_error(rec["rate_limits"][-1], content, upstream.headers)
    if upstream.status_code != 200:
        try:
            msg = json.loads(content).get("error", {}).get("message") \
                or content[:200].decode(errors="replace")
        except (json.JSONDecodeError, UnicodeDecodeError, AttributeError):
            msg = content[:200].decode(errors="replace")
        audit(rec)
        return JSONResponse({"error": {"message": f"upstream: {msg}",
                                       "type": "api_error"}},
                            status_code=upstream.status_code, headers=resp_headers)
    data = json.loads(content)
    rec["usage"] = summarize_usage(data.get("usage"))
    audit(rec)
    return JSONResponse(anthropic_to_oai(data), headers=resp_headers)


class StreamBroken(Exception):
    """An upstream stream broke off after the response headers went out."""


class QuietBreaks:
    """A broken stream must reach the client as a broken connection, so the response
    is left unfinished; Uvicorn then closes the connection and logs one line
    ("ASGI callable returned without completing response") instead of a traceback.
    The audit record already names the upstream error."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        try:
            await self.app(scope, receive, send)
        except StreamBroken:
            pass


app.add_middleware(QuietBreaks)


def connection_nominated(headers) -> set:
    """Headers a Connection header names are hop-by-hop too (RFC 9110, section 7.6.1),
    on every Connection line: Starlette's get() returns only the first."""
    return {t.strip().lower() for k, v in headers.items() if k.lower() == "connection"
            for t in v.split(",") if t.strip()}


def forward_headers(request: Request) -> dict:
    """Client headers minus hop-by-hop, browser and reverse-proxy ones, and x-api-key."""
    drop = HOP | PRIVATE_HEADERS | connection_nominated(request.headers)
    fwd = {k: v for k, v in request.headers.items()
           if k.lower() not in drop
           and not k.lower().startswith(("tailscale-", "x-forwarded-", "sec-fetch-"))}
    fwd["accept-encoding"] = "identity"
    fwd.pop("x-api-key", None)
    return fwd


def response_headers(upstream: httpx.Response, *extra: str) -> dict:
    drop = HOP | {"content-encoding", *extra} | connection_nominated(upstream.headers)
    return {k: v for k, v in upstream.headers.items() if k.lower() not in drop}


def upstream_path(request: Request, drop: int = 0, confined: bool = False) -> str:
    """The path as the client sent it, percent-encoding kept, without its first `drop`
    segments. Rebuilt from the decoded path, an encoded "?" or "/" would become a
    delimiter, and a segment that decodes to "." or ".." could climb out of the
    upstream's base path once normalized; both are refused. `confined`, for an
    upstream mounted under a base path, also refuses what a server behind it could
    still turn into one: more layers of encoding, or ";" parameters it strips."""
    raw = request.scope.get("raw_path") or quote(request.scope["path"]).encode()
    try:
        raw = raw.split(b"?", 1)[0].decode("ascii")
    except UnicodeDecodeError:
        raise HTTPException(status_code=400, detail="path must use percent-encoding")
    segments = raw.split("/")[1:]
    for segment in segments:
        forms, plain = [], segment
        for _ in range(4 if confined else 1):
            plain = unquote(plain)
            forms += [plain, plain.split(";", 1)[0]] if confined else [plain]
        if any(f in (".", "..") or "/" in f or "\\" in f for f in forms):
            raise HTTPException(status_code=400, detail="path has a dot segment or an encoded separator")
    return "/" + "/".join(segments[drop:])


def upstream_url(base: str, path: str, query: str) -> httpx.URL:
    """base + path + query, checked to stay on base's origin and under its path."""
    try:
        origin, url = httpx.URL(base), httpx.URL(base.rstrip("/") + path + query)
    except httpx.InvalidURL:
        raise HTTPException(status_code=400, detail="path is not a valid URL path")
    root = origin.raw_path.split(b"?")[0].rstrip(b"/")
    if (url.scheme, url.host, url.port) != (origin.scheme, origin.host, origin.port) \
            or not (url.raw_path + b"/").startswith(root + b"/"):
        raise HTTPException(status_code=400, detail="path leaves the upstream")
    return url


def upstream_query(request: Request) -> str:
    """The raw query, spelling and order kept, without the device key."""
    try:
        query = request.scope["query_string"].decode("ascii")
    except UnicodeDecodeError:
        raise HTTPException(status_code=400, detail="query string must use percent-encoding")
    query = "&".join(part for part in query.split("&")
                     if unquote_plus(part.partition("=")[0]) != "key")
    return "?" + query if query else ""


def head_length(response: Response, request: Request, upstream: httpx.Response, *, omit=False) -> Response:
    """A HEAD answer carries the length the upstream gave for the body it left out, or
    none: not the 0 Starlette computes from the empty body. A Connection-nominated
    length is hop-by-hop and is not passed on."""
    if request.method == "HEAD":
        length = upstream.headers.get("content-length")
        del response.headers["content-length"]
        if not omit and length is not None and "content-length" not in connection_nominated(upstream.headers):
            response.headers["content-length"] = length
    return response


class Hold:
    """Something a request holds until its answer is over. Released once, by release()
    or, for a stream that never started, when the response is dropped."""

    def __init__(self, release):
        self._finalizer = weakref.finalize(self, release)

    def release(self) -> None:
        self._finalizer()


class LargeBodies:
    """Bytes of request bodies above max_request_bytes in memory, under the providers
    with images; each stays until its answer ends."""

    def __init__(self):
        self.held = 0

    def take(self, size: int, *, scratch=False) -> Hold:
        if not scratch and size <= MAX_REQUEST_BYTES:
            return Hold(lambda: None)
        if self.held + size > MAX_IMAGE_BYTES_IN_FLIGHT:
            raise HTTPException(status_code=503, headers={"Retry-After": "5"},
                                detail="too many large requests in flight; retry later")
        self.held += size
        return Hold(lambda: self.give(size))

    def give(self, size: int) -> None:
        self.held -= size


class ImageLine:
    """At most max_concurrent_images image requests at the backend, up to IMAGE_LINE_MAX
    more waiting; a waiter whose client leaves gives up its place."""

    def __init__(self):
        self.active = self.waiting = 0

    async def enter(self, alive) -> Hold | None:
        if self.active >= MAX_CONCURRENT_IMAGES:
            if self.waiting >= IMAGE_LINE_MAX:
                return None
            self.waiting += 1
            try:
                while self.active >= MAX_CONCURRENT_IMAGES:
                    if not await alive():
                        raise providers.ClientGone()
                    await asyncio.sleep(0.25)
            finally:
                self.waiting -= 1
        self.active += 1  # no await since the check: one event loop
        return Hold(self.leave)

    def leave(self) -> None:
        self.active -= 1


LARGE_BODIES = LargeBodies()
LARGE_PARSE = asyncio.Semaphore(1)
IMAGE_LINE = ImageLine()


class JsonShape:
    """Stands for a parsed value that is never read, so a parse keeps no copy of it."""

    __slots__ = ("kind",)

    def __init__(self, kind: str):
        self.kind = kind


JSON_OBJECT, JSON_ARRAY, JSON_NUMBER = JsonShape("object"), JsonShape("array"), JsonShape("number")
# Objects and numbers collapse into shared markers while the C decoder runs, so a large
# body never becomes a tree of Python objects; large integers would also exceed int()'s
# digit limit.
REQUEST_JSON = json.JSONDecoder(object_pairs_hook=lambda _: JSON_OBJECT, parse_int=lambda _: JSON_NUMBER,
                                parse_float=lambda _: JSON_NUMBER, parse_constant=invalid_json_constant)
# Members of one object or elements of one array the shape scans walk in Python; a
# legitimate request has a few dozen. Past this, a turn and a tuple each would cost more
# than json.loads.
JSON_MEMBERS_MAX = 4096


class JsonTooWide(ValueError):
    """An object or array with more than JSON_MEMBERS_MAX entries."""


# NaN and Infinity too, as json.loads takes them: request_model only reads the model.
LENIENT_JSON = json.JSONDecoder(object_pairs_hook=lambda _: JSON_OBJECT, parse_int=lambda _: JSON_NUMBER,
                                parse_float=lambda _: JSON_NUMBER, parse_constant=lambda _: JSON_NUMBER)
JSON_SPACE = json.decoder.WHITESPACE.match


def request_model(request: Request, body: bytes) -> str | None:
    """The top-level `model` string of a JSON POST body, as json.loads(body)["model"]
    reads it (the last copy of a duplicated key), else None. Each top-level value is
    decoded and dropped in turn, so a large body never becomes a tree of Python
    objects: the peak is the decoded text plus the largest value."""
    if not body or request.method != "POST":
        return None
    wide = False
    try:
        text, bytewise = json_text(body)
        members, end = json_members(text, JSON_SPACE(text, 0).end(), LENIENT_JSON)
        if JSON_SPACE(text, end).end() != len(text):
            return None
    except JsonTooWide:
        wide = True  # handled below, once the traceback no longer holds the text
    except (ValueError, RecursionError):
        return None
    if wide:
        # A Python turn per member would cost more than json.loads, which keeps one
        # entry per distinct key.
        del text
        try:
            model = json.loads(body).get("model")
        except (ValueError, RecursionError, AttributeError):
            return None
        return model if isinstance(model, str) else None
    model, start, end = next(((shape, start, end) for key, shape, start, end in reversed(members)
                              if key == "model"), (None, 0, 0))
    if bytewise and isinstance(model, str) and not model.isascii():
        model = json.loads(body[start:end])
    return model if isinstance(model, str) else None


def json_text(body: bytes) -> tuple[str, bool]:
    """A JSON body as text for the scanners, and whether its offsets are byte offsets.
    Python keeps a str at up to 4 bytes a character, so one emoji would make the text
    of a 28 MiB body 112 MiB. A UTF-8 body is checked as json.loads would decode it,
    then read as Latin-1: one character per byte. Structure is ASCII either way, but
    its non-ASCII strings then hold their UTF-8 bytes as characters, so a string
    that is used is decoded again from its bytes."""
    encoding = json.detect_encoding(body)
    if encoding != "utf-8" or body.isascii():
        return body.decode(encoding, "surrogatepass"), encoding == "utf-8"
    check = codecs.getincrementaldecoder("utf-8")("surrogatepass").decode
    view = memoryview(body)
    for at in range(0, len(view), 1 << 20):
        check(view[at:at + (1 << 20)])
    check(b"", final=True)
    return body.decode("latin-1"), True


def json_shape(key: str, value):
    # Keep model and type strings; of anything else only whether it was an object or array.
    if key in ("model", "type") or value is JSON_OBJECT:
        return value
    return JSON_ARRAY if isinstance(value, list) else None


def json_members(text: str, idx: int, decoder=REQUEST_JSON) -> tuple[list[tuple[str, object, int, int]], int]:
    """Members of the JSON object starting at text[idx] as (key, shape, start, end) in
    document order, so a value can be replaced without re-encoding the rest, and the
    index after the object."""
    if text[idx:idx + 1] != "{":
        raise ValueError("expected a JSON object")
    members, idx = [], JSON_SPACE(text, idx + 1).end()
    if text[idx:idx + 1] == "}":
        return members, idx + 1
    while True:
        if text[idx:idx + 1] != '"':
            raise ValueError("expected a JSON object key")
        key, idx = json.decoder.scanstring(text, idx + 1)
        idx = JSON_SPACE(text, idx).end()
        if text[idx:idx + 1] != ":":
            raise ValueError("expected ':' in a JSON object")
        start = JSON_SPACE(text, idx + 1).end()
        value, end = decoder.raw_decode(text, start)
        members.append((key, json_shape(key, value), start, end))
        del value
        if len(members) > JSON_MEMBERS_MAX:
            raise JsonTooWide(f"more than {JSON_MEMBERS_MAX} members in a JSON object")
        idx = JSON_SPACE(text, end).end()
        if text[idx:idx + 1] == "}":
            return members, idx + 1
        if text[idx:idx + 1] != ",":
            raise ValueError("expected ',' in a JSON object")
        idx = JSON_SPACE(text, idx + 1).end()


def json_object_starts(text: str, idx: int) -> list[int]:
    """Where the objects among the elements of the JSON array at text[idx] start."""
    starts, idx, count = [], JSON_SPACE(text, idx + 1).end(), 0
    if text[idx:idx + 1] == "]":
        return starts
    while True:
        value, end = REQUEST_JSON.raw_decode(text, idx)
        if value is JSON_OBJECT:
            starts.append(idx)
        del value
        count += 1
        if count > JSON_MEMBERS_MAX:
            raise JsonTooWide(f"more than {JSON_MEMBERS_MAX} elements in a JSON array")
        idx = JSON_SPACE(text, end).end()
        if text[idx:idx + 1] == "]":
            return starts
        if text[idx:idx + 1] != ",":
            raise ValueError("expected ',' in a JSON array")
        idx = JSON_SPACE(text, idx + 1).end()


def nested_holders(text: str, members, keys, kept):
    """The objects at a key path under these members. A module function: a nested one
    that calls itself is a reference cycle, which would keep the whole request text
    until the cyclic collector runs."""
    last = {key: i for i, (key, *_) in enumerate(members)}
    for i, (key, value, at, _) in enumerate(members):
        if key == keys[0] and value is JSON_OBJECT:
            inner, _ = json_members(text, at)
            if len(keys) == 1:
                yield inner, kept and last[key] == i
            else:
                yield from nested_holders(text, inner, keys[1:], kept and last[key] == i)


def model_holders(text: str, path: str):
    """Objects whose model field selects an upstream model, in audit priority order, as
    member lists flagged when json.loads would keep them. Every copy of a duplicated
    key is followed, so no copy keeps a variant slug."""
    start = JSON_SPACE(text, 0).end()
    if text[start:start + 1] != "{":
        return
    top, end = json_members(text, start)
    if JSON_SPACE(text, end).end() != len(text):
        raise ValueError("extra data after the JSON object")
    yield top, True
    nested = ()
    if path == "/v1/realtime/client_secrets":
        nested = (("session",), ("session", "audio", "input", "transcription"))
    elif re.fullmatch(r"/v1/realtime/calls/[^/]+/accept", path):
        nested = (("audio", "input", "transcription"),)
    elif path in ("/v1/realtime/sessions", "/v1/realtime/transcription_sessions"):
        nested = (("input_audio_transcription",),)
    elif re.fullmatch(r"/v1/evals/[^/]+/runs", path):
        nested = (("data_source",),)

    for keys in nested:
        yield from nested_holders(text, top, keys, True)
    if path == "/v1/responses":
        last = {key: i for i, (key, *_) in enumerate(top)}
        for i, (key, value, at, _) in enumerate(top):
            if key == "tools" and value is JSON_ARRAY:
                for tool_at in json_object_starts(text, at):
                    members, _ = json_members(text, tool_at)
                    types = [v for k, v, *_ in members if k == "type"]
                    if types and types[-1] == "image_generation":
                        yield members, last[key] == i


def rewrite_variant_models(body: bytes, path: str, variants: dict, collisions: set):
    """Replace variant slugs in the model selectors of a JSON body; every other byte
    of a UTF-8 body is kept. Returns (payload or None, audited slug, its base)."""
    text, bytewise = json_text(body)
    model = primary_base = None
    spans = []
    for members, kept in model_holders(text, path):
        models = [(value, start, end) for key, value, start, end in members if key == "model"]
        for i, (slug, start, end) in enumerate(models):
            if not isinstance(slug, str):
                continue
            if bytewise and not slug.isascii():
                slug = json.loads(body[start:end])  # read as Latin-1; variant slugs are ASCII
            variant = None if slug in collisions else variants.get(slug)
            base = variant["base"] if variant else None
            if kept and i == len(models) - 1 and model is None:
                model, primary_base = slug, base
            if base:
                spans.append((start, end, base))
    if not spans:
        return None, model, primary_base
    spans.sort()
    if not bytewise:
        # A BOM or a UTF-16/32 body: send UTF-8, with lone surrogates as JSON escapes.
        pieces, done = [], 0
        for start, end, base in spans:
            pieces += (text[done:start], json.encoder.encode_basestring(base))
            done = end
        pieces.append(text[done:])
        return "".join(pieces).encode("utf-8", "backslashreplace"), model, primary_base
    # Splice the original bytes, so the only new copy is the payload itself.
    wire, pieces, offset = memoryview(body), [], 0
    for start, end, base in spans:
        pieces += (wire[offset:start], json.encoder.encode_basestring(base).encode())
        offset = end
    pieces.append(wire[offset:])
    return b"".join(pieces), model, primary_base


def variant_slug_named(body: bytes, aliases) -> bool:
    """Whether a body that could not be parsed may name a variant; any Unicode escape
    counts, since it could spell one."""
    try:
        text, _ = json_text(body)
    except ValueError:
        return False
    return any(json.encoder.encode_basestring(slug) in text for slug in aliases) or b"\\u" in body


async def provider_payload(prov, request: Request, path: str, body: bytes, codex: bool) -> tuple[bytes, dict]:
    if not isinstance(prov, providers.OpenAISiwc) or not prov.model_variants:
        model = request_model(request, body) if not codex or len(body) <= 65536 else None
        return body, {"model": model}
    aliases = prov.model_variants.keys() - prov.model_collisions
    large = len(body) > 65536
    # Slugs are ASCII. UTF-16/32 and JSON Unicode escapes need a parse even
    # when the slug does not occur literally in the body.
    if codex and large and (not aliases or (b"\x00" not in body[:4] and b"\\u" not in body
                                            and not any(slug.encode() in body for slug in aliases))):
        return body, {"model": None}
    model = None
    if body:
        args = (body, unquote(path), dict(prov.model_variants), set(prov.model_collisions))
        try:
            if large:
                # The C decoder holds the GIL, so a thread alone does not free the loop.
                # One large parse runs at a time, which also bounds its memory: about
                # twice the body for text and images, more for many tiny values.
                async with LARGE_PARSE:
                    parse = asyncio.ensure_future(asyncio.to_thread(rewrite_variant_models, *args))
                    try:
                        result = await asyncio.shield(parse)
                    finally:
                        # A cancelled request leaves its thread running: hold the slot until it ends.
                        await asyncio.wait((parse,))
                        parse.exception()  # retrieved, so an abandoned parse logs nothing
            else:
                result = rewrite_variant_models(*args)
            payload, model, primary_base = result
            if payload is not None:
                return payload, {"model": primary_base, "model_variant": model} if primary_base else {"model": model}
        except RecursionError:
            if aliases and variant_slug_named(body, aliases):
                raise HTTPException(status_code=413, detail="request JSON is nested too deeply to map its model")
        except JsonTooWide:
            # Neither the model nor a variant slug can be read from it; refused whichever it names.
            raise HTTPException(status_code=413, detail="request JSON has too many members to map its model")
        except ValueError:
            pass
    return body, {"model": model if isinstance(model, str) and (not codex or not large) else None}


def request_encoding(request: Request) -> str:
    return ",".join(request.headers.getlist("content-encoding")).strip().lower()


def decode_provider_body(body: bytes, encoding: str, limit: int) -> bytes:
    try:
        if encoding == "gzip":
            with gzip.GzipFile(fileobj=io.BytesIO(body)) as stream:
                decoded = stream.read(limit + 1)
        else:
            decoder = zlib.decompressobj()
            decoded = decoder.decompress(body, limit + 1)
            if len(decoded) <= limit and (not decoder.eof or decoder.unused_data):
                raise zlib.error("incomplete stream or trailing data")
    except (OSError, EOFError, zlib.error):
        raise HTTPException(status_code=400, detail=f"invalid {encoding} request body") from None
    if len(decoded) > limit:
        raise HTTPException(status_code=413, detail="decoded request body too large")
    return decoded


async def prepare_provider_payload(prov, request: Request, path: str, body: bytes, limit: int, *, codex: bool):
    encoding = request_encoding(request)
    if encoding in ("", "identity"):
        payload, model = await provider_payload(prov, request, path, body, codex)
        return payload, model, payload is not body
    media = request.headers.get("content-type", "").partition(";")[0].strip().lower()
    # Other encodings pass through as received: a variant slug inside one reaches
    # upstream, which rejects it as an unknown model.
    could_map = (body and encoding in ("gzip", "deflate") and isinstance(prov, providers.OpenAISiwc)
                 and prov.model_variants.keys() - prov.model_collisions
                 and (media in ("", "application/json") or media.endswith("+json")))
    if not could_map:
        return body, {"model": None}, False
    decoded = await asyncio.to_thread(decode_provider_body, body, encoding, limit)
    payload, model = await provider_payload(prov, request, path, decoded, codex)
    return (body, model, False) if payload is decoded else (payload, model, True)


async def provider_proxy(request: Request, prov):
    """A plain forward to another provider: its own client and credential, the device
    key stripped, no pacing or rotation, so its 429s never touch a Claude account."""
    def refuse(status, message, kind):
        return JSONResponse({"error": {"message": f"claude-rotate: {message}", "type": kind}},
                            status_code=status)

    device = device_from_request(request)
    if device is None:
        return refuse(401, "unknown device key", "authentication_error")
    if not granted(device, prov.name):
        return refuse(403, f"device '{device}' may not use provider '{prov.name}'", "permission_error")
    images = getattr(prov, "images", None)
    path = upstream_path(request, drop=1, confined=prov.kind == "static-bearer"
                         and httpx.URL(prov.upstream).raw_path.strip(b"/") != b"")
    search = request.method == "POST" and path == providers.SEARCH_PATH
    limit = MAX_IMAGE_REQUEST_BYTES if images and not search else MAX_REQUEST_BYTES

    def take(size: int, audited: int | None) -> Hold:
        try:
            return LARGE_BODIES.take(size)
        except HTTPException:
            audit({"device": device, "provider": prov.name, "path": prov.prefix + path, "method": request.method,
                   "status": 503, "refused": "large requests in flight", "request_bytes": audited})
            raise

    declared = declared_body(request.scope)
    # A share of the budget is taken before the body is read, so a request over it costs
    # no memory: its declared length, or the whole limit for an undeclared one, cut to
    # its size once read. While a share is held, an upload that stops gets 408.
    hold = None
    if not search and limit > MAX_REQUEST_BYTES and (declared is None or MAX_REQUEST_BYTES < declared <= limit):
        hold = take(limit if declared is None else declared, declared)
    streaming = False
    try:
        try:
            body = await bounded_body(request, limit, idle=BODY_IDLE_S if hold is not None else None)
        except HTTPException as exc:
            if exc.status_code == 408:
                audit({"device": device, "provider": prov.name, "path": prov.prefix + path,
                       "method": request.method, "status": 408, "refused": "request body stalled"})
            raise
        if declared is None and hold is not None:
            hold.release()  # no await before the new share: it cannot be taken meanwhile
            hold = take(len(body), len(body))
        if search and images:
            body, model, changed = await prepare_provider_payload(prov, request, path, body, limit, codex=True)
            return await codex_proxy(request, prov, device, providers.SEARCH_ENDPOINT, path, body, model, refuse,
                                     body_changed=changed)
        endpoint = None
        if images and request.method == "POST":
            endpoint = providers.IMAGE_PATHS.get(path)
        if hold is None:
            hold = take(len(body), len(body))
        wire_size = len(body)
        body, model, changed = await prepare_provider_payload(prov, request, path, body, limit, codex=endpoint is not None)
        if len(body) > wire_size:
            hold.release()
            hold = take(len(body), len(body))
        if endpoint:
            response = await codex_proxy(request, prov, device, endpoint, path, body, model, refuse, hold,
                                         body_changed=changed)
        else:
            response = await forward(request, prov, device, path, body, model, hold, refuse, body_changed=changed)
        streaming = isinstance(response, StreamingResponse)
        return response
    finally:
        if not streaming and hold is not None:
            hold.release()


async def api_key_proxy(request: Request, route, device: str):
    def refuse(status, message, kind):
        return JSONResponse({"error": {"message": f"claude-rotate: {message}", "type": kind}}, status_code=status)

    path = upstream_path(request, drop=int(bool(route.prefix)), confined=True)
    body = await bounded_body(request)
    encoding = request_encoding(request)
    model = None
    if encoding in ("", "identity"):
        model = request_model(request, body)
    elif request.method == "POST" and encoding in ("gzip", "deflate"):
        try:
            decoded = await asyncio.to_thread(decode_provider_body, body, encoding, MAX_REQUEST_BYTES)
        except HTTPException:
            pass  # The API upstream still receives the original representation.
        else:
            model = request_model(request, decoded)
            del decoded
    hold = LARGE_BODIES.take(len(body))
    response = None
    try:
        response = await forward(request, route, device, path, body, {"model": model},
                                 hold, refuse)
        return response
    finally:
        if not isinstance(response, StreamingResponse):
            hold.release()


LIST_PRICED = {"anthropic", "openai"}  # bill at list prices; OpenRouter reports its own charge


def audit_api_answer(rec: dict, api_key: bool, openrouter: bool) -> None:
    if api_key:
        usage = rec.get("usage") or {}
        charge = usage.get("billed_cost_usd")
        model = rec.get("model")
        list_cost = (api_cost(model, usage, rec["provider"])
                     if "input_tokens" in usage and pricing.price_for(model, PRICES, None) is not None else None)
        rec["list_cost_usd"] = list_cost
        if openrouter and charge is not None:
            rec.update(billed_cost_usd=charge, billed_cost_source="upstream")
        elif rec["provider"] in LIST_PRICED and list_cost is not None:
            rec.update(billed_cost_usd=list_cost, billed_cost_source="list-price")
        else:
            rec["billed_cost_usd"] = None
    audit(rec)


REDACTION_MARK = r"(?:\*{3,}|\.{3,}|…|(?:•){3,})"
REDACTION_MARKS = {str: re.compile(REDACTION_MARK), bytes: re.compile(REDACTION_MARK.encode())}


def mask_key_echo(text, secret, redaction):
    """Mask the key, and the parts of it a provider shows around a redaction marker:
    a run of 4 or more of its first characters right before the marker and of its
    last characters right after it, as in "sk-AbCd...wxyz" or "sk-****wxyz". Such a
    run without a marker is left alone: it cannot be told apart from other text."""
    text = text.replace(secret, redaction)
    pieces, done = [], 0
    for mark in REDACTION_MARKS[type(text)].finditer(text):
        start, at = mark.span()
        if start < done:
            continue
        # Longest start of the key that ends right before the marker.
        if start - done >= 4:
            i = secret.rfind(text[start - 4:start])
            while i != -1 and (i + 4 > start - done or not text.startswith(secret[:i + 4], start - i - 4)):
                i = secret.rfind(text[start - 4:start], 0, i + 3)
            if i != -1:
                pieces += (text[done:start - i - 4], redaction)
                done = start
        # Longest end of the key that starts right after it.
        if len(head := text[at:at + 4]) == 4:
            i = secret.find(head)
            while i != -1 and not text.startswith(secret[i:], at):
                i = secret.find(head, i + 1)
            if i != -1:
                pieces += (text[done:at], redaction)
                done = at + len(secret) - i
    pieces.append(text[done:])
    return text[:0].join(pieces)


async def forward(request: Request, prov, device: str, path: str, body: bytes, model: dict, hold: Hold, refuse,
                  *, body_changed=False):
    """The provider's own route: its upstream and its credential."""
    fwd = forward_headers(request)
    fwd.pop("authorization", None)
    if body_changed:
        for name in ("content-encoding", *REPRESENTATION_DIGESTS):
            fwd.pop(name, None)
    variant_catalog = (isinstance(prov, providers.OpenAISiwc) and bool(prov.model_variants)
                       and request.method in ("GET", "HEAD") and path == "/v1/models")
    if variant_catalog:
        # A client may still have validators from before the gateway rewrote the list.
        fwd.pop("if-none-match", None)
        fwd.pop("if-modified-since", None)
    url = upstream_url(prov.upstream, path, upstream_query(request))
    rec = {"device": device, "provider": prov.name, "path": prov.prefix + path,
           "method": request.method} | model
    api_key = isinstance(prov, providers.APIKeySet)
    if api_key:
        rec["api_key_set"] = prov.set_name

    async def alive():
        return not await request.is_disconnected()

    try:
        upstream, retries, notes = await prov.send(request.method, url, fwd, body, alive)
    except providers.ClientGone:
        audit(rec | {"status": 499})
        raise HTTPException(status_code=499, detail="client disconnected")
    except providers.ProviderDown as exc:
        audit(rec | exc.notes | {"status": 503})
        return refuse(503, f"provider '{prov.name}' is unavailable: {exc}", "provider_unavailable")
    except httpx.HTTPError as exc:
        audit(rec | {"status": 502})
        return refuse(502, f"provider '{prov.name}' is unreachable: {providers.connect_failure(exc)}", "api_error")
    rec["status"] = upstream.status_code
    if retries:
        rec["retries"] = retries
    rec.update(notes)
    metering = {"claude": api_key and (prov.name == ANTHROPIC or path == "/v1/messages"),
                "charged": api_key and prov.openrouter}
    if hasattr(prov, "record_quotas"):
        prov.record_quotas(providers.quota_snapshots(upstream.headers), "inference", time.time())
    # Upstream cookies belong to the upstream. A provider page opened in a browser must
    # not run script on this origin, where the panel and device keys are used.
    # Uvicorn adds its own Date and Server; the upstream's would make a second of each.
    resp_headers = response_headers(upstream, "set-cookie", "content-security-policy", "date", "server")
    resp_headers["content-security-policy"] = "default-src 'none'; sandbox; frame-ancestors 'none'"
    resp_headers["x-rotate-provider"] = prov.name
    error_secret = prov.keys[notes["api_key"]] if api_key and upstream.is_error else None
    if error_secret:
        redaction = "#" if error_secret in "[redacted]" else "[redacted]"
        resp_headers = {name: mask_key_echo(value, error_secret, redaction) for name, value in resp_headers.items()
                        if error_secret.lower() not in name}
    if isinstance(prov, providers.OpenAISiwc) and path == "/v1/responses":
        if gateway_tag := prov.catalog_etags.get(resp_headers.get("x-models-etag")):
            resp_headers["x-models-etag"] = gateway_tag

    catalog = variant_catalog and upstream.status_code == 200 and request.method == "GET"
    catalog_head = variant_catalog and upstream.status_code == 200 and request.method == "HEAD"
    if catalog_head:
        for name in REPRESENTATION_VALIDATORS:
            resp_headers.pop(name, None)
    # Buffer the catalog for rewriting, as well as sized answers. Other replies
    # stream: OpenAI's /v1/responses streams can arrive without Content-Type.
    if not catalog and not error_secret and request.method != "HEAD" and (
            "text/event-stream" in upstream.headers.get("content-type", "")
            or "content-length" not in upstream.headers):
        async def relay():
            meter = providers.StreamUsage(**metering)
            done = ended = False
            try:
                async for chunk in upstream.aiter_bytes():
                    if meter is not None:
                        try:
                            meter.feed(chunk)
                        except Exception as exc:
                            storage_error("usage_meter", exc)
                            meter = None
                    yield chunk
                    if meter is not None:
                        ended = meter.ended  # set only once the client has been handed it
                done = True
            except httpx.HTTPError as exc:
                if not ended:
                    # Headers are out, so no 502 can follow: the client must see the stream
                    # break, not a clean end it would take for a complete answer.
                    rec["interrupted"] = f"upstream {type(exc).__name__}"
                    raise StreamBroken() from exc
            finally:
                # A client that hangs up after the terminal event has the whole answer.
                if not done and not ended and "interrupted" not in rec:
                    rec["interrupted"] = "client"
                await upstream.aclose()
                hold.release()
                try:
                    rec["usage"] = meter.usage if meter is not None else None
                except Exception as exc:
                    storage_error("usage_meter", exc)
                audit_api_answer(rec, api_key, metering["charged"])

        return StreamingResponse(relay(), status_code=upstream.status_code, headers=resp_headers)

    try:
        content = await bounded_response(upstream)
    except HTTPException as exc:  # larger than max_response_bytes; already closed
        audit(rec | {"status": exc.status_code, "upstream_status": upstream.status_code})
        return refuse(exc.status_code, str(exc.detail), "api_error")
    except httpx.HTTPError as exc:
        await upstream.aclose()
        audit(rec | {"status": 502, "upstream_status": upstream.status_code})
        return refuse(502, f"provider '{prov.name}' broke off its answer ({type(exc).__name__})", "api_error")
    if error_secret:
        # Error bodies are bounded and buffered so echoes spanning chunks can be removed.
        targets = {error_secret.encode(), json.dumps(error_secret)[1:-1].encode()}
        original = content
        for target in sorted(targets, key=len, reverse=True):
            content = mask_key_echo(content, target, redaction.encode())
        if content != original:
            for name in REPRESENTATION_VALIDATORS:
                resp_headers.pop(name, None)
    advertised, catalog_etags = {}, None
    try:
        data = load_model_json(content) if catalog else json.loads(content)
        rec["usage"] = providers.usage_of(data, **metering)
        if catalog and (aliases := prov.add_model_variants(data)):
            content = encode_model_json(data, ensure_ascii=True, limit=MAX_RESPONSE_BYTES)
            upstream_tag = resp_headers.get("etag")
            for name in REPRESENTATION_VALIDATORS:
                resp_headers.pop(name, None)
            gateway_tag = f'"{hashlib.sha256(content).hexdigest()}"'
            resp_headers["etag"] = gateway_tag
            if upstream_tag:
                catalog_etags = upstream_tag, gateway_tag
            advertised = aliases
    except HTTPException as exc:
        rec["catalog_variant_error"] = exc.detail
    except (ValueError, RecursionError):
        pass
    finally:
        if catalog:
            try:
                prov.remember_variant_catalog(advertised)
            except OSError as exc:
                storage_error("model_variants_write", exc)
    if catalog_etags:
        prov.remember_catalog_etag(*catalog_etags)
    audit_api_answer(rec, api_key, metering["charged"])
    return head_length(Response(content=content, status_code=upstream.status_code, headers=resp_headers),
                       request, upstream, omit=catalog_head or error_secret is not None)


async def codex_proxy(request: Request, prov, device: str, endpoint: str, path: str, body: bytes,
                      model: dict, refuse, hold: Hold | None = None, *, body_changed=False):
    """Forward to the ChatGPT backend with the Codex login."""
    login = prov.images
    search = endpoint == providers.SEARCH_ENDPOINT
    operation = "web search" if search else "image generation"
    rec = {"device": device, "provider": prov.name, "path": prov.prefix + path, "method": "POST",
           "route": "codex-search" if search else "codex-images"} | model
    started = time.monotonic()

    async def alive():
        return not await request.is_disconnected()

    def finish(**extra):
        audit(rec | {"bytes": 0, "duration_s": round(time.monotonic() - started, 1)} | extra)

    def unavailable(status, message, kind):
        finish(status=status)
        return refuse(status, f"{operation} is unavailable: {message}", kind)

    slot = None
    streaming = False
    try:
        try:
            if not search:
                slot = await IMAGE_LINE.enter(alive)
                if slot is None:
                    return unavailable(429, f"{IMAGE_LINE_MAX} image requests are already waiting; retry later",
                                       "rate_limit_error")
            fwd = providers.codex_headers(forward_headers(request), search)
            if body_changed:
                fwd.pop("content-encoding", None)
            upstream, retries, notes = await login.send("POST", providers.codex_url(endpoint), fwd, body, alive)
        except providers.ClientGone:
            finish(status=499)
            raise HTTPException(status_code=499, detail="client disconnected")
        except providers.ProviderDown as exc:
            rec.update(exc.notes)
            return unavailable(503, str(exc), "provider_unavailable")
        except httpx.HTTPError as exc:
            return unavailable(502, f"the ChatGPT backend is unreachable: {providers.connect_failure(exc)}",
                               "api_error")
        if not search:
            login.note_answer(upstream.status_code)
        prov.record_quotas(providers.quota_snapshots(upstream.headers), "inference" if search else "images", time.time())
        rec["status"] = upstream.status_code
        if retries:
            rec["retries"] = retries
        rec.update(notes)
        ctype = upstream.headers.get("content-type", "")
        if (upstream.status_code >= 400 and "json" not in ctype.lower()
                and rec.get("upstream_error") not in providers.REFUSED_OPERATION):
            # A Cloudflare challenge page or the like: Codex hands the body to the model.
            await upstream.aclose()
            finish(upstream_content_type=ctype[:64])
            return refuse(upstream.status_code, f"{operation} failed: the ChatGPT backend answered "
                          f"{upstream.status_code} with {ctype or 'no content type'}", "api_error")
        resp_headers = response_headers(upstream, "set-cookie", "content-security-policy", "date", "server")
        resp_headers["content-security-policy"] = "default-src 'none'; sandbox; frame-ancestors 'none'"
        resp_headers["x-rotate-provider"] = prov.name

        if search:
            try:
                content = await buffered_search(request, upstream)
            except HTTPException as exc:
                finish(status=exc.status_code, upstream_status=upstream.status_code)
                return refuse(exc.status_code, str(exc.detail), "api_error")
            except httpx.HTTPError as exc:
                finish(status=502, upstream_status=upstream.status_code)
                return refuse(502, f"the ChatGPT backend broke off its answer ({type(exc).__name__})", "api_error")
            finish(bytes=len(content))
            return Response(content=content, status_code=upstream.status_code, headers=resp_headers)

        # Codex retries a 5xx, and each retry is a new image. Relay as it arrives.
        async def relay():
            sent, done = 0, False
            try:
                async for chunk in upstream.aiter_bytes():
                    sent += len(chunk)
                    yield chunk
                done = True
            except httpx.HTTPError as exc:
                rec["interrupted"] = f"upstream {type(exc).__name__}"
                raise StreamBroken() from exc
            finally:
                if not done and "interrupted" not in rec:
                    rec["interrupted"] = "client"
                await upstream.aclose()
                slot.release()
                hold.release()
                finish(bytes=sent)

        streaming = True
        return StreamingResponse(relay(), status_code=upstream.status_code, headers=resp_headers)
    finally:
        if slot is not None and not streaming:
            slot.release()


@app.api_route("/{path:path}", methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS", "HEAD"])
async def proxy(request: Request, path: str):
    segment = path.partition("/")[0]
    prov = PREFIXES.get(segment)
    if segment in API_KEY_PREFIXES:
        device = device_from_request(request)
        if route := api_key_pin(device, segment):
            return await api_key_proxy(request, route, device)
        if prov is None:
            status = 401 if device is None else 403
            message = "unknown device key" if device is None else "an API key pin is required for this provider"
            return JSONResponse({"error": {"message": message}}, status_code=status)
    if prov is not None:
        return await provider_proxy(request, prov)
    device = device_from_request(request)
    if device is None:
        return JSONResponse(
            {"type": "error", "error": {"type": "authentication_error",
                                        "message": "claude-rotate: unknown device key"}},
            status_code=401)
    if not granted(device, ANTHROPIC):
        return JSONResponse(
            {"type": "error", "error": {"type": "permission_error",
                                        "message": f"claude-rotate: device '{device}' may not use "
                                                   "the Claude accounts"}},
            status_code=403)

    if route := api_key_pin(device, ANTHROPIC):
        return await api_key_proxy(request, route, device)
    body = await bounded_body(request)
    fwd_headers = forward_headers(request)
    model = request_model(request, body)
    raw_path = upstream_path(request)
    family = model_family(model) if request.method == "POST" and raw_path == "/v1/messages" else None
    url = upstream_url(UPSTREAM, raw_path, upstream_query(request))
    rec = {"device": device, "path": "/" + path, "method": request.method, "model": model}
    upstream, account, retries, _verdict = await send_upstream(
        request.method, url, fwd_headers, body, rec, request, family=family)

    add_claude_audit_fields(rec, upstream, account, retries)
    resp_headers = response_headers(upstream)
    if account:
        resp_headers["x-rotate-account"] = account

    if "text/event-stream" in upstream.headers.get("content-type", ""):
        async def relay():
            meter = providers.SseUsage(claude=True)
            error_body = bytearray() if upstream.status_code == 429 else None
            done = ended = False
            try:
                async for chunk in upstream.aiter_bytes():
                    if error_body is not None:
                        if len(error_body) + len(chunk) <= MAX_RATE_LIMIT_ERROR_BYTES:
                            error_body.extend(chunk)
                        else:
                            error_body = None
                    if meter is not None:
                        try:
                            meter.feed(chunk)
                        except Exception as exc:
                            storage_error("usage_meter", exc)
                            meter = None
                    yield chunk
                    if meter is not None:
                        ended = meter.ended  # set only once the client has been handed it
                done = True
                if error_body is not None:
                    rate_limit_error(rec["rate_limits"][-1], error_body, upstream.headers)
            except httpx.HTTPError as exc:
                if not ended:  # as provider_proxy's relay: the client sees the stream break
                    rec["interrupted"] = f"upstream {type(exc).__name__}"
                    raise StreamBroken() from exc
            finally:
                if not done and not ended and "interrupted" not in rec:
                    rec["interrupted"] = "client"
                await upstream.aclose()
                rec["usage"] = meter.usage if meter is not None else None
                audit(rec)

        return StreamingResponse(relay(), status_code=upstream.status_code, headers=resp_headers)

    content = await bounded_response(upstream)
    if upstream.status_code == 429:
        rate_limit_error(rec["rate_limits"][-1], content, upstream.headers)
    try:
        rec["usage"] = summarize_usage(json.loads(content).get("usage"))
    except (json.JSONDecodeError, UnicodeDecodeError, AttributeError):
        pass
    audit(rec)
    return Response(content=content, status_code=upstream.status_code, headers=resp_headers)


if __name__ == "__main__":
    uvicorn.run(app, host=CFG.get("bind", "127.0.0.1"), port=CFG.get("port", 8484),
                log_level="warning")
