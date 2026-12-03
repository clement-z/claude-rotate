"""Rotated audit files are compressed and kept; every reader takes .gz like plain files."""
import contextlib
import copy
import gzip
import io
import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import quota_rate as Q  # noqa: E402
import rotator as R  # noqa: E402

PASS = 0
NOW = time.time()
EMPTY_ROLLUP = copy.deepcopy(R.ROLLUP)


def check(name, cond):
    global PASS
    print(("ok  " if cond else "FAIL") + " " + name)
    if not cond:
        sys.exit(1)
    PASS += 1


def row(n, at):
    return {"ts": time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(at)), "device": "laptop", "account": "a",
            "model": "claude-opus-5", "path": "/v1/messages", "status": 200, "n": n,
            "usage": {"input_tokens": 10 + n, "output_tokens": 5, "cache_read_input_tokens": 0,
                      "cache_creation_input_tokens": 0}}


def lines(path):
    return [json.loads(line)["n"] for line in path.read_text().splitlines()]


def reader(audit, **kw):
    """quota_rate's reader: every record number, newest first, and the warnings."""
    errors = []
    got = [json.loads(line)["n"] for line in Q.audit_log_lines(audit, {}, errors=errors, **kw)]
    return got, errors


def rollup(audit):
    """The rollup rebuild over these audit files: requests by device."""
    with patch.object(R, "AUDIT_PATH", audit), patch.object(R, "USAGE_PATH", audit.parent / "missing.json"), \
            patch.object(R, "ROLLUP", copy.deepcopy(EMPTY_ROLLUP)), patch.object(R, "HISTORY", []):
        R.load_rollup()
        return R.ROLLUP["total"]["device"].get("laptop", {}).get("requests", 0)


def rotate_all(tmp, count=30, per_day=3):
    """An audit log written through the gateway with tiny files: count records, rotated many times."""
    audit = tmp / "audit.jsonl"
    with patch.object(R, "AUDIT_PATH", audit), patch.object(R, "AUDIT_MAX_BYTES", 4096), \
            patch.object(R, "roll_up", lambda *a, **k: None), patch.object(R, "note_burn", lambda rec: None):
        for n in range(count):
            R._write_audit(row(n, NOW - (count - n) * 86400 / per_day) | {"pad": "x" * 900})
        if (thread := R._AUDIT_JOB["thread"]) is not None:
            thread.join()  # it reads AUDIT_PATH
    return audit


def compress(audit, keep_days=0, now=None):
    with patch.object(R, "AUDIT_PATH", audit), patch.object(R, "AUDIT_KEEP_DAYS", keep_days):
        R.maintain_audit_files(NOW if now is None else now)


base = Path(tempfile.mkdtemp())

# Rotation renames to a dated name at once; the compression thread makes it .gz and removes the plain copy.
plain_dir = base / "plain"
plain_dir.mkdir()
with patch.object(R, "start_audit_compression", lambda: None):
    audit = rotate_all(plain_dir)
names = sorted(p.name for p in plain_dir.iterdir())
check("rotation renames the live file to audit-STAMP.jsonl, in time order",
      len(names) > 5 and names[-1] == "audit.jsonl"
      and all(Q.audit_name("audit.jsonl")[2].fullmatch(n) for n in names[:-1]))
expected = list(range(29, -1, -1))
check("the reader reads plain rotated files newest first", reader(audit) == (expected, []))
check("the rollup rebuild reads them", rollup(audit) == 30)
packed_dir = base / "packed"
shutil.copytree(plain_dir, packed_dir)
packed = packed_dir / "audit.jsonl"
compress(packed)
gz = sorted(p.name for p in packed_dir.glob("audit-*.jsonl.gz"))
check("compression leaves a .gz per rotated file and no plain copy",
      len(gz) == len(names) - 1 and not list(packed_dir.glob("audit-*.jsonl")) and not list(packed_dir.glob(".*")))
check("compressed files are private", all(p.stat().st_mode & 0o777 == 0o600 for p in packed_dir.glob("*.gz")))
check("readers see the same records from .gz files", reader(packed) == (expected, []) and rollup(packed) == 30)
with patch.object(R, "AUDIT_PATH", packed):
    check("the stats cache learns the latest rotation from the names",
          abs(R.latest_audit_rotation() - Q.stamp_time(gz[-1][6:28])) < 1e-6)
size = sum(p.stat().st_size for p in packed_dir.glob("*.gz"))
check("compression shrinks them", size < sum(p.stat().st_size for p in plain_dir.glob("audit-*")) / 3)

# A scan by time opens only the files that reach into it: a damaged file before `since` is never read.
old = sorted(packed_dir.glob("audit-*.jsonl.gz"))
since = (Q.stamp_time(old[1].name[6:28]) + Q.stamp_time(old[2].name[6:28])) / 2  # old[0] and old[1] end before it
skipped = sum(len(gzip.decompress(f.read_bytes()).splitlines()) for f in old[:2])
got, errors = reader(packed, since=since)
check("a scan since a time reads the files rotated after it and stops at the first rotated before it",
      not errors and skipped >= 2 and got == expected[:30 - skipped])
old[0].write_bytes(b"\x1f\x8b damaged")
check("so a damaged file older than that is not read", reader(packed, since=since)[1] == [])
got, errors = reader(packed)
check("a damaged .gz is skipped with a warning, the rest still read",
      len(errors) == 1 and old[0].name in errors[0] and 0 < len(got) < 30)
stderr = io.StringIO()
with contextlib.redirect_stderr(stderr):
    check("the rollup rebuild skips it with a warning", 0 < rollup(packed) < 30 and old[0].name in stderr.getvalue())
    no_errors = [json.loads(line)["n"] for line in Q.audit_log_lines(packed, {})]
check("without an error list the reader warns on stderr", no_errors == got and old[0].name in stderr.getvalue())
old[0].unlink()

# A rebuild over more audit than ROLLUP_SYNC_BYTES runs after startup, in a thread, with the totals
# marked rebuilding; what is written after startup is rolled up live and counted once.
import asyncio  # noqa: E402
bg_dir = base / "background"
shutil.copytree(packed_dir, bg_dir)
bg = bg_dir / "audit.jsonl"
usage = bg_dir / "device_usage.json"
before = len(reader(bg)[0])
with patch.object(R, "AUDIT_PATH", bg), patch.object(R, "USAGE_PATH", usage), \
        patch.object(R, "ROLLUP", copy.deepcopy(EMPTY_ROLLUP)), patch.object(R, "HISTORY", []), \
        patch.object(R, "ROLLUP_SYNC_BYTES", 0), patch.object(R, "ROLLUP_BATCH", 4), patch.object(R, "ROLLUP_WARN_S", 0):
    R.load_rollup(background=True)
    requests = lambda: R.ROLLUP["total"]["device"].get("laptop", {}).get("requests", 0)  # noqa: E731
    check("a large rebuild waits for startup and says so", R.ROLLUP_REBUILD is not None and requests() == 0
          and R.usage_periods()["rebuilding"] is True)
    late = row(99, NOW)
    with bg.open("a") as f:
        f.write(json.dumps(late) + "\n")
    R.roll_up(late, late["ts"][:10])
    R.save_rollup()
    check("partial totals are not saved while rebuilding", not usage.exists())

    async def rebuild():
        R.start_rollup_rebuild(asyncio.get_running_loop())
        for _ in range(500):
            if not R.ROLLUP.get("rebuilding"):
                return True
            await asyncio.sleep(0.01)
        return False

    stderr = io.StringIO()
    with contextlib.redirect_stderr(stderr):
        finished = asyncio.run(rebuild())
    check("the thread adds every older record once, the live one is not counted twice",
          finished and requests() == before + 1 and R.ROLLUP_REBUILD is None)
    check("a long rebuild warns as it goes", "rebuilding device_usage.json from the audit logs for" in stderr.getvalue())
    usage.write_text(json.dumps(dict(R.ROLLUP, rebuilding=True)))
    R.ROLLUP = copy.deepcopy(EMPTY_ROLLUP)  # a fresh process
    R.load_rollup()
    check("totals an earlier build saved while rebuilding are rebuilt again at the next start",
          requests() == before + 1 and "rebuilding" not in R.ROLLUP)

# An interrupted partial rebuild (a usable file missing a ledger) leaves the file as it was: the next
# start redoes the same rebuild instead of rebuilding everything from the audit alone.
partial_dir = base / "partial"
shutil.copytree(packed_dir, partial_dir)
partial, saved_usage = partial_dir / "audit.jsonl", partial_dir / "device_usage.json"
prior = dict(copy.deepcopy(EMPTY_ROLLUP), since="2025-01-01")
prior["total"]["device"]["laptop"] = {"requests": 1000, "cost_usd": 50.0}
del prior["quota"]  # an older file: the ledger is rebuilt, the totals kept
saved_usage.write_text(json.dumps(prior))
with patch.object(R, "AUDIT_PATH", partial), patch.object(R, "USAGE_PATH", saved_usage), \
        patch.object(R, "ROLLUP", copy.deepcopy(EMPTY_ROLLUP)), patch.object(R, "HISTORY", []), \
        patch.object(R, "ROLLUP_SYNC_BYTES", 0):
    R.load_rollup(background=True)
    R.save_rollup()
    check("nothing is saved while rebuilding: the file before the rebuild stays",
          json.loads(saved_usage.read_text()) == prior and R.ROLLUP["rebuilding"] is True)
    R.ROLLUP = copy.deepcopy(EMPTY_ROLLUP)  # a restart
    R.load_rollup()
    check("the next start keeps the all-time totals and builds the ledger",
          R.ROLLUP["total"]["device"]["laptop"]["requests"] == 1000 and "quota" in R.ROLLUP
          and R.ROLLUP["since"] == "2025-01-01")
    R.save_rollup()
    check("once rebuilt it is saved", "quota" in json.loads(saved_usage.read_text()))

# One record that cannot be rolled up is skipped, counted and warned about once; the rest are added.
stderr = io.StringIO()
with patch.object(R, "ROLLUP", copy.deepcopy(EMPTY_ROLLUP)), contextlib.redirect_stderr(stderr):
    good, bad = row(1, NOW), dict(row(2, NOW), usage="not a dict")
    R.apply_rollup_batch([bad, good, bad], (False, False, False, False, True))
    check("a bad record is skipped, the batch goes on",
          R.ROLLUP["total"]["device"]["laptop"]["requests"] == 1 and stderr.getvalue().count("skipped") == 1)

# The thread waits after each batch about as long as the batch held the event loop.
check("batches are small", R.ROLLUP_BATCH <= 500)
sources = [(base / "packed" / "audit.jsonl", None, None)]
calls = []
started = time.monotonic()
with patch.object(R, "ROLLUP_BATCH", 1):
    R.rebuild_rollup({"sources": sources, "flags": None}, lambda batch, flags: calls.append(len(batch)) or 0.02,
                     __import__("threading").Event())
check("and paced: each batch is followed by a pause as long as it took",
      calls and time.monotonic() - started >= 0.02 * len(calls) * 0.9)

# A crash between the .gz rename and removing the plain file: both exist, readers count it once,
# and the next start removes the plain one. A leftover temporary file is removed.
crash_dir = base / "crash"
shutil.copytree(plain_dir, crash_dir)
crash = crash_dir / "audit.jsonl"
first = sorted(crash_dir.glob("audit-*.jsonl"))[0]
first.with_name(first.name + ".gz").write_bytes(gzip.compress(first.read_bytes()))
(crash_dir / f".{sorted(crash_dir.glob('audit-*.jsonl'))[1].name}.gz.tmp").write_bytes(b"half a file")
check("a rotated file present both plain and compressed is read once", reader(crash) == (expected, [])
      and rollup(crash) == 30)
compress(crash)
check("the next run finishes the job: no plain copy, no temporary file, every record once",
      sorted(p.name for p in crash_dir.iterdir()) == sorted(gz) + ["audit.jsonl"] and reader(crash) == (expected, []))

# A file compressed after the reader listed it is read from its .gz.
race_dir = base / "race"
shutil.copytree(plain_dir, race_dir)
race = race_dir / "audit.jsonl"
listing = os.listdir(race_dir)
compress(race)
with patch.object(os, "listdir", lambda d: listing):
    check("a plain file gone since the listing is read from its .gz", reader(race) == (expected, []))

# Numbered copies from earlier releases get dated names (from their mtimes, order kept) and are compressed.
legacy_dir = base / "legacy"
legacy_dir.mkdir()
legacy = legacy_dir / "audit.jsonl"
for n, rows in ((3, [0, 1]), (2, [2, 3]), (1, [4])):
    path = legacy_dir / f"audit.jsonl.{n}"
    path.write_text("".join(json.dumps(row(i, NOW - 100 + i)) + "\n" for i in rows))
    os.utime(path, (NOW - 50, NOW - 50))  # equal mtimes: the numbers still order them
legacy.write_text(json.dumps(row(5, NOW)) + "\n")
check("numbered copies are read after the dated ones, .1 first", reader(legacy) == ([5, 4, 3, 2, 1, 0], []))
compress(legacy)
check("they move to dated .gz files in the same order",
      sorted(p.name for p in legacy_dir.iterdir())[-1] == "audit.jsonl" and len(list(legacy_dir.glob("*.gz"))) == 3
      and reader(legacy) == ([5, 4, 3, 2, 1, 0], []) and rollup(legacy) == 6)

# audit_keep_days deletes compressed files rotated before then; plain and newer ones stay.
keep_dir = base / "keep"
shutil.copytree(plain_dir, keep_dir)
keep = keep_dir / "audit.jsonl"
plain_names = sorted(p.name for p in keep_dir.glob("audit-*.jsonl"))
for name in plain_names[:3]:  # compressed already; the rest still plain
    path = keep_dir / name
    path.with_name(name + ".gz").write_bytes(gzip.compress(path.read_bytes()))
    path.unlink()
cut = (Q.stamp_time(plain_names[1][6:28]) + Q.stamp_time(plain_names[2][6:28])) / 2  # after the first two
compress(keep, keep_days=0, now=NOW + 3650 * 86400)
check("unset, nothing is deleted", len(list(keep_dir.glob("audit-*.gz"))) == len(plain_names))
for name in plain_names[3:]:  # make the rest plain again
    path = keep_dir / (name + ".gz")
    path.with_name(name).write_bytes(gzip.decompress(path.read_bytes()))
    path.unlink()
with patch.object(R, "AUDIT_PATH", keep), patch.object(R, "AUDIT_KEEP_DAYS", 1), \
        patch.object(R, "rotated_audit_path", side_effect=AssertionError("renamed")), \
        patch.object(R.gzip, "GzipFile", side_effect=OSError("not compressing in this check")):
    R.maintain_audit_files(cut + 86400)
    R.AUDIT_ERRORS.clear()
left = sorted(p.name for p in keep_dir.iterdir())
check("audit_keep_days prunes only compressed files rotated before the cut",
      plain_names[0] + ".gz" not in left and plain_names[1] + ".gz" not in left and plain_names[2] + ".gz" in left
      and len(left) == len(plain_names) - 2 + 1)
check("plain files are not pruned", all(n in left for n in plain_names[3:]))

# The gateway: a rotation starts the compression thread; a failed compression is a storage error.
live_dir = base / "live"
live_dir.mkdir()
live = rotate_all(live_dir, count=12)
check("the gateway compresses in a thread after a rotation",
      list(live_dir.glob("*.gz")) and not list(live_dir.glob("audit-*.jsonl")) and reader(live)[0] == list(range(11, -1, -1)))
with patch.object(R, "AUDIT_PATH", live), patch.object(R.os, "fsync", side_effect=OSError(28, "No space left")):
    (live_dir / "audit-20260101T000000.000000Z.jsonl").write_text(json.dumps(row(99, NOW)) + "\n")
    R.maintain_audit_files(NOW)
    R.report_audit_errors()
check("a failed compression keeps the plain file, removes its temporary one and is a storage error",
      (live_dir / "audit-20260101T000000.000000Z.jsonl").exists() and not list(live_dir.glob(".*"))
      and R.STORAGE_ERRORS["audit_compress"]["count"] >= 1)

print(f"\nall {PASS} checks passed")
