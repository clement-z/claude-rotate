"""The quota-rate stretch cache: the numbers of the computation it replaced, the same from 10-minute
updates as from a fresh build, saved and loaded, and rebuilt when the audit files do not continue it."""

import gzip
import json
import math
import os
import random
import stat
import sys
import tempfile
import threading
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
import quota_rate as Q  # noqa: E402
import quota_rate_reference as REF  # noqa: E402
import quota_synth as S  # noqa: E402
import rotator as R  # noqa: E402
from pricing import BUILTIN_PRICES  # noqa: E402

DAY = 86400
NOW = 1_790_000_000.0
PRICES = dict(BUILTIN_PRICES)
ACCOUNTS, PROVIDERS = {"a", "b", "idle"}, {"work", "unused"}  # "idle" and "unused" have no data
BILLING = ({"max": {"price": 100, "weight": 1}, "chatgpt-pro": {"price": 200}},
           {"claude": {"a": [(0, None, "max", False)]}, "openai": {"work": [(0, None, "chatgpt-pro", False)]}})
PASS = 0


def check(label, condition):
    global PASS
    assert condition, label
    print(f"ok   {label}")
    PASS += 1


def sources(install):
    return Q.Sources(install.audit, install.state / "usage_history.json",
                     install.state / "provider_quota_history.json", install.archive)


def keyed(series):
    return {(row["kind"], row["name"], row["limit"], row["minutes"]): row for row in series}


def build(install, now, days=14, **kw):
    return Q.build(sources(install), ACCOUNTS, PROVIDERS, PRICES, now, horizon=now - days * DAY, **kw)


def step_through(install, start, end, rng, cache=None, *, steps=(300, 600, 600, 1200, 3600), days=14):
    """Updates as the gateway's worker makes them while the files grow, the cache saved and loaded now
    and then. Returns the cache and the longest update in seconds."""
    import time
    t = start
    install.at(t)
    cache = cache or build(install, t, days)
    worst = 0
    while t < end:
        t = min(end, t + rng.choice(steps))
        install.at(t, partial=rng.random() < .3)
        if rng.random() < .2:
            cache = Q.QuotaCache.loads(cache.dumps(), ACCOUNTS, PROVIDERS, PRICES, 5, cache.fingerprint)
        began = time.perf_counter()
        cache, rebuilt = Q.refresh(cache, sources(install), ACCOUNTS, PROVIDERS, PRICES, t)
        assert not rebuilt, f"rebuilt at {t}"
        worst = max(worst, time.perf_counter() - began)
    return cache, worst


with tempfile.TemporaryDirectory(prefix="quota-cache-test-") as scratch:
    root = Path(scratch)
    start = NOW - 3 * DAY
    records, samples, points = S.generate(start, NOW - 600, per_day=1500, seed=3,
                                          legacy_until=start + .3 * DAY, max_duration=900)
    whole = S.Install(root / "whole", records, samples, points, rotate_every=700)
    whole.at(NOW)
    built = build(whole, NOW)
    report = built.report(NOW, billing=BILLING)
    weekly = json.loads((whole.state / "usage_history.json").read_text())
    provider = json.loads((whole.state / "provider_quota_history.json").read_text())
    reference, earliest = REF.analyse(reversed(records), weekly, provider, ACCOUNTS, PROVIDERS, NOW - 14 * DAY,
                                      NOW, 5, PRICES)
    REF.add_subscription_values(reference, {("claude", "a"): 100, ("openai", "work"): 200})
    new, old = keyed(report["series"]), keyed(reference)
    check("a scan gives the series of the computation it replaced, number for number",
          new.keys() == old.keys() and report["audit"]["from"] == earliest
          and all({k: new[key][k] for k in old[key] if k != "value_multiple"}
                  == {k: v for k, v in old[key].items() if k != "value_multiple"} for key in old))
    check("with one plan the median of per-stretch values is the old value of the median cost",
          all((new[key]["value_multiple"] is None) == (old[key]["value_multiple"] is None) for key in old)
          and all(math.isclose(new[key]["value_multiple"][k], v, rel_tol=1e-12) for key in old
                  if old[key]["value_multiple"] for k, v in old[key]["value_multiple"].items() if v is not None))
    check("the synthetic data exercises priced, sampled, legacy, Fable-fit and OpenAI intervals",
          sum(row["cost_intervals"] for row in reference) > 300
          and old["claude", "b", "7d", None]["sampled_intervals"] > 5
          and old["claude", "a", "7d", None]["legacy_history_samples"] > 5
          and old["claude", "a", "5h", None]["completion_time_readings"] > 50
          and any(old["claude", name, "7d", None]["fable_fit"]["fable_usd_per_percent"] is not None for name in "ab")
          and old["openai", "work", "codex", 10080]["cost_intervals"] > 5
          and old["claude", "a", "7d", None]["value_multiple"] is not None
          and old["claude", "a", "learned", None]["cost_intervals"] > 3
          and old["claude", "b", "learned", None]["cost_intervals"] > 3
          and old["claude", "idle", "7d", None]["latest"] is None and ("openai", "unused", "codex", None) in old)

    # Data straddling the window start: the old computation started its filter at the window, the cache
    # at the first reading; after a restart inside the window both have the same stretches.
    start = NOW - DAY
    readings, traffic, reporters, earliest = REF.collect_audit(reversed(records), ACCOUNTS, PROVIDERS, start, NOW, PRICES)
    REF.add_claude_history(readings, weekly, ACCOUNTS, start, NOW)
    REF.add_provider_history(readings, provider, PROVIDERS, start, NOW)
    branches = built.open_part()
    aligned = checked = 0
    for key, series_points in readings.items():
        accepted = list(REF.accepted_readings(series_points))
        intervals = REF.measurement_intervals(accepted, 5, earliest)[0]
        mine = [series for series in (built.series.get(key), branches.get(key)) if series is not None]
        ours = [st[:3] for series in mine for st in series.stretches if st[0] >= start]
        restarts = [point.at for point, restart in accepted if restart]
        same = next((t for t in restarts if [i for i in intervals if i[0] >= t] == [i for i in ours if i[0] >= t]),
                    None)
        if restarts:
            checked += 1
            aligned += same is not None and same <= restarts[min(2, len(restarts) - 1)]
    check("a 1-day window of 3 days of data has the old stretches from the first restarts in it on",
          checked >= 4 and aligned == checked
          and keyed(built.report(NOW, days=1)["series"])["claude", "a", "5h", None]["intervals"]
          == sum(st[0] >= start for st in built.series["claude", "a", "5h", None].stretches
                 + branches["claude", "a", "5h", None].stretches))

    stepped = S.Install(root / "stepped", records, samples, points, rotate_every=700)
    cache, worst = step_through(stepped, start + 600, NOW, random.Random(5))
    stepped.at(NOW)
    check("updates every few minutes, with rotations, compressions and half-written lines, end where a "
          "fresh scan does", cache.report(NOW, billing=BILLING) == report)
    check("an update reads only what was written since the last one", worst < 1)
    check("a saved cache loads back to the same report",
          Q.QuotaCache.loads(cache.dumps(), ACCOUNTS, PROVIDERS, PRICES, 5, cache.fingerprint)
          .report(NOW, billing=BILLING) == report)
    newest = max(item[0] for item in cache.buffer)
    check("updates keep only a day of readings for the pace and about two hours of unfolded lines",
          all(not s.recent or s.recent[0][0] >= NOW - 2 * Q.MARGIN_S - DAY for s in cache.series.values())
          and all(item[0] >= newest - Q.MARGIN_S - Q.FOLD_STEP_S - 3600 for item in cache.buffer))

    # Forty days at a lower rate: history moves to the archive's day files and audit files are all
    # compressed. The archive lets a fresh scan see what the updates saw.
    start = NOW - 40 * DAY
    long_data = S.generate(start, NOW - 600, per_day=150, seed=11, max_duration=600)
    archived = S.Install(root / "archived", *long_data, rotate_every=500, keep_plain=0)
    cache, _ = step_through(archived, start + 600, NOW, random.Random(7), steps=(7200, 14400, 21600), days=45)
    archived.at(NOW)
    fresh = build(archived, NOW, 45)
    check("weekly and OpenAI history older than 31 days is read from the archive",
          any(archived.archive.glob("weekly-*.jsonl.gz")) and any(archived.archive.glob("quota-*.jsonl.gz"))
          and len(json.loads((archived.state / "usage_history.json").read_text())) < len(long_data[1]))
    check("forty days of updates and one scan of the archive give the same 40-day report",
          cache.report(NOW, days=40, billing=BILLING) == fresh.report(NOW, days=40, billing=BILLING))
    window = fresh.report(NOW, days=14)
    general = keyed(window["series"])["claude", "a", "7d", None]
    whole_span = keyed(fresh.report(NOW, days=40)["series"])["claude", "a", "7d", None]
    check("a 14-day report counts the stretches that start in it",
          0 < general["intervals"] < whole_span["intervals"]
          and sum(start >= NOW - 14 * DAY for start, *_ in fresh.series["claude", "a", "7d", None].stretches
                  + fresh.open_part()["claude", "a", "7d", None].stretches) == general["intervals"])

    # Files that do not continue what was read.
    start = NOW - 2 * DAY
    small = S.generate(start, NOW - 600, per_day=600, seed=5)
    install = S.Install(root / "small", *small, rotate_every=150, keep_plain=1)
    cache, _ = step_through(install, start + 600, NOW - DAY, random.Random(3))
    before = cache.report(NOW - DAY)
    rotated = sorted(install.logs.glob("audit-*"))
    rotated[0].unlink()
    cache, rebuilt = Q.refresh(cache, sources(install), ACCOUNTS, PROVIDERS, PRICES, NOW - DAY)
    check("the oldest rotated file pruned (audit_keep_days) keeps what was read from it",
          not rebuilt and cache.report(NOW - DAY) == before)
    rotated[3].unlink()
    cache, rebuilt = Q.refresh(cache, sources(install), ACCOUNTS, PROVIDERS, PRICES, NOW - DAY)
    check("a rotated file gone from the middle rebuilds the cache", rebuilt)
    data = install.audit.read_bytes()
    install.audit.unlink()
    install.audit.write_bytes(data)
    cache, rebuilt = Q.refresh(cache, sources(install), ACCOUNTS, PROVIDERS, PRICES, NOW - DAY)
    check("a live audit file replaced without a rotation rebuilds the cache", rebuilt)
    install.audit.write_bytes(data[:len(data) // 2])
    cache, rebuilt = Q.refresh(cache, sources(install), ACCOUNTS, PROVIDERS, PRICES, NOW - DAY)
    check("a truncated live audit file rebuilds the cache", rebuilt)
    os.rename(install.audit, install.logs / "audit-20000101T000000.000000Z.jsonl")
    install.audit.touch()
    cache, rebuilt = Q.refresh(cache, sources(install), ACCOUNTS, PROVIDERS, PRICES, NOW - DAY)
    check("a rotated file older than the newest one read rebuilds the cache", rebuilt)
    cache, rebuilt = Q.refresh(cache, sources(install), ACCOUNTS | {"c"}, PROVIDERS, PRICES, NOW - DAY)
    check("another set of accounts rebuilds the cache", rebuilt and cache.accounts == ACCOUNTS | {"c"})
    cache, _ = Q.refresh(cache, sources(install), ACCOUNTS, PROVIDERS, PRICES, NOW - DAY)
    cache, rebuilt = Q.refresh(cache, sources(install), ACCOUNTS, PROVIDERS, PRICES | {"opus": [1, 1]}, NOW - DAY)
    check("other prices rebuild the cache", rebuilt)
    cache, _ = Q.refresh(cache, sources(install), ACCOUNTS, PROVIDERS, PRICES, NOW - DAY)

    import importlib.util
    edited = root / "edited" / "quota_rate.py"
    edited.parent.mkdir()
    edited.write_text((ROOT / "quota_rate.py").read_text() + "\n# a comment\n")
    spec = importlib.util.spec_from_file_location("quota_rate_edited", edited)
    copy_module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(copy_module)
    key = Q.fingerprint(ACCOUNTS, PROVIDERS, PRICES)
    with patch.object(Q, "PARSER_VERSION", Q.PARSER_VERSION + 1):
        bumped = Q.fingerprint(ACCOUNTS, PROVIDERS, PRICES)
    check("an edit that keeps PARSER_VERSION keeps the cache; a bump or other prices rebuild it",
          copy_module.fingerprint(ACCOUNTS, PROVIDERS, PRICES) == key != bumped
          and Q.fingerprint(ACCOUNTS, PROVIDERS, PRICES | {"opus": [1, 1]}) != key)
    # Nits: coverage after skipped older files, and a number too large for an int in a saved cache.
    first = S.generate(NOW - 3 * DAY, NOW - 2 * DAY, per_day=300, seed=26)[0]
    second = S.generate(NOW - DAY, NOW - 600, per_day=300, seed=27)[0]
    gapped = S.Install(root / "gapped", first + second, [], {}, rotate_every=len(first))
    gapped.at(NOW)
    partial = build(gapped, NOW, 1.5)  # skips the first file, which ended before the horizon
    whole_build = build(gapped, NOW, 5)
    check("a cache that skipped older files does not claim to cover days it did not read",
          not partial.covers(NOW, 3) and partial.covers(NOW, 1) and whole_build.covers(NOW, 365))
    document = json.loads(gzip.decompress(cache.dumps()))
    check("a saved cache with a number out of range is not loaded",
          Q.QuotaCache.loads(gzip.compress(json.dumps(document | {"seq": 1e300}).replace("1e+300", "1e400").encode()),
                             ACCOUNTS, PROVIDERS, PRICES, 5, cache.fingerprint) is None)
    saved = root / Q.CACHE_NAME
    saved.write_bytes(cache.dumps())
    check("a saved cache loads when prices, accounts, providers and step match",
          Q.load_cache(saved, ACCOUNTS, PROVIDERS, PRICES) is not None
          and Q.load_cache(saved, ACCOUNTS, PROVIDERS, PRICES, min_step=10) is None
          and Q.load_cache(saved, ACCOUNTS, PROVIDERS - {"work"}, PRICES) is None)
    saved.write_bytes(cache.dumps()[:-100])
    check("a cache cut short by a crash is not loaded", Q.load_cache(saved, ACCOUNTS, PROVIDERS, PRICES) is None)
    document = json.loads(gzip.decompress(cache.dumps()))
    saved.write_bytes(gzip.compress(json.dumps(document | {"version": Q.CACHE_VERSION - 1}).encode()))
    check("a cache from an older version is not loaded", Q.load_cache(saved, ACCOUNTS, PROVIDERS, PRICES) is None)

    # A rotation between the directory listing and the opening of audit.jsonl (L4).
    racy = S.generate(NOW - DAY, NOW - 600, per_day=600, seed=8)
    install = S.Install(root / "racy", *racy, rotate_every=10_000)
    real_listdir = os.listdir

    def rotating_listdir(path):
        names = real_listdir(path)
        if not rotated_once:
            rotated_once.append(True)
            install.rotate(clock_now[0])
        return names

    rotated_once, clock_now = [], [NOW - DAY / 2]
    install.at(clock_now[0])
    with patch.object(Q.os, "listdir", rotating_listdir):
        cache = build(install, clock_now[0])
    clock_now[0] = NOW - DAY / 4
    install.at(clock_now[0])
    rotated_once.clear()
    with patch.object(Q.os, "listdir", rotating_listdir):
        cache, rebuilt = Q.refresh(cache, sources(install), ACCOUNTS, PROVIDERS, PRICES, clock_now[0])
    install.at(NOW)
    cache, rebuilt_after = Q.refresh(cache, sources(install), ACCOUNTS, PROVIDERS, PRICES, NOW)
    check("a rotation between listing the audit files and opening the live one loses nothing and rebuilds nothing",
          len(rotated_once) == 1 and len(list(install.logs.glob("audit-*"))) == 2
          and not rebuilt and not rebuilt_after and cache.report(NOW) == build(install, NOW).report(NOW))

    # Lateness is decided by each line's own write time, so updates of any spacing agree with a build (L2).
    spaced = S.generate(NOW - DAY, NOW - 600, per_day=400, seed=21, max_duration=60)[0]
    middle = dict(spaced[len(spaced) // 2])
    middle.setdefault("util_at", datetime.fromisoformat(middle["ts"]).timestamp())
    middle["util_at"] -= Q.MARGIN_S + 1800  # written 2 h 30 min after its headers
    middle.setdefault("util", {"7d": .5})
    middle.update(account="a", path="/v1/messages", method="POST")
    middle.pop("provider", None)
    middle.pop("admin", None)
    spaced[len(spaced) // 2] = middle
    install = S.Install(root / "spaced", spaced, [], {}, rotate_every=10_000)
    hourly, _ = step_through(install, NOW - DAY + 600, NOW, random.Random(2), steps=(3600,))
    fresh = build(install, NOW)
    check("updates an hour apart and a build agree on a line written 2 h 30 min late",
          hourly.late == fresh.late == 1 and hourly.report(NOW) == fresh.report(NOW))
    behind = S.Install(root / "behind", *S.generate(NOW - 10 * DAY, NOW - 600, per_day=600, seed=4), rotate_every=900)
    behind.at(NOW - 10 * DAY + 3600)
    cache = build(behind, NOW - 10 * DAY + 3600)
    behind.at(NOW)
    largest = []
    real_advance = Q.QuotaCache.advance

    def watched_advance(self, frontier):
        largest.append(len(self.buffer))
        return real_advance(self, frontier)

    with patch.object(Q.QuotaCache, "advance", watched_advance):
        cache, rebuilt = Q.refresh(cache, sources(behind), ACCOUNTS, PROVIDERS, PRICES, NOW)
    check("an update ten days behind folds as it reads instead of buffering ten days",
          not rebuilt and largest and max(largest) < 600 and cache.report(NOW) == build(behind, NOW).report(NOW))

    # Lines written after the update sampled `now` wait for the next update (M1).
    after = S.generate(NOW - DAY, NOW - 600, per_day=600, seed=22, max_duration=60)[0]
    install = S.Install(root / "after", after, [], {}, rotate_every=10_000)
    install.at(NOW - 7200)
    cache = build(install, NOW - 7200)
    install.at(NOW - 3600)  # written by NOW - 3600, read with a `now` sampled at NOW - 5400
    cache, _ = Q.refresh(cache, sources(install), ACCOUNTS, PROVIDERS, PRICES, NOW - 5400)
    waiting = install.audit.stat().st_size - cache.audit_hw["live"]["offset"]
    install.at(NOW)
    cache, rebuilt = Q.refresh(cache, sources(install), ACCOUNTS, PROVIDERS, PRICES, NOW)
    check("lines stamped after an update's now are left in place and counted by the next update",
          waiting > 0 and not rebuilt and cache.report(NOW) == build(install, NOW).report(NOW))

    # A line stamped days ahead (a clock set wrong) neither blocks nor makes its neighbours late (L1, M1).
    def ahead(record, days):
        at = datetime.fromisoformat(record["ts"]).timestamp() + days * DAY
        return json.dumps(dict(record, ts=S.iso(at))) + "\n"

    install = S.Install(root / "ahead", after, [], {}, rotate_every=10_000)
    install.at(NOW - DAY / 2)
    with open(install.audit, "a") as live:
        live.write(ahead(after[0], 3))
    install.at(NOW)
    clean = S.Install(root / "clean", after, [], {}, rotate_every=10_000)
    clean.at(NOW)
    check("a line dated three days ahead is skipped, and the lines after it are neither late nor held",
          build(install, NOW).late == 0 and build(install, NOW).report(NOW)["series"]
          == build(clean, NOW).report(NOW)["series"])
    install = S.Install(root / "ahead3", after, [], {}, rotate_every=150)
    install.at(NOW - DAY / 2)
    with open(install.audit, "a") as live:
        live.write(ahead(after[0], 3))
    install.at(NOW)
    check("a line dated days ahead in a rotated file is rejected without moving the frontier",
          build(install, NOW).late == 0 and build(install, NOW).report(NOW)["series"]
          == build(clean, NOW).report(NOW)["series"])

    # Read errors (L3): a damaged rotation of the live file read last rebuilds; an unreadable audit
    # directory still gives a report, with an audit source error.
    install = S.Install(root / "damaged", *S.generate(NOW - DAY, NOW - 600, per_day=600, seed=23), rotate_every=10_000)
    install.at(NOW - DAY / 2)
    cache = build(install, NOW - DAY / 2)
    install.at(NOW - DAY / 4)
    install.rotate(NOW - DAY / 4)
    rotated = install.rotated[-1]
    rotated.with_name(rotated.name + ".gz").write_bytes(gzip.compress(rotated.read_bytes())[:300])
    rotated.unlink()
    install.at(NOW)
    try:
        cache, rebuilt = Q.refresh(cache, sources(install), ACCOUNTS, PROVIDERS, PRICES, NOW)
        raised = None
    except Exception as exc:
        raised, rebuilt = exc, False
    check("a damaged rotation of the live file read last rebuilds the cache, which skips that file with a warning",
          raised is None and rebuilt and any("is damaged" in e for e in cache.report(NOW)["source_errors"]["audit"]))
    install.logs.chmod(0)
    try:
        report = Q.read_report(sources(install), ACCOUNTS, PROVIDERS, PRICES, NOW)
        unreadable = Q.build(sources(install), ACCOUNTS, PROVIDERS, PRICES, NOW)
    finally:
        install.logs.chmod(0o700)
    check("an unreadable audit directory gives the history's report with an audit source error",
          report["source_errors"]["audit"] == ["logs directory could not be read"]
          and keyed(report["series"])["claude", "a", "7d", None]["latest"] is not None
          and unreadable.incomplete)

    # A skipped rotated file (L4): no stretch spans what was not read, and the warning stays.
    def skipped_build(name, damage):
        install = S.Install(root / name, *S.generate(NOW - 2 * DAY, NOW - 600, per_day=1500, seed=24),
                            rotate_every=400, keep_plain=0)
        install.at(NOW - DAY / 2)
        files = sorted(install.logs.glob("audit-*.gz"))
        damaged = files[len(files) // 2]
        hole = Q.stamp_time(files[len(files) // 2 - 1].name[6:28]), Q.stamp_time(damaged.name[6:28])
        damaged.write_bytes(damage(damaged.read_bytes()))
        return install, damaged, hole, build(install, NOW - DAY / 2)

    def spanning(cache, start, end):
        return [st for series in cache.series.values() if series.stream for st in series.stretches
                if st[0] < end and st[1] > start]

    install, damaged, hole, cache = skipped_build("hole", lambda data: b"not gzip" + data[8:])
    unread = spanning(cache, *hole)
    install.at(NOW)
    cache, _ = Q.refresh(cache, sources(install), ACCOUNTS, PROVIDERS, PRICES, NOW)
    cache = Q.QuotaCache.loads(cache.dumps(), ACCOUNTS, PROVIDERS, PRICES, 5, cache.fingerprint)
    check("no stretch spans an unreadable rotated file, and later reports still name it",
          not unread and sum(len(s.stretches) for s in cache.series.values()) > 20
          and any(damaged.name in e for e in cache.report(NOW)["source_errors"]["audit"]))
    _, _, hole, cache = skipped_build("half", lambda data: data[:len(data) // 2])
    check("no stretch crosses the end of a file damaged part way", not spanning(cache, hole[1], hole[1]))

    # A request written more than MARGIN_S after its headers arrived is late for both.
    late = S.generate(NOW - DAY, NOW - 600, per_day=400, seed=9, max_duration=60)[0]
    stream = dict(late[len(late) // 2])
    if "util_at" in stream:
        stream["util_at"] -= Q.MARGIN_S + 3600
        late[len(late) // 2] = stream
    install = S.Install(root / "late", late, [], {}, rotate_every=10_000)
    cache, _ = step_through(install, NOW - DAY + 600, NOW, random.Random(1), steps=(600,))
    fresh = build(install, NOW)
    check("a reading written over two hours late is left out by updates and by a scan, and counted",
          cache.late == fresh.late == 1 and cache.report(NOW) == fresh.report(NOW))

    # The gateway's worker: load or build, extend, save 0600, report 14 days.
    gateway = S.Install(root / "gateway", *S.generate(NOW - 2 * DAY, NOW - 600, per_day=300, seed=2,
                                                       accounts=("acct-1",)), rotate_every=200)
    stop = threading.Event()
    path = gateway.state / Q.CACHE_NAME
    gateway_patch = dict(AUDIT_PATH=gateway.audit, HISTORY_PATH=gateway.state / "usage_history.json",
                         QUOTA_HISTORY_PATH=gateway.state / "provider_quota_history.json",
                         ARCHIVE_DIR=gateway.archive, QUOTA_CACHE_PATH=path, QUOTA_CACHE=None, QUOTA_QUICK=None)
    clock = [NOW - DAY]
    with patch.multiple(R, **gateway_patch), patch.object(R, "quota_histories", lambda: {"work": None}), \
            patch.object(R.time, "time", lambda: clock[0]):
        gateway.at(clock[0])
        payload, errors, write_error = R.compute_quota_rate(stop)
        quick = R.QUOTA_QUICK
        check("without a cache the worker first builds the last 15 days, reports them and keeps nothing",
              json.loads(payload)["status"] == "ready" and json.loads(payload)["summary"]
              and quick is not None and quick[1].horizon == clock[0] - 15 * DAY
              and R.QUOTA_CACHE is None and not path.exists())
        payload, errors, write_error = R.compute_quota_rate(stop)
        first = R.QUOTA_CACHE[1]
        check("the next run builds the whole cache once and saves it owner-only",
              write_error is None and path.exists() and stat.S_IMODE(path.stat().st_mode) == 0o600
              and json.loads(payload)["status"] == "ready" and first.built_at == clock[0]
              and first.horizon == clock[0] - Q.HORIZON_DAYS * DAY and R.QUOTA_QUICK is None)
        saved = path.read_bytes()
        clock[0] += 600
        gateway.at(clock[0])
        R.compute_quota_rate(stop)
        check("the next run extends the cache in memory and saves it only hourly",
              R.QUOTA_CACHE[1] is first and first.updated_at == clock[0] and first.built_at == NOW - DAY
              and path.read_bytes() == saved)
        clock[0] += 3000
        gateway.at(clock[0])
        R.compute_quota_rate(stop)
        check("an hour after the last save the cache is saved again",
              path.read_bytes() != saved and R.QUOTA_CACHE[2] == clock[0])
        clock[0] += 600
        gateway.at(clock[0])
        R.compute_quota_rate(stop)
        R.QUOTA_CACHE = None
        clock[0] += 600
        gateway.at(clock[0])
        R.compute_quota_rate(stop)
        check("after a restart the saved cache is loaded and extended, not rebuilt, with the same report",
              R.QUOTA_CACHE[1].built_at == NOW - DAY and R.QUOTA_CACHE[1].updated_at == clock[0]
              and R.QUOTA_CACHE[1].report(clock[0]) == Q.build(sources(gateway), {"acct-1", "acct-2"}, {"work"},
                                                                R.PRICES, clock[0]).report(clock[0]))
        path.write_bytes(path.read_bytes()[:50])
        R.QUOTA_CACHE = None
        clock[0] += 600
        gateway.at(clock[0])
        R.compute_quota_rate(stop)
        R.compute_quota_rate(stop)
        check("a damaged cache file is rebuilt from the archive", R.QUOTA_CACHE[1].built_at == clock[0])
        R.QUOTA_CACHE = None
        path.unlink()
        gateway.logs.chmod(0)
        try:
            payload, errors, write_error = R.compute_quota_rate(stop)
        finally:
            gateway.logs.chmod(0o700)
        check("a build without the audit reports its error but is neither kept nor saved",
              errors["audit"] == ["logs directory could not be read"] and R.QUOTA_CACHE is None
              and not path.exists() and json.loads(payload)["status"] == "ready")
        R.compute_quota_rate(stop)  # the whole build after the 15-day one
        clock[0] += 3600
        gateway.at(clock[0])
        kept = R.QUOTA_CACHE
        read = []
        real_ingest = Q.QuotaCache.ingest_audit

        def stopping_ingest(self, record):
            read.append(record)
            if len(read) == 5:
                stop.set()  # a shutdown in the middle of reading
            return real_ingest(self, record)

        with patch.object(Q.QuotaCache, "ingest_audit", stopping_ingest):
            try:
                R.compute_quota_rate(stop)
                stopped = False
            except Q.ScanStopped:
                stopped = True
        check("an update stopped mid-read leaves no half-updated cache behind",
              kept is not None and stopped and 5 <= len(read) < 20 and R.QUOTA_CACHE is None)

# The gateway's build is paced and waits for the rollup rebuild (M2).
class Waits:
    def __init__(self):
        self.waits = []

    def is_set(self):
        return False

    def wait(self, seconds):
        self.waits.append(seconds)
        return False


with tempfile.TemporaryDirectory(prefix="quota-pace-test-") as scratch:
    import time as clock_module
    install = S.Install(Path(scratch), *S.generate(NOW - DAY, NOW - 600, per_day=1500, seed=25), rotate_every=500)
    install.at(NOW)
    waits = Waits()
    began = clock_module.process_time()
    paced = Q.build(sources(install), ACCOUNTS, PROVIDERS, PRICES, NOW, pace=Q.pacer(waits, work=.01))
    worked = clock_module.process_time() - began
    check("a paced build rests about as long as it works, in steps of about the work slice",
          len(waits.waits) > 5 and all(.01 <= w < .5 for w in waits.waits) and sum(waits.waits) > worked / 3
          and paced.report(NOW) == build(install, NOW, 1).report(NOW))

    calls, stop = [], threading.Event()
    with patch.object(R, "compute_quota_rate", lambda s: calls.append(clock_module.monotonic()) or (b"{}", {}, None)), \
            patch.object(R, "finish_quota_rate", lambda *a: None):
        R.ROLLUP_IDLE.clear()
        loop = __import__("asyncio").new_event_loop()
        threading.Thread(target=R.quota_rate_worker, args=(loop, stop, 0, 3600), daemon=True).start()
        clock_module.sleep(.3)
        before = len(calls)
        R.ROLLUP_IDLE.set()
        for _ in range(50):
            if calls:
                break
            clock_module.sleep(.05)
        stop.set()
        loop.close()
    check("the quota worker waits for the rollup rebuild before its first run", before == 0 and len(calls) == 1)

    calls, stop = [], threading.Event()

    def quick_then_full(_):
        calls.append(len(calls))
        R.QUOTA_QUICK = ("quick", None) if len(calls) == 1 else None
        return b"{}", {}, None

    with patch.object(R, "compute_quota_rate", quick_then_full), patch.object(R, "finish_quota_rate", lambda *a: None), \
            patch.object(R, "QUOTA_QUICK", None):
        loop = __import__("asyncio").new_event_loop()
        threading.Thread(target=R.quota_rate_worker, args=(loop, stop, 0, 3600), daemon=True).start()
        for _ in range(60):
            if len(calls) >= 2:
                break
            clock_module.sleep(.05)
        stop.set()
        loop.close()
    check("after the 15-day report the worker starts the whole build at once, not 10 minutes later",
          len(calls) == 2)

# A plan change inside the window: gmail on Max, then Ultra (weight 2, $200) from 2026-09-20.
with tempfile.TemporaryDirectory(prefix="quota-plan-test-") as scratch:
    from pricing import load_billing
    from quota_synth import iso
    root = Path(scratch)
    audit = root / "audit.jsonl"
    max_week, ultra_week = NOW - 3.5 * DAY, NOW - 8 * 3600  # 2026-09-18 and 2026-09-21, UTC

    def request(at, used, dollars, reset, short_reset=None, account="gmail"):
        # claude-opus-5-5 output costs $20 per MTok
        row = {"ts": iso(at), "util_at": at - 1, "account": account, "path": "/v1/messages", "method": "POST",
               "model": "claude-opus-5-5", "usage": {"output_tokens": int(dollars * 50_000)},
               "util": {"7d": used}, "ratelimit": {"unified-7d-reset": str(reset)}}
        if short_reset:  # the 5-hour limit rises alike
            row["util"]["5h"] = used
            row["ratelimit"]["unified-5h-reset"] = str(short_reset)
        return row

    rows = [{"ts": iso(max_week - 3600), "account": "gmail", "path": "/v1/models", "method": "GET"}]
    rows += [request(max_week + h * 3600, .1 * (h + 1), 10 * bool(h), NOW + 3 * DAY, max_week + 4.5 * 3600)
             for h in range(4)]
    rows += [request(ultra_week + h * 3600, .1 * (h + 5), 15 * bool(h), NOW + 6 * DAY, ultra_week + 4.5 * 3600)
             for h in range(4)]
    # One stretch from Max into Ultra: valued at Ultra, its plan at the end.
    rows += [request(max_week, .1, 0, NOW + 3 * DAY, account="span"), request(ultra_week, .2, 10, NOW + 3 * DAY,
                                                                               account="span")]
    rows.sort(key=lambda row: row["ts"])
    audit.write_text("".join(json.dumps(row) + "\n" for row in rows))
    plans, timelines, errors = load_billing(None, [{"name": "gmail", "billing": [
        {"from": "2026-09-01", "plan": "max"}, {"from": "2026-09-20", "plan": "ultra", "renews": True}]},
        {"name": "span", "billing": [{"from": "2026-09-01", "plan": "max"}, {"from": "2026-09-20", "plan": "ultra"}]}])
    accounts = {"gmail", "plain", "span"}
    cache = Q.build(Q.Sources(audit, root / "none.json", root / "none.json"), accounts, set(), PRICES, NOW,
                    horizon=NOW - 14 * DAY)
    week = keyed(cache.report(NOW, billing=(plans, timelines))["series"])["claude", "gmail", "7d", None]
    max_price, ultra_price = (Q.subscription_window_price(price, 10080) for price in (100, 200))
    check("each stretch is valued against the plan in force at its end, and the multiple is their median",
          not errors and week["intervals"] == 6 and week["plans"] == {"max": 3, "ultra": 3}
          and week["plan"] == "ultra" and math.isclose(week["subscription_window_usd"], ultra_price)
          and math.isclose(week["value_multiple"]["median"], (100 / max_price + 150 / ultra_price) / 2)
          and math.isclose(week["value_multiple"]["q1"], 150 / ultra_price)
          and math.isclose(week["value_multiple"]["q3"], 100 / max_price))
    check("cost and tokens per point are in points of the current plan: a Max point is half an Ultra one",
          week["usd_per_percent"] == {"median": 1.75, "q1": 1.5, "q3": 2.0}
          and week["tokens_per_percent"]["output_tokens"] == 87_500
          and week["remaining"]["usd"] == 20 * 1.75)
    report = keyed(cache.report(NOW, billing=(plans, timelines))["series"])
    short = report["claude", "gmail", "5h", None]
    max_short, ultra_short = (Q.subscription_window_price(price, 300) for price in (100, 200))
    check("5-hour figures are not scaled by the weekly weight; their value still uses each stretch's plan",
          short["intervals"] == 6 and short["usd_per_percent"]["median"] == 1.25
          and short["tokens_per_percent"]["output_tokens"] == 62_500
          and math.isclose(short["value_multiple"]["median"], (100 / max_short + 150 / ultra_short) / 2))
    span = report["claude", "span", "7d", None]
    check("a stretch from Max into Ultra is valued at Ultra, the plan at its end",
          span["intervals"] == 1 and span["plans"] == {"ultra": 1} and span["usd_per_percent"]["median"] == 1.0
          and math.isclose(span["value_multiple"]["median"], 100 / ultra_price))
    rows = [dict(row, account="plain") for row in rows if row["account"] == "gmail"]
    audit.write_text("".join(json.dumps(row) + "\n" for row in rows))
    cache = Q.build(Q.Sources(audit, root / "none.json", root / "none.json"), accounts, set(), PRICES, NOW,
                    horizon=NOW - 14 * DAY)
    week = keyed(cache.report(NOW, billing=(plans, timelines))["series"])["claude", "plain", "7d", None]
    check("an account without billing keeps unscaled figures and no value",
          week["usd_per_percent"]["median"] == 1.25 and week["value_multiple"] is None and week["plans"] == {})

    # The installed command, as root would run it: -I, release files only.
    import shutil
    import subprocess
    release = root / "release"
    (release / "deploy").mkdir(parents=True)
    for name in ("deploy/claude_rotate_admin.py", "api_key_config.py", "pricing.py", "quota_rate.py", "statefile.py"):
        shutil.copyfile(ROOT / name, release / name)
    etc, logs, state = root / "etc/claude-rotate", root / "var/log/claude-rotate", root / "var/lib/claude-rotate"
    for path in (etc, logs, state):
        path.mkdir(parents=True)
    (etc / "config.json").write_text(json.dumps({"accounts": [{"name": "gmail", "token_file": "gmail.token", "billing": [
        {"from": "2026-09-01", "plan": "max"}, {"from": "2026-09-20", "plan": "ultra", "renews": True}]}],
        "devices": {}}))
    # September's lines in a rotated file, as the gateway leaves them; the live file starts empty.
    (logs / f"audit-{S.stamp(NOW)}.jsonl").write_text("".join(json.dumps(dict(row, account="gmail")) + "\n"
                                                             for row in rows))
    (logs / "audit.jsonl").touch()

    def admin(*args):
        return subprocess.run([sys.executable, "-I", str(release / "deploy/claude_rotate_admin.py"), "quota-rate", *args],
                              env=dict(os.environ, CLAUDE_ROTATE_PREFIX=str(root)), cwd=root,
                              capture_output=True, text=True, timeout=60)

    result = admin("--days", "365")
    check("quota-rate names the plans a series' stretches were valued against",
          result.returncode == 0 and "Plans: max (3 intervals), ultra (3 intervals); cost and tokens per point "
          "in ultra points" in result.stdout)

    # quota-rate --days N reads the gateway's cache when it covers N days.
    import time as clock
    saved = state / Q.CACHE_NAME
    cli_sources = Q.Sources(logs / "audit.jsonl", state / "usage_history.json",
                            state / "provider_quota_history.json", state / "history")
    gmail = {"gmail"}

    def stretch_figures(report):
        return [{k: row[k] for k in ("name", "limit", "intervals", "usd_per_percent", "value_multiple", "plans",
                                     "tokens_per_percent")} for row in report["series"]]

    scanned = json.loads(admin("--days", "365", "--json").stdout)
    saved.write_bytes(Q.build(cli_sources, gmail, set(), PRICES, clock.time()).dumps())
    before = saved.read_bytes(), saved.stat().st_mtime_ns
    with open(logs / "audit.jsonl", "a") as live:
        live.write(json.dumps(dict(request(clock.time() - 60, .85, 15, NOW + 6 * DAY), account="gmail")) + "\n")
    result = admin("--days", "365", "--json")
    report = json.loads(result.stdout)
    week = keyed(report["series"])["claude", "gmail", "7d", None]
    check("quota-rate answers from the gateway's cache when it covers the days, plus the lines written since",
          result.returncode == 0 and report["computed_from"]["cache"] and week["latest"]["used_percent"] == 85
          and stretch_figures(report) == stretch_figures(scanned) and not scanned["computed_from"]["cache"])
    check("the command leaves the gateway's cache file alone",
          (saved.read_bytes(), saved.stat().st_mtime_ns) == before and "from the gateway's cache" in admin().stdout)
    saved.write_bytes(Q.build(cli_sources, gmail, set(), PRICES, clock.time(), horizon=clock.time() - 30 * DAY).dumps())
    short = json.loads(admin("--days", "365", "--json").stdout)
    check("days the cache does not cover are computed from the audit and history files",
          not short["computed_from"]["cache"] and stretch_figures(short) == stretch_figures(report)
          and json.loads(admin("--days", "30", "--json").stdout)["computed_from"]["cache"])
    check("another step, or a damaged cache, is computed from the files",
          not json.loads(admin("--min-step", "10", "--json").stdout)["computed_from"]["cache"]
          and (saved.write_bytes(b"junk") or True)
          and not json.loads(admin("--json").stdout)["computed_from"]["cache"]
          and "from a scan of the audit and history files" in admin().stdout)
    logs.chmod(0)
    try:
        result = admin("--json")
    finally:
        logs.chmod(0o700)
    check("quota-rate with an unreadable audit directory reports the error, without a traceback",
          result.returncode == 0 and "Traceback" not in result.stderr
          and json.loads(result.stdout)["source_errors"]["audit"] == ["claude-rotate directory could not be read"])

print(f"all {PASS} checks passed")
