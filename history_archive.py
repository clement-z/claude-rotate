"""History that left the 31-day live window, kept in the state directory as one gzip JSON-lines file
per kind and UTC day (`history/weekly-2026-11-02.jsonl.gz`). A file is written whole and renamed into
place, so a crash leaves the old file or the new one; a batch archived twice (a crash between the
archive write and the live file's) reads back once. Never read at startup: only a request for more
than the live window reads it, in a worker thread, thinned and cached until the next write."""
import calendar
import gzip
import json
import math
import os
import re
import threading
import time
import zlib
from pathlib import Path

import providers

DAY = 86400
SLOT_S = 1800  # the finest step served from the archive
TARGET_POINTS = 1500  # per series: coarser steps beyond about 31 days, so a year is about 1500 points
CACHE_MAX = 8


class Busy(Exception):
    """A reader holds the archive: append again later rather than wait on the event loop."""


def gunzip_salvage(data: bytes) -> tuple:
    """(what decompresses, None or the error that stopped it): the members before a damaged or
    truncated one, and the start of that one."""
    out, pos = bytearray(), 0
    while pos < len(data):
        member = zlib.decompressobj(31)
        try:
            while pos < len(data) and not member.eof:
                chunk = data[pos:pos + 65536]
                pos += len(chunk)
                out += member.decompress(chunk)
        except zlib.error as exc:
            return bytes(out), exc
        if not member.eof:
            return bytes(out), EOFError("the file ends inside a compressed member")
        pos -= len(member.unused_data)
    return bytes(out), None


def utc_day(ts: float) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(ts))


def day_start(day: str) -> int:
    return calendar.timegm(time.strptime(day, "%Y-%m-%d"))


def step_for(span: float) -> int:
    """The thinning step for `span` seconds of archive: 30 minutes, or coarser in 30-minute steps."""
    return max(SLOT_S, math.ceil(span / TARGET_POINTS / SLOT_S) * SLOT_S)


class Archive:
    """`ts(record)` gives a record's time, `key(record)` its series (records of one series and time are
    one record) and `valid(record)` whether a line read back is a record at all."""

    def __init__(self, directory: Path, kind: str, ts, key, valid):
        self.dir, self.kind, self.ts, self.key, self.valid = directory, kind, ts, key, valid
        self.name = re.compile(re.escape(kind) + r"-(\d{4}-\d\d-\d\d)\.jsonl\.gz")
        self.lock = threading.Lock()  # one reader fills the cache; writes happen on the event loop
        self.generation = 0
        self.cache: dict = {}
        self.listed: list | None = None
        self.first: tuple | None = None  # (day, exact oldest time in it), once that file was read

    def at(self, directory: Path) -> "Archive":
        """The same kind of archive in another directory (for tests)."""
        return Archive(directory, self.kind, self.ts, self.key, self.valid)

    def path(self, day: str) -> Path:
        return self.dir / f"{self.kind}-{day}.jsonl.gz"

    def days(self) -> list:
        """The archived UTC days, oldest first: a directory listing, cached until the next write."""
        if self.listed is None:
            try:
                names = os.listdir(self.dir)
            except OSError:
                names = []
            self.listed = sorted(m[1] for n in names if (m := self.name.fullmatch(n)))
        return self.listed

    def oldest(self) -> float | None:
        """The oldest archived time: exact once the oldest file was read, else the start of its day."""
        days = self.days()
        if not days:
            return None
        if self.first and self.first[0] == days[0]:
            return self.first[1]
        return day_start(days[0])

    def read_day(self, day: str) -> tuple:
        """(the valid records of one day file, None or what damaged it): a damaged file gives what can
        still be read, lines that are not JSON skipped. Raises OSError when the file cannot be read."""
        out = []
        data, problem = gunzip_salvage(self.path(day).read_bytes())
        for line in data.splitlines():
            if line.strip():
                try:
                    record = json.loads(line)
                except (ValueError, RecursionError) as exc:
                    problem = problem or exc
                    continue
                if self.valid(record):
                    out.append(record)
        return out, problem

    def append(self, records: list) -> list:
        """Add records to their days' files. Returns (file name, error) for each damaged file found,
        which is renamed with a .damaged suffix and replaced. Raises OSError when a file cannot be
        written, and Busy when a reader holds the archive: the caller keeps the records and tries again
        later. What a damaged file still holds is kept; the file itself is kept aside as .damaged."""
        damaged, by_day = [], {}
        for record in records:
            by_day.setdefault(utc_day(self.ts(record)), []).append(record)
        if not self.lock.acquire(blocking=False):
            raise Busy
        try:
            try:
                self.dir.mkdir(mode=0o700, exist_ok=True)
                for day, batch in sorted(by_day.items()):
                    path = self.path(day)
                    try:
                        old, problem = self.read_day(day)
                    except FileNotFoundError:
                        old, problem = [], None
                    if problem is not None:
                        damaged.append((path.name, problem))
                        os.replace(path, path.with_name(path.name + ".damaged"))
                    merged = {(self.key(r), self.ts(r)): r for r in old + batch}
                    lines = [json.dumps(merged[k], separators=(",", ":"))
                             for k in sorted(merged, key=lambda k: (k[1], str(k[0])))]
                    data = gzip.compress(("\n".join(lines) + "\n").encode(), mtime=0)
                    providers.write_private(path, data, backup=False)
            finally:
                self.generation += 1
                self.cache.clear()
                self.listed = None
        finally:
            self.lock.release()
        return damaged

    def window(self, start: float, end: float) -> tuple:
        """Records from `start` to before `end`, oldest first, the latest per series in each thinning
        step, and (file name, error) for each damaged or unreadable file. Cached until the next write,
        unless a file could not be read."""
        step = step_for(end - start)
        first_day, last_day = utc_day(start), utc_day(end - 1)
        with self.lock:
            generation, cached = self.generation, self.cache.get((first_day, last_day, step))
            if cached is None:
                cached, transient = self._read(first_day, last_day, step)
                if generation == self.generation and not transient:  # a read error may pass
                    if len(self.cache) >= CACHE_MAX:
                        self.cache.clear()
                    self.cache[(first_day, last_day, step)] = cached
        records, damaged = cached
        return [r for r in records if start <= self.ts(r) < end], damaged

    def _read(self, first_day: str, last_day: str, step: int) -> tuple:
        days = self.days()
        latest, damaged, transient = {}, [], False
        for day in days:
            if not first_day <= day <= last_day:
                continue
            try:
                records, problem = self.read_day(day)
            except FileNotFoundError:
                continue  # deleted since the listing
            except OSError as exc:  # EIO, EMFILE: not the file's fault
                damaged.append((self.path(day).name, exc))
                transient = True
                continue
            if problem is not None:
                damaged.append((self.path(day).name, problem))
            if day == days[0] and records:
                self.first = (day, min(self.ts(r) for r in records))
            for record in records:
                slot = (self.key(record), int(self.ts(record) // step))
                if slot not in latest or self.ts(record) >= self.ts(latest[slot]):
                    latest[slot] = record
        return (sorted(latest.values(), key=self.ts), damaged), transient
