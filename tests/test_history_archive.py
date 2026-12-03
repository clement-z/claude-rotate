"""History older than the live window goes to compressed day files in the state directory and is
served from there for ?days= beyond 31."""
import asyncio
import gzip
import json
import os
import stat
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

import httpx

PASS = 0
D = 86400


def check(name, cond):
    global PASS
    print(("ok  " if cond else "FAIL") + " " + name)
    if not cond:
        sys.exit(1)
    PASS += 1


async def no_network(self, request):
    raise AssertionError(f"real network request to {request.url.host}")


httpx.AsyncHTTPTransport.handle_async_request = no_network

NOW = int(time.time())
DESK = "dev-desk-fake-key"
tmp = Path(tempfile.mkdtemp())
(tmp / "tokens").mkdir()
(tmp / "tokens" / "a.token").write_text("fake-claude-a\n")
(tmp / "credentials").mkdir(mode=0o700)
(tmp / "credentials" / "openai.json").write_text(json.dumps({
    "access_token": "fake-siwc-access", "refresh_token": "fake-siwc-refresh", "client_id": "fake-siwc-client",
    "expires_at": NOW + 30 * D}))
(tmp / "config.json").write_text(json.dumps({
    "accounts": [{"name": "a", "token_file": "tokens/a.token"}],
    "devices": {"desk": {"key": DESK, "providers": ["anthropic", "openai"]}},
    "providers": {"openai": {"kind": "openai-siwc"}},
    "refresh_idle_s": 0, "hold_max_s": 0}))
for _var in list(os.environ):
    if _var.startswith("CLAUDE_ROTATE_") or _var.lower().endswith("_proxy"):
        del os.environ[_var]
os.environ.update(CLAUDE_ROTATE_CONFIG=str(tmp / "config.json"), CLAUDE_ROTATE_STATE=str(tmp / "state.json"),
                  CLAUDE_ROTATE_AUDIT=str(tmp / "audit.jsonl"))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import history_archive as A  # noqa: E402
import providers as P  # noqa: E402
import rotator as R  # noqa: E402

ARCHIVE = tmp / "history"
check("the archive lives in the state directory and is not read at import",
      R.ARCHIVE_DIR == ARCHIVE and not ARCHIVE.exists() and R.WEEKLY_ARCHIVE.listed is None)

# --- the archive itself ---
store = A.Archive(tmp / "unit", "quota", lambda r: r[3][0], lambda r: tuple(r[:3]), R.quota_record_ok)
day0 = (NOW - 60 * D) // D * D
batch = [["openai", "codex", 10080, [day0 + i * 1800, i % 100, day0 + 7 * D, "usage"]] for i in range(96)]
check("a batch is written per UTC day", store.append(batch) == [] and store.days() == [
    A.utc_day(day0), A.utc_day(day0 + D)])
path = store.path(A.utc_day(day0))
check("the files and their directory are private",
      stat.S_IMODE(path.stat().st_mode) == 0o600 and stat.S_IMODE(path.parent.stat().st_mode) == 0o700)
lines = gzip.decompress(path.read_bytes()).decode().splitlines()
check("a day file is gzip JSON lines in time order",
      [json.loads(line) for line in lines] == batch[:48])
store.append(batch[40:60] + [["openai", "codex", 300, [day0 + 100, 5, None, "usage"]]])
records, damaged = store.window(day0, day0 + 2 * D)
check("a batch archived twice reads back once; another series at the same time is kept",
      len(records) == 97 and not damaged)
check("oldest is exact once the oldest file was read", store.oldest() == day0)
fresh = A.Archive(tmp / "unit", "quota", lambda r: r[3][0], lambda r: tuple(r[:3]), R.quota_record_ok)
check("before that, the start of its day from the file name alone",
      fresh.oldest() == day0 and fresh.cache == {} and fresh.first is None)
records, _ = store.window(day0 + 3600, day0 + 7200)
check("a window is the records from its start to before its end",
      [r[3][0] for r in records] == [day0 + 3600, day0 + 5400])
with patch.object(A.Archive, "read_day", side_effect=AssertionError("read again")):
    check("a second request is served from the cache", store.window(day0, day0 + 2 * D)[0][0] == batch[0])
store.append([["openai", "codex", 10080, [day0 + 2 * D, 1, None, "usage"]]])
check("a write empties the cache and the listing", store.cache == {} and store.listed is None
      and len(store.window(day0, day0 + 3 * D)[0]) == 98)

# A year of 30-minute readings for three series thins to about 1500 points each.
year = A.Archive(tmp / "year", "quota", lambda r: r[3][0], lambda r: tuple(r[:3]), R.quota_record_ok)
start = (NOW - 365 * D) // D * D
year.append([["openai", limit, minutes, [t, 50, t + 7 * D, "usage"]]
             for t in range(start, start + 334 * D, 1800) for limit, minutes in
             (("codex", 300), ("codex", 10080), ("imagegen_premium", 1440))])
size = sum(f.stat().st_size for f in (tmp / "year").iterdir())
records, _ = year.window(NOW - 365 * D, P.history_cutoff(NOW))
served = len(json.dumps(records))
print(f"334 days, 3 series at 30 min: {size} bytes on disk, {served} bytes served in {len(records)} records")
check("a year served is at most about 1500 points per series and well under 1 MB",
      len(records) <= 3 * 1600 and served < 400_000)
check("a short archive keeps 30-minute steps", A.step_for(20 * D) == 1800 and A.step_for(365 * D) == 21600)

# A damaged file gives what it still holds, with a warning; writing its day again keeps that, and the
# file itself aside as .damaged.
bad = store.path(A.utc_day(day0 + D))
rec = lambda t, used=1: ["openai", "codex", 300, [t, used, None, "usage"]]  # noqa: E731
good = [rec(day0 + D + 600), rec(day0 + D + 2400)]
bad.write_bytes(b"\x1f\x8b not gzip")
store.append([rec(day0 + 1)])  # another day: the cache is dropped
records, damaged = store.window(day0, day0 + 3 * D)
check("an unreadable file is skipped with its name", [n for n, _ in damaged] == [bad.name]
      and all(r[3][0] < day0 + D or r[3][0] >= day0 + 2 * D for r in records))
lines = "".join(json.dumps(r) + "\n" for r in good)
bad.write_bytes(gzip.compress((lines + "not json\n[1, 2]\n").encode()))
store.append([])
records, damaged = store.window(day0 + D, day0 + 2 * D)
check("a line that is not JSON costs that line only; records of the wrong shape are dropped",
      records == good and [n for n, _ in damaged] == [bad.name])
first_member = gzip.compress(lines.encode())
whole = first_member + gzip.compress(json.dumps(rec(day0 + D + 4200)).encode() + b"\n")
bad.write_bytes(whole[:len(first_member) + 12])  # the second member cut off after its header
check("a truncated file keeps its complete members",
      store.read_day(A.utc_day(day0 + D))[0] == good and isinstance(store.read_day(A.utc_day(day0 + D))[1], EOFError))
damaged = store.append([rec(day0 + D + 60)])
check("writing its day again keeps what it held, and the file aside as .damaged",
      [n for n, _ in damaged] == [bad.name] and bad.with_name(bad.name + ".damaged").read_bytes() == whole[:len(first_member) + 12]
      and store.read_day(A.utc_day(day0 + D)) == ([rec(day0 + D + 60)] + good, None))

# An error reading a file (EIO, too many open files) is not the file's fault: the result is not cached.
original_read = A.Archive.read_day
with patch.object(A.Archive, "read_day", side_effect=OSError(5, "Input/output error")):
    records, damaged = store.window(day0, day0 + 3 * D)
check("a read error is reported", len(damaged) == len(store.days()) and not records)
check("and not cached: the next request reads again",
      store.window(day0, day0 + 3 * D) == (store.at(store.dir).window(day0, day0 + 3 * D)[0], []))

# A reader holding the archive does not make a write wait on the event loop.
store.lock.acquire()
try:
    try:
        store.append([rec(day0 + 7)])
        busy = False
    except A.Busy:
        busy = True
finally:
    store.lock.release()
check("an append while a read holds the archive raises Busy at once", busy)

# --- the weekly history ---
R.STATE["accounts"] = {"a": {"util_7d": 0.4, "reset_7d": NOW + 3 * D,
                             "claims": {"7d": {"utilization": 0.4, "reset": NOW + 3 * D, "seen_at": NOW}}}}
cutoff = P.history_cutoff(NOW)
check("the live window starts at the UTC day 31 days back", cutoff % D == 0 and NOW - 32 * D < cutoff <= NOW - 31 * D)
old = [{"ts": t, "accounts": {"a": [0.25, t + D]}} for t in range(cutoff - 3 * D, cutoff + D, 1800)]
R.HISTORY[:] = [dict(s) for s in old]
with patch.object(R, "ROLLUP", {}), patch.object(R, "BILLING", {}):
    with patch.object(R.WEEKLY_ARCHIVE, "append", side_effect=OSError(28, "No space left")):
        R.record_history(NOW)
    check("a failed archive write keeps the samples live and records a storage error",
          R.HISTORY[0]["ts"] == old[0]["ts"] and R.STORAGE_ERRORS["history_archive"]["count"] == 1)
    R.HISTORY.pop()
    R.record_history(NOW)
moved = [s for s in old if s["ts"] < cutoff]
check("samples before the live window move to the archive",
      R.HISTORY[0]["ts"] == cutoff and R.HISTORY[-1]["ts"] == NOW
      and R.WEEKLY_ARCHIVE.window(cutoff - 10 * D, cutoff)[0] == moved
      and json.loads((tmp / "usage_history.json").read_text())[0]["ts"] == cutoff)

# --- the provider quota history ---
OAI = R.PROVIDERS["openai"]
for t in range(cutoff - 2 * D, NOW - 13 * D, 300):
    OAI.quota_history.add("codex", 10080, [t, 30, t + D, "usage"])
R.save_quota_history(NOW)
quota = R.QUOTA_ARCHIVE.window(cutoff - 10 * D, cutoff)[0]
check("quota readings before the live window move to the archive, thinned to 30 minutes",
      len(quota) == 2 * 48 and all(r[:3] == ["openai", "codex", 10080] and r[3][0] < cutoff for r in quota)
      and min(p[0] for p in R.quota_history_snapshot(NOW)["openai"][0]["points"]) >= cutoff)
saved = json.loads(R.QUOTA_HISTORY_PATH.read_text())
check("the live file keeps the live window only", min(p[0] for p in saved["providers"]["openai"][0]["points"]) >= cutoff)

# Readings older than the window in the live file (the service was stopped) load and are archived.
saved["providers"]["openai"][0]["points"].insert(0, [cutoff - 5 * D, 10, cutoff, "usage"])
R.QUOTA_HISTORY_PATH.write_text(json.dumps(saved))
OAI.quota_history = P.QuotaHistory()
R.load_quota_history()
R.save_quota_history(NOW)
check("an older reading loaded after a stop is archived, not dropped",
      R.QUOTA_ARCHIVE.window(cutoff - 10 * D, cutoff)[0][0][3] == [cutoff - 5 * D, 10, cutoff, "usage"])


# A failed archive write keeps the quota readings live (and in the live file); the next save archives them.
for t in range(cutoff - D, cutoff, 1800):
    OAI.quota_history.add("codex", 300, [t + 7, 20, t + D, "usage"])
with patch.object(R.QUOTA_ARCHIVE, "append", side_effect=OSError(28, "No space left")):
    R.save_quota_history(NOW)
kept = [p for p in json.loads(R.QUOTA_HISTORY_PATH.read_text())["providers"]["openai"][0]["points"] if p[0] < cutoff]
check("a failed quota archive write keeps the readings in the live file, with a storage error",
      len(kept) == 48 and R.STORAGE_ERRORS["quota_history_archive"]["count"] == 1)
with patch.object(R.QUOTA_ARCHIVE, "append", side_effect=A.Busy):
    R.save_quota_history(NOW)
check("a busy archive keeps them too, without a storage error",
      R.STORAGE_ERRORS["quota_history_archive"]["count"] == 1
      and min(p[0] for e in R.quota_history_snapshot(NOW)["openai"] for p in e["points"]) < cutoff)
R.save_quota_history(NOW)
check("the next save archives them", min(p[0] for e in R.quota_history_snapshot(NOW)["openai"] for p in e["points"]) >= cutoff
      and len([r for r in R.QUOTA_ARCHIVE.window(cutoff - D, cutoff)[0] if r[2] == 300]) == 48)

# --- serving ---
async def serve():
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=R.app), base_url="http://proxy")
    get = lambda path: client.get(path, headers={"authorization": f"Bearer {DESK}"})  # noqa: E731
    with patch.object(A.Archive, "window", side_effect=AssertionError("archive read")):
        short = (await get("/rotate/status?days=31")).json()["weekly"]
        quota_short = (await get("/rotate/quota-history?days=31")).json()
    check("31 days or less never reads the archive, and says where history starts",
          short["history_from"] == old[0]["ts"] and short["series"][0][0] >= cutoff - 1800
          and quota_short["history_from"] == cutoff - 5 * D)
    long = (await get("/rotate/status?days=60")).json()["weekly"]
    check("more than 31 days adds the archived samples before the live ones",
          [p[0] for p in long["series"]] == [s["ts"] for s in moved] + [s["ts"] for s in R.HISTORY] + [long["series"][-1][0]]
          and long["series"][0][1:] == [25.0, 100.0] and long["archive_step"] == 1800 and "archive_step" not in short
          and long["archive_until"] == R.HISTORY[0]["ts"] and "archive_until" not in short)
    year = (await get("/rotate/quota-history?days=365")).json()
    check("the response gives the archive's thinning step, for the panel's line gaps",
          year["archive_step"] == A.step_for(P.history_cutoff(NOW) - (NOW - 365 * D)) == 19800 and "archive_step" not in quota_short)
    weekly_entry = lambda series: next(e for e in series if e["limit"] == "codex" and e["minutes"] == 10080)  # noqa: E731
    entry = weekly_entry((await get("/rotate/quota-history?days=60")).json()["providers"]["openai"])
    live = weekly_entry(R.quota_history_snapshot(NOW)["openai"])["points"]
    check("and the archived quota readings before the live ones, the projection from the live part",
          entry["points"][0] == [cutoff - 5 * D, 10, cutoff, "usage"] and entry["points"][-len(live):] == live
          and len(entry["points"]) == len(live) + 1 + 2 * 48 and "projection" in entry
          and entry["archive_until"] == live[0][0])
    R.WEEKLY_ARCHIVE.path(A.utc_day(moved[0]["ts"])).write_bytes(b"damaged")
    R.WEEKLY_ARCHIVE.append([])  # a write: the cache is dropped
    long = (await get("/rotate/status?days=60")).json()
    check("a damaged archive file is skipped with a storage warning",
          "history_archive_damaged" in long["storage_errors"] and long["weekly"]["series"][0][0] >= moved[0]["ts"] + D)
    await client.aclose()


asyncio.run(serve())

# Series beyond the 16 kept per provider go to the archive.
for i in range(P.QUOTA_MAX_SERIES + 1):
    OAI.quota_history.add(f"extra_{i}", 60, [NOW - 3600 + i, 5, None, "inference"])
OAI.quota_history.cap_series()
R.save_quota_history(NOW)
evicted = [r for r in R.QUOTA_ARCHIVE.window(cutoff, NOW)[0] if r[1] in ("codex", "extra_0")]  # live readings
check("a series the 16-series bound drops is archived", len(OAI.quota_history.series) == P.QUOTA_MAX_SERIES
      and {r[1] for r in evicted} == {"codex", "extra_0"} and not OAI.quota_history.evicted)
print(f"\nall {PASS} checks passed")
