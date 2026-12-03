"""Quota-rate estimates from gateway audit and quota samples.

Readings (Claude utilization headers in the audit, weekly samples, OpenAI quota readings) form stretches:
intervals between accepted readings over which usage rose by at least `min_step` points. Requests between
a stretch's start and end give its API-equivalent cost and tokens. `QuotaCache` folds the audit and the
history once, oldest first, keeping only running totals, the open stretch and the finished stretches;
`extend` reads only what was written since, and `report` values the stretches of a window.
"""

import calendar
import copy
import errno
import gzip
import hashlib
import io
import json
import os
import re
import stat
import sys
import time
import zlib
from bisect import bisect_left
from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import datetime
from heapq import merge
from itertools import chain
from math import fsum, isfinite
from operator import itemgetter
from pathlib import Path
from statistics import median, quantiles

from pricing import api_cost, plan_at, price_for, price_pattern, token_count

DAY = 86400
HOUR = 3600
MONTH_MINUTES = 365.25 / 12 * 24 * 60
CLAUDE_WINDOW_MINUTES = {"5h": 300, "7d": 10080, "7d_oi": 10080}
AUDIT_TAIL_BYTES = 32 * 1024 * 1024  # the scan of `ratelimits`; quota-rate reads by time
AUDIT_TAIL_LINE_BYTES = 1024 * 1024
AUDIT_GZ_READ_MAX = 256 * 1024 * 1024  # a compressed audit file is read into memory up to this
TOKEN_FIELDS = ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
CLAUDE_PATHS = ("/v1/messages", "/v1/chat/completions")
OPENAI_ENDPOINTS = ("v1/responses", "v1/chat/completions")
RESET_TOLERANCE = 60
DROP_NOISE = 1
PROJECTION_STALE_S = 4 * 3600
MIN_FABLE_SHARE_SPREAD = .10
MAX_FIT_DOLLARS_PER_POINT = 1_000_000
# A reading or request is folded for good once it is this much older than the newest data read: a
# request is written when it completes, with the time its headers arrived, and a weekly sample can
# copy a reading up to 30 minutes old. Anything older when read is counted as late and left out.
MARGIN_S = 2 * 3600
FOLD_STEP_S = 600
PROVIDER_SETTLE_S = 600  # an OpenAI reading's 5-minute bucket can still change until then
HORIZON_DAYS = 366  # the cache keeps stretches this far back; the CLI asks for at most 365 days
CACHE_NAME = "quota_rate_cache.json.gz"
CACHE_VERSION = 1  # the cache file's layout
# Bump PARSER_VERSION with any change that alters what a cache holds for the same audit and history:
# which lines count and how (request_usage, the reading filter, intervals, sample matching, lateness),
# the facts kept per stretch, or pricing's cost rules (api_cost, price_for). Caches made with another
# number are rebuilt. Price table edits need no bump: the effective table is in the fingerprint.
PARSER_VERSION = 1
CACHE_MAX_BYTES = 256 * 1024 * 1024  # uncompressed
FAMILY = 8  # per model family: requests, without tokens, without cost, cost, four token sums


@dataclass(frozen=True, slots=True)
class Reading:
    at: float
    percent: float
    reset: float | None
    sampled: bool = False
    completion_time: bool = False


@dataclass(frozen=True, slots=True)
class RequestUsage:
    at: float
    tokens: tuple | None
    cost: float | None
    fable: bool


class ScanStopped(Exception):
    pass


class CacheStale(Exception):
    """The audit files no longer continue what the cache read; it must be rebuilt."""


def check_stop(stop):
    if stop is not None and stop.is_set():
        raise ScanStopped


def mapping(value):
    return value if isinstance(value, dict) else {}


def number(value):
    return value if type(value) in (int, float) and 0 <= value < 1e15 else None


def reset_time(value):
    try:
        return number(float(value)) or None
    except (TypeError, ValueError, OverflowError):
        return None


def audit_time(value):
    if not isinstance(value, str):
        return None
    try:
        stamp = datetime.fromisoformat(value)
        return stamp.timestamp() if stamp.tzinfo is not None else None
    except (ValueError, OSError, OverflowError):
        return None


def request_usage(record, at, prices, provider=None):
    model = record.get("model")
    fable = isinstance(model, str) and "fable" in model.lower()
    usage = mapping(record.get("usage"))
    tokens = None
    cost = None
    if any(type(usage.get(k)) is int and number(usage[k]) is not None for k in TOKEN_FIELDS):
        tokens = tuple(token_count(usage.get(k)) for k in TOKEN_FIELDS)
        if not provider or price_for(model, prices, None) is not None:
            priced = usage | dict(zip(TOKEN_FIELDS, tokens))
            cost = api_cost(model, priced, provider, prices=prices)
    return RequestUsage(at, tokens, cost, fable)


def openai_model_request(record):
    path = record.get("path")
    return ("api_key_set" not in record and record.get("method", "POST") == "POST" and isinstance(path, str)
            and path.removeprefix("/").partition("/")[2] in OPENAI_ENDPOINTS)


def changed_reset(estimate, *known):
    return estimate is not None and any(
        reset is not None and abs(estimate - reset) > RESET_TOLERANCE for reset in known)


def recent_quota_pace(accepted, now):
    """Points per day over time observed inside segments."""
    first = last = None
    rise = elapsed = 0
    for point, restart in chain(accepted, ((None, True),)):
        if restart:
            if first is not None and last.at - first.at >= 60:
                rise += last.percent - first.percent
                elapsed += last.at - first.at
            first = last = None
        if point is None:
            break
        if point.at < now - DAY or (point.reset is not None and point.reset <= point.at):
            continue
        first = first or point
        last = point
    return rise * DAY / elapsed if elapsed else None


def fit_fable(rows):
    """Least squares through the origin with one coefficient per dollar stream."""
    ff = fsum(f * f for f, _, _ in rows)
    oo = fsum(o * o for _, o, _ in rows)
    fo = fsum(f * o for f, o, _ in rows)
    determinant = ff * oo - fo * fo
    report = {"n": len(rows), "a": None, "b": None, "fable_usd_per_percent": None, "other_usd_per_percent": None}
    if len(rows) > 1 and determinant > 1e-12 * ff * oo:
        fy = fsum(f * y for f, _, y in rows)
        oy = fsum(o * y for _, o, y in rows)
        a, b = (fy * oo - oy * fo) / determinant, (oy * ff - fy * fo) / determinant
        report.update(a=a, b=b)
        shares = [f / (f + o) for f, o, _ in rows if f + o > 0]
        minimum = max(1e-6 * max(a, b), 1 / MAX_FIT_DOLLARS_PER_POINT)
        if min(a, b) >= minimum and max(shares) - min(shares) + 1e-12 >= MIN_FABLE_SHARE_SPREAD:
            report.update(fable_usd_per_percent=1 / a, other_usd_per_percent=1 / b)
    return report


# ---------------------------------------------------------------- request totals

def exact_add(partials, x):
    """Add x to a list of non-overlapping partial sums (Shewchuk); fsum(partials) is then the correctly
    rounded total, the same as fsum of every value added."""
    i = 0
    for y in partials:
        if abs(x) < abs(y):
            x, y = y, x
        high = x + y
        low = y - (high - x)
        if low:
            partials[i] = low
            i += 1
        x = high
    partials[i:] = [x]


def new_totals():
    """Running totals of one account's or provider's requests, for other models and for Fable: requests,
    without token counts, without a cost, the four token sums, and the cost's partial sums."""
    return [[0, 0, 0, 0, 0, 0, 0, []], [0, 0, 0, 0, 0, 0, 0, []]]


def add_request(totals, request):
    family = totals[request.fable]
    family[0] += 1
    if request.tokens is None:
        family[1] += 1
    else:
        for i, count in enumerate(request.tokens, 3):
            family[i] += count
    if request.cost is None:
        family[2] += 1
    else:
        exact_add(family[7], request.cost)


def freeze(totals):
    return None if totals is None else tuple((*family[:7], tuple(family[7])) for family in totals)


def difference(totals, then):
    """Facts of the requests since `then`, FAMILY values for other models then for Fable: requests,
    without tokens, without a cost, the cost (as fsum of their costs) and the four token sums."""
    if totals is None or then is None:
        return None
    facts = []
    for now_, before in zip(totals, then):
        facts += [now_[0] - before[0], now_[1] - before[1], now_[2] - before[2],
                  fsum(list(now_[7]) + [-x for x in before[7]]), *(now_[i] - before[i] for i in range(3, 7))]
    return facts


def request_counts(totals):
    return None if totals is None else (totals[0][0], totals[1][0])


# ---------------------------------------------------------------- the cache

class Series:
    """One limit's readings folded so far: the reading filter's state (latest accepted reading, the
    current window's deadline and first deadline, a small drop held until the next reading decides
    it), the open stretch's anchors with the request totals then, and what is finished."""

    __slots__ = ("key", "stream", "latest", "deadline", "cycle", "held", "anchor", "sampled_anchor",
                 "stretches", "sampled", "recent", "last_at", "reporters", "completion_hours", "gap")
    STATE = ("latest", "deadline", "cycle", "held", "anchor", "sampled_anchor", "last_at", "gap")

    def __init__(self, key, stream):
        self.key, self.stream = key, stream
        self.latest = self.deadline = self.cycle = self.held = self.anchor = self.sampled_anchor = None
        self.stretches = []  # (start, end, rise, facts or None), in start order
        self.sampled = []  # (start, end, (requests of other models, of Fable) or None)
        self.recent = []  # (at, percent, 1 restart | 2 expired) of accepted readings, for the pace
        self.last_at = None
        self.reporters = [None, None]  # latest reading of this claim from a non-Fable / Fable request
        self.completion_hours = defaultdict(int)  # readings timed by completion, per hour
        self.gap = False  # inside an audit file that could not be read: no stretch starts or ends

    def branch(self):
        """A copy whose finished lists start empty, to fold the open part for a report."""
        other = Series(self.key, self.stream)
        for name in self.STATE:
            setattr(other, name, getattr(self, name))
        return other


MISSING = object()
ORDER = itemgetter(0, 1, 2)


def stream_of(key):
    kind, name, limit, _ = key
    return ("claude", name) if kind == "claude" else ("openai", name) if limit == "codex" else None


def hour_counts_from(hours, start):
    first = int(start // HOUR)
    return sum(count for hour, count in hours.items() if hour >= first)


class QuotaCache:
    """Stretches folded from the audit and history, plus what was read last (`audit_hw`, `weekly_hw`,
    `provider_hw`) so the next `extend` reads only newer lines and samples.

    Items wait in `buffer` until they are MARGIN_S older than the newest data, then fold in time order
    (requests before readings at the same time, readings in the order they were written). Requests only
    add to running totals; a stretch's facts are the totals at its end minus those at its start."""

    def __init__(self, accounts, providers, prices, min_step, fingerprint, horizon):
        self.accounts, self.providers = frozenset(accounts), frozenset(providers)
        self.prices, self.min_step, self.fingerprint, self.horizon = prices, min_step, fingerprint, horizon
        self.price_tables = {}
        self.frontier = float("-inf")
        self.seq = 0
        self.now = None
        self.earliest = None
        self.buffer = []  # [at, rank, seq, kind, key, payload]
        self.unsettled = []  # OpenAI readings too recent to fold, for reports only
        self.streams = {}
        self.series = {}
        self.legacy_hours = defaultdict(lambda: defaultdict(int))  # account -> hour -> weekly samples
        self.sample_keys = {}  # weekly sample -> its time, to drop copies of one reading
        self.skipped_lines = 0
        self.late = 0
        self.audit_hw = None
        self.weekly_hw = None
        self.provider_hw = {}
        self.errors = {}
        self.skipped_files = {}  # rotated audit file skipped -> warning, kept until it is pruned
        self.from_start = False  # built from every rotated file there was, none left out for its age
        self.incomplete = False  # a build that could not read the audit: report it, do not keep it
        self.updated_at = None
        self.built_at = None

    # -------------------------------------------------- input

    def model_prices(self, model):
        """The one price entry `model` gets, as a table: pricing then matches one pattern, not all."""
        if not isinstance(model, str):
            return self.prices
        table = self.price_tables.get(model)
        if table is None:
            pattern = price_pattern(model, self.prices)
            table = {pattern: self.prices[pattern]} if pattern else {}
            if len(self.price_tables) < 4096:
                self.price_tables[model] = table
        return table

    def push(self, at, rank, kind, key, payload):
        self.seq += 1
        self.buffer.append([at, rank, self.seq, kind, key, payload])

    def series_for(self, key):
        series = self.series.get(key)
        if series is None:
            series = self.series[key] = Series(key, stream_of(key))
            if series.stream:
                self.streams.setdefault(series.stream, new_totals())
        return series

    def error(self, source, message):
        self.errors.setdefault(source, []).append(message)

    def ingest_audit(self, record):
        """Add an audit line's request and readings. False when its time is missing or after `now`, so
        the line moves nothing on. A line is late, and left out, when its headers arrived over MARGIN_S
        before it was written (its own `ts`), or before what was already folded."""
        at = audit_time(record.get("ts"))
        if at is None or at > self.now:
            return False
        if "admin" in record:  # an administrative action, not a request
            return True
        self.earliest = at if self.earliest is None else min(at, self.earliest)
        if record.get("method", "POST") != "POST":
            return True
        cutoff = max(self.frontier, at - MARGIN_S)
        provider = record.get("provider")
        account = record.get("account")
        if isinstance(provider, str) and provider in self.providers:
            # The audit provider identifies the account even after a URL prefix rename.
            if openai_model_request(record):
                if at < cutoff:
                    self.late += 1
                    return True
                stream = ("openai", provider)
                self.streams.setdefault(stream, new_totals())
                prices = self.model_prices(record.get("model"))
                self.push(at, 0, "r", stream, request_usage(record, at, prices, provider))
        elif not provider and isinstance(account, str) and account in self.accounts:
            if record.get("path") not in CLAUDE_PATHS:
                return True
            seen = number(record.get("util_at"))
            # Completion timestamps have whole-second resolution.
            legacy = seen is None or seen > self.now or seen >= at + 1
            observed = at if legacy else seen
            if observed < cutoff:
                self.late += 1
                return True
            request = request_usage(record, observed, self.model_prices(record.get("model")))
            stream = ("claude", account)
            self.streams.setdefault(stream, new_totals())
            self.push(observed, 0, "r", stream, request)
            resets = mapping(record.get("ratelimit"))
            for claim, value in mapping(record.get("util")).items():
                used = number(value)
                if used is None or (claim == "7d_oi" and not request.fable):
                    continue
                key = ("claude", account, claim, None)
                series = self.series_for(key)
                series.reporters[request.fable] = max(series.reporters[request.fable] or observed, observed)
                if legacy:
                    series.completion_hours[int(observed // HOUR)] += 1
                series.last_at = max(series.last_at or observed, observed)
                reset = reset_time(resets.get(f"unified-{claim}-reset"))
                self.push(observed, 1, "h", key, Reading(observed, round(100 * used, 10), reset, completion_time=legacy))
        return True

    def ingest_weekly(self, sample):
        sample = mapping(sample)
        at = number(sample.get("ts"))
        if at is None or at > self.now:
            return False
        cutoff = max(self.frontier, at - MARGIN_S)
        late = False
        legacy = "seen_at" not in sample
        seen_at = mapping(sample.get("seen_at"))
        for name, point in mapping(sample.get("accounts")).items():
            if name not in self.accounts or not isinstance(point, list) or len(point) != 2:
                continue
            used, reset = number(point[0]), reset_time(point[1])
            if used is None or (reset is not None and reset <= at):
                continue
            observed = at if legacy else number(seen_at.get(name))
            if observed is None or observed > min(self.now, at + .5):
                continue
            reading = Reading(observed, round(100 * used, 10), reset, sampled=True)
            if legacy:
                self.legacy_hours[name][int(observed // HOUR)] += 1
            else:
                key = (name, observed, reading.percent, reset)
                if key in self.sample_keys:
                    continue  # another copy of a reading already sampled
                self.sample_keys[key] = observed
            if observed < cutoff:
                late = True
                continue
            key = ("claude", name, "7d", None)
            series = self.series_for(key)
            series.last_at = max(series.last_at or observed, observed)
            self.push(observed, 2, "s", key, (reading, legacy))
        self.late += late
        return True

    def provider_item(self, name, limit, minutes, point):
        """An item for an OpenAI reading, or None when it is not one."""
        if (name not in self.providers or not isinstance(limit, str) or not limit or type(minutes) is not int
                or minutes <= 0 or not isinstance(point, list) or len(point) != 4):
            return None
        at, used = number(point[0]), number(point[1])
        if at is None or at > self.now or used is None or used > 100:
            return None
        self.seq += 1
        key = ("openai", name, limit, minutes)
        return [at, 2, self.seq, "p", key, Reading(at, used, reset_time(point[2]), sampled=point[3] == "usage")]

    def ingest_provider(self, item):
        if item[0] < self.frontier:
            self.late += 1
            return True
        series = self.series_for(item[4])
        series.last_at = max(series.last_at or item[0], item[0])
        self.buffer.append(item)
        return True

    # -------------------------------------------------- folding

    def advance(self, frontier):
        """Fold every item older than `frontier`; later items stay in the buffer."""
        if frontier <= self.frontier:
            return
        self.buffer.sort(key=ORDER)
        i = bisect_left(self.buffer, frontier, key=itemgetter(0))
        if i:
            batch = self.buffer[:i]
            del self.buffer[:i]
            self.fold(batch, self.buffer, self.series_for, self.streams)
        self.frontier = frontier
        keep = frontier + MARGIN_S - DAY  # a report's pace looks back a day from at least the newest data
        for series in self.series.values():
            if series.recent and series.recent[0][0] < keep:
                del series.recent[:bisect_left(series.recent, keep, key=itemgetter(0))]
        if len(self.sample_keys) > 1024:
            # Keep each account's newest sampled reading: an idle account's copies repeat it for days.
            newest = {}
            for key, at in self.sample_keys.items():
                if at >= newest.get(key[0], (None, float("-inf")))[1]:
                    newest[key[0]] = key, at
            kept = {key for key, _ in newest.values()}
            self.sample_keys = {k: at for k, at in self.sample_keys.items() if at >= frontier - DAY or k in kept}

    def fold(self, items, rest, series_for, streams):
        self.match(items, rest)
        for item in items:
            kind = item[3]
            if kind == "r":
                add_request(streams[item[4]], item[5])
            elif kind == "g":
                # An audit file that could not be read: its requests are missing, so no stretch may span it.
                for key in [key for key, series in self.series.items() if series.stream]:
                    series = series_for(key)
                    series.gap = item[5] == "start"
                    series.anchor = series.sampled_anchor = None
            elif kind != "x":
                series = series_for(item[4])
                point = item[5][0] if kind == "s" else item[5]
                self.feed(series, point, streams.get(series.stream))

    @staticmethod
    def match(items, rest):
        """A weekly sample that copied a header reading marks that reading sampled instead of adding one.
        Rounding can move a sample ahead of the header it copied."""
        samples = [item for item in items if item[3] == "s"]
        if not samples:
            return
        keys = {item[4] for item in samples}
        exact, rounded = defaultdict(list), defaultdict(list)
        for item in chain(items, rest):
            if item[3] == "h" and item[4] in keys:
                point = item[5]
                exact[item[4], point.at, point.percent].append(item)
                whole = round(point.at)
                if not point.completion_time and whole < point.at:
                    rounded[item[4], whole, point.percent].append(item)
        for item in sorted(samples, key=itemgetter(2)):
            sample, legacy = item[5]
            candidates = (rounded if legacy else exact).get((item[4], sample.at, sample.percent), ())
            found = max((c for c in candidates if not changed_reset(c[5].reset, sample.reset)),
                        key=lambda c: c[5].at, default=None)
            if found is not None:
                point = found[5]
                found[5] = replace(point, reset=point.reset or sample.reset, sampled=True)
                item[3] = "x"

    def feed(self, series, point, totals):
        if series.held is not None:
            held, then = series.held
            series.held = None
            self.accept(series, held, then, point)
        self.accept(series, point, totals, MISSING)

    def accept(self, s, point, totals, following):
        """The reading filter: skip stale samples and isolated small drops; a reset, a changed deadline
        or a confirmed drop restarts the segment. `following` is the next reading, MISSING until known."""
        if point.reset is not None and point.reset <= point.at < (s.deadline or 0):
            return  # a stale sample from an expired window
        restart = ((s.deadline is not None and s.deadline <= point.at)
                   or changed_reset(point.reset, s.cycle, s.deadline))
        if restart:
            s.deadline = s.cycle = None
        elif s.latest is not None and point.percent < s.latest.percent:
            if round(s.latest.percent - point.percent, 10) <= DROP_NOISE:
                if following is MISSING:
                    s.held = (point, freeze(totals))
                    return
                reset = point.reset or s.deadline
                confirmed = (following is not None and following.at > point.at
                             and following.percent <= point.percent
                             and (reset is None or following.at < reset)
                             and not changed_reset(following.reset, s.cycle, reset))
                if not confirmed:
                    return
            restart = True
        s.deadline = point.reset or s.deadline
        s.cycle = s.cycle or s.deadline
        s.latest = latest = point if point.reset == s.deadline else replace(point, reset=s.deadline)
        expired = latest.reset is not None and latest.reset <= latest.at
        s.recent.append((latest.at, latest.percent, restart | expired << 1))
        if restart:
            s.anchor = s.sampled_anchor = None
        if s.gap or self.earliest is None or latest.at < self.earliest or expired:
            return
        if s.anchor is None:
            s.anchor = (latest.at, latest.percent, freeze(totals))
        rise = round(latest.percent - s.anchor[1], 10)
        if rise >= self.min_step and latest.at > s.anchor[0]:
            s.stretches.append((s.anchor[0], latest.at, rise, difference(totals, s.anchor[2])))
            s.anchor = (latest.at, latest.percent, freeze(totals))
        if latest.sampled:
            if s.sampled_anchor is None:
                s.sampled_anchor = (latest.at, latest.percent, request_counts(totals))
            start, percent, then = s.sampled_anchor
            if round(latest.percent - percent, 10) >= self.min_step and latest.at > start:
                counts = request_counts(totals)
                s.sampled.append((start, latest.at, None if then is None else (counts[0] - then[0], counts[1] - then[1])))
                s.sampled_anchor = (latest.at, latest.percent, counts)

    def open_part(self):
        """The buffered and unsettled items folded into copies: series key -> branch."""
        items = sorted((list(item) for item in chain(self.buffer, self.unsettled)), key=ORDER)
        streams = copy.deepcopy(self.streams)
        branches = {}

        def branch(key):
            series = branches.get(key)
            if series is None:
                series = branches[key] = self.series_for(key).branch()
            return series

        self.fold(items, [], branch, streams)
        for key, series in self.series.items():
            if series.held is not None:
                branch(key)
        for series in branches.values():
            if series.held is not None:
                held, then = series.held
                series.held = None
                self.accept(series, held, then, None)
        return branches

    def prune(self, now):
        """Forget stretches that started before the horizon."""
        horizon = now - HORIZON_DAYS * DAY
        if horizon <= self.horizon:
            return
        self.horizon = horizon
        first_hour = int(horizon // HOUR)
        for series in self.series.values():
            del series.stretches[:bisect_left(series.stretches, horizon, key=itemgetter(0))]
            del series.sampled[:bisect_left(series.sampled, horizon, key=itemgetter(0))]
            for hour in [h for h in series.completion_hours if h < first_hour]:
                del series.completion_hours[hour]
        for hours in self.legacy_hours.values():
            for hour in [h for h in hours if h < first_hour]:
                del hours[hour]

    def covers(self, now, days):
        """Whether the cache holds what a scan of the last `days` days would read: it reaches back that
        far, or it was built from every audit file there was."""
        return self.horizon <= now - days * DAY or self.from_start

    # -------------------------------------------------- reading the sources

    def parse(self, line):
        try:
            record = json.loads(line)
        except (ValueError, RecursionError):
            self.skipped_lines += 1
            return None
        return record if isinstance(record, dict) else None

    def audit_lines(self, stream, offset, stop, *, live=False):
        """(arrival time, "a", record) for the lines of an open audit file from `offset`; returns the
        offset after the last line read. A line's arrival is its `ts`, or the previous line's when it
        has none or one after `now`. In the live file, reading stops before a line stamped after `now`
        (written after the update began), so the next update reads it; a line stamped over a day ahead
        (a clock set wrong) is skipped instead."""
        arrival = 0.0
        for line, start, end in complete_lines(stream, offset, self, keep_partial=live):
            check_stop(stop)
            record = self.parse(line)
            if record is not None:
                at = audit_time(record.get("ts"))
                if at is not None and at > self.now:
                    if at > self.now + DAY:
                        self.skipped_lines += 1
                        offset = end
                        continue
                    if live:
                        return start
                elif at is not None:
                    arrival = max(arrival, at)
                yield arrival, "a", record
            offset = end
        return offset

    def new_audit(self, path, stop, since=None):
        """(arrival time, "a", record) for audit lines past the high-water mark, oldest first. A build
        (no mark yet) reads every rotated file that ends after `since`, then the live file. An update
        raises CacheStale, before yielding anything, when the files do not continue what was read or
        cannot be read; a build that cannot read the audit records the error, reads the history
        alone and is marked `incomplete`."""
        building = self.audit_hw is None
        try:
            directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except FileNotFoundError:
            if not building and (self.audit_hw["files"] or self.audit_hw["live"]["offset"]):
                raise CacheStale("the audit directory is gone") from None
            self.audit_hw = {"files": [], "live": live_mark(None, 0, b"")}
            return
        except OSError:
            self.error("audit", f"{path.parent.name} directory could not be read")
            if building:
                self.incomplete = True
                return
            raise CacheStale("the audit directory could not be read") from None
        live = None
        try:
            _, _, pattern = audit_name(path.name)
            try:
                live, names = self.list_audit(directory, path.name)
                if live is not None and not stat.S_ISREG(os.fstat(live).st_mode):
                    raise CacheStale("the live audit file is not a regular file")
            except (CacheStale, OSError) as exc:
                if not building:
                    raise CacheStale(str(exc)) from None
                self.error("audit", f"{path.name} could not be read ({exc})")
                self.incomplete = True
                return
            files = []
            for name, ended in reversed(rotated_audit_files(path.name, names)):
                m = pattern.fullmatch(name)
                files.append((m[1] if m else name, name, ended))
            if building:
                plan = [(name, 0, ended is None) for _, name, ended in files
                        if not (since is not None and ended is not None and ended < since)]
                self.from_start = len(plan) == len(files)
                ingested = [ident for ident, _, _ in files]
                live_offset = 0
            else:
                plan, ingested, live_offset = self.continuation(directory, files, live, self.audit_hw)
            previous = {}
            for (_, _, before), (_, name, _) in zip(files, files[1:]):
                previous[name] = before
            ended = {name: when for _, name, when in files}
            for name, offset, numbered in plan:
                check_stop(stop)
                yield from self.rotated_lines(directory, name, offset, stop, since if numbered else None,
                                              (previous.get(name), ended.get(name)))
            head = b""
            info = None
            if live is not None:
                info = os.fstat(live)
                with os.fdopen(os.dup(live), "rb") as stream:
                    stream.seek(live_offset)
                    try:
                        live_offset = yield from self.audit_lines(stream, live_offset, stop, live=True)
                        stream.seek(0)
                        head = stream.read(min(live_offset, HEAD_BYTES))
                    except OSError as exc:
                        # Lines folded so far stay; the cache is not kept, so the next run starts over.
                        self.error("audit", f"{path.name} could not be read ({type(exc).__name__})")
                        self.incomplete = True
                        return
            self.audit_hw = {"files": ingested, "live": live_mark(info, live_offset, head)}
        finally:
            if live is not None:
                os.close(live)
            os.close(directory)

    @staticmethod
    def list_audit(directory, live_name, attempts=5):
        """(fd of the live file or None, directory listing) that agree: the live file is opened first,
        then the directory listed, then the name checked to still be that file. A rotation in between
        would otherwise leave the file it renamed in neither. A rotation after the check is harmless:
        the open file stays readable, and the next update finds it among the rotated ones."""
        for _ in range(attempts):
            try:
                live = os.open(live_name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            except FileNotFoundError:
                live = None
            try:
                names = os.listdir(directory)
                try:
                    now = os.stat(live_name, dir_fd=directory, follow_symlinks=False)
                    current = now.st_dev, now.st_ino
                except FileNotFoundError:
                    current = None
                opened = None if live is None else (os.fstat(live).st_dev, os.fstat(live).st_ino)
            except BaseException:
                if live is not None:
                    os.close(live)
                raise
            if opened == current:
                return live, names
            if live is not None:
                os.close(live)
        raise CacheStale("the audit file kept rotating while it was listed")

    def rotated_lines(self, directory, name, offset, stop, since=None, bounds=(None, None)):
        """The lines of a rotated audit file. One that cannot be read, or is damaged part way, is
        skipped with a warning kept in `skipped_files`, and a gap from the last line read (or the
        previous file's rotation) to its own rotation drops the open stretches of every account and
        provider, so none spans the requests it held."""
        start, end = bounds
        info = None
        try:
            opened = open_audit_file(directory, name)
            if opened is None:
                return  # deleted since the listing
            handle, info = opened
            with handle as stream:
                if since is not None and info.st_mtime < since:
                    return  # a numbered copy last written before `since`
                if offset:
                    stream.seek(offset)
                for item in self.audit_lines(stream, offset, stop):
                    start = item[0] or start
                    yield item
            return
        except (OSError, EOFError, zlib.error) as exc:
            warning = (f"{name} could not be read" if info is None
                       else f"{name} is damaged and was skipped ({type(exc).__name__})")
        self.error("audit", warning)
        self.skipped_files[name] = warning
        if end is None:
            end = info.st_mtime if info is not None else self.now
        start = end if start is None else start
        yield start, "g", (start, end)

    def continuation(self, directory, files, live, mark):
        """What to read after `mark`: (name, offset) per rotated file, the files read then, and the live
        file's offset. Raises CacheStale when the files do not continue what was read."""
        present = {ident for ident, _, _ in files}
        ingested = mark["files"]
        missing = [ident for ident in ingested if ident not in present]
        kept = [ident for ident in ingested if ident in present]
        # Files pruned from the old end (audit_keep_days) keep the stretches read from them.
        if missing and (not all(DATED.fullmatch(ident) for ident in missing)
                        or (kept and max(missing) > min(kept))):
            raise CacheStale("a rotated audit file is gone")
        for name in [name for name in self.skipped_files if any(ident in name for ident in missing)]:
            del self.skipped_files[name]
        known = set(ingested)
        new = [(ident, name) for ident, name, _ in files if ident not in known]
        if new and (not all(DATED.fullmatch(ident) for ident, _ in new)
                    or (kept and min(ident for ident, _ in new) < max(kept))):
            raise CacheStale("a rotated audit file appeared before the last one read")
        last = mark["live"]
        if new:
            # The oldest new rotation is the live file read last time: continue where that read ended.
            name = new[0][1]
            try:
                opened = open_audit_file(directory, name)
            except OSError:
                opened = None
            if opened is None:
                raise CacheStale("the rotated live audit file could not be read")
            with opened[0] as stream:
                if not head_matches(stream, last):
                    raise CacheStale("the newest rotated audit file is not the live file read last")
            if not plain_readable(directory, name, last["offset"]):
                raise CacheStale("the rotated live audit file is damaged before the point read last")
            plan = [(name, last["offset"], False)] + [(name, 0, False) for _, name in new[1:]]
            return plan, kept + [ident for ident, _ in new], 0
        if last["offset"]:
            info = os.fstat(live) if live is not None else None
            if info is None or [info.st_dev, info.st_ino] != last["inode"] or info.st_size < last["offset"]:
                raise CacheStale("the live audit file was replaced")
            with os.fdopen(os.dup(live), "rb") as stream:
                if not head_matches(stream, last):
                    raise CacheStale("the live audit file was replaced")
        return [], kept, last["offset"]

    def new_weekly(self, sources, since=None):
        """(time, "w", sample) for weekly samples newer than the last one read: archived days first when
        the live file no longer reaches back to it."""
        latest = self.weekly_hw
        warnings = []
        live = quota_history_file(sources.weekly, [], warnings)
        for warning in warnings:
            self.error("claude", warning)
        times = [number(mapping(sample).get("ts")) for sample in live]
        oldest = min((t for t in times if t is not None), default=None)
        # A build reads the archive from `since`; an update only when the live file no longer reaches
        # back to the last sample read (the gateway was stopped or this cache not updated for a month).
        if sources.archive is not None and (since is not None or (
                latest is not None and (oldest is None or oldest > latest))):
            first = since if since is not None else latest
            for sample in self.archived(sources.archive, "weekly", first,
                                        lambda r: isinstance(r, dict) and number(r.get("ts")) is not None):
                at = sample["ts"]
                if at > self.now:
                    break
                if latest is None or at > latest:
                    latest = self.weekly_hw = at
                    yield at, "w", sample
        for sample, at in zip(live, times):
            if at is None or (latest is not None and at <= latest):
                continue
            if at > self.now:
                break
            latest = self.weekly_hw = at
            yield at, "w", sample

    def new_provider(self, sources, since=None):
        """("p", item) for settled OpenAI readings newer than the last one read per series, in time
        order; readings of the last PROVIDER_SETTLE_S go to `unsettled`."""
        warnings = []
        live = quota_history_file(sources.provider, {}, warnings)
        if live and live.get("version") != 1:
            warnings.append(f"{sources.provider.name} has an unsupported version")
            live = {}
        for warning in warnings:
            self.error("openai", warning)
        points, oldest = [], {}
        marks = self.provider_hw
        for name, entries in mapping(live.get("providers")).items():
            for spec in entries if isinstance(entries, list) else ():
                spec = mapping(spec)
                limit, minutes, readings = spec.get("limit"), spec.get("minutes"), spec.get("points")
                series = f"{name}/{limit}/{minutes}"
                mark = marks.get(series, float("-inf"))
                for point in readings if isinstance(readings, list) else ():
                    at = number(point[0]) if isinstance(point, list) and point else None
                    if at is None:
                        continue
                    oldest[series] = min(oldest.get(series, at), at)
                    if at > mark and (item := self.provider_item(name, limit, minutes, point)) is not None:
                        points.append(item)
        gaps = [at for series, at in marks.items() if oldest.get(series, at) > at]
        if sources.archive is not None and (since is not None or gaps):
            first = since if since is not None else min(gaps)
            for record in self.archived(sources.archive, "quota", first, quota_record):
                if (item := self.provider_item(*record)) is not None:
                    points.append(item)
        points.sort(key=itemgetter(0, 2))
        self.unsettled = []
        settled = self.now - PROVIDER_SETTLE_S
        for item in points:
            series = series_name(item[4])
            if item[0] <= marks.get(series, float("-inf")):
                continue
            if item[0] > settled:
                self.unsettled.append(item)
                continue
            marks[series] = item[0]
            yield item[0], "p", item

    def archived(self, directory, kind, since, valid):
        """Records of the history archive's day files from the day of `since` on, in time order."""
        pattern = re.compile(re.escape(kind) + r"-(\d{4}-\d\d-\d\d)\.jsonl\.gz")
        try:
            names = os.listdir(directory)
        except FileNotFoundError:
            return
        except OSError:
            self.error("claude" if kind == "weekly" else "openai", f"{directory.name}/ could not be read")
            return
        first = "" if since is None else time.strftime("%Y-%m-%d", time.gmtime(max(since, 0)))
        for day in sorted(m[1] for n in names if (m := pattern.fullmatch(n)) and m[1] >= first):
            name = f"{kind}-{day}.jsonl.gz"
            try:
                fd = os.open(directory / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                with os.fdopen(fd, "rb") as stream:
                    if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                        raise ValueError("not a regular file")
                    lines = gzip.GzipFile(fileobj=stream).read().splitlines()
                records = [json.loads(line) for line in lines if line.strip()]
            except FileNotFoundError:
                continue
            except (OSError, EOFError, ValueError, zlib.error, RecursionError):
                self.error("claude" if kind == "weekly" else "openai", f"{name} is damaged and was skipped")
                continue
            records = [r for r in records if valid(r)]
            records.sort(key=(lambda r: r["ts"]) if kind == "weekly" else (lambda r: r[3][0]))
            yield from records

    def ingest(self, kind, payload):
        if kind == "a":
            return self.ingest_audit(payload)
        if kind == "g":
            start, end = payload
            for at, edge in ((start, "start"), (end, "end")):
                self.seq += 1
                self.buffer.append([max(at, self.frontier), -1, self.seq, "g", None, edge])
            return True
        if kind == "w":
            return self.ingest_weekly(payload)
        return self.ingest_provider(payload)

    def update(self, sources, now, stop=None, *, since=None, pace=None):
        """Read what was written since the last update (for a new cache, every file and sample since
        `since`), the sources merged by the time each line was written, folding every FOLD_STEP_S of
        it as it goes: an update is the build of an empty cache continued, so both agree, and a cache
        far behind holds at most MARGIN_S + FOLD_STEP_S of lines. `pace`, if given, is called after
        each line."""
        check_stop(stop)
        self.now, self.errors = now, {}
        for arrival, kind, payload in merge(self.new_audit(sources.audit, stop, since),
                                            self.new_weekly(sources, since), self.new_provider(sources, since),
                                            key=itemgetter(0)):
            arrival = min(arrival, now)
            if self.ingest(kind, payload) and arrival - MARGIN_S >= self.frontier + FOLD_STEP_S:
                check_stop(stop)
                self.advance(arrival - MARGIN_S)
            if pace is not None:
                pace()
        self.prune(now)
        self.updated_at = now

    def extend(self, sources, now, stop=None, *, pace=None):
        """Read what was written since the last update and fold what is old enough."""
        self.update(sources, now, stop, pace=pace)

    # -------------------------------------------------- reporting

    def report(self, now, *, days=14, billing=None, stop=None):
        """The quota-rate report over the last `days` days: stretches that start in it, the latest
        reading and the last day's pace. Plans come from `billing`, (plans, timelines) as returned by
        pricing.load_billing."""
        start = now - days * DAY
        branches = self.open_part()
        keys = {key for key, series in chain(self.series.items(), branches.items())
                if series.last_at is not None and series.last_at >= start}
        keys |= {("claude", name, "7d", None) for name in self.accounts}
        for name in self.providers:
            if not any(kind == "openai" and owner == name for kind, owner, _, _ in keys):
                keys.add(("openai", name, "codex", None))
        rows = []
        for key in sorted(keys):
            check_stop(stop)
            kind, name, limit, minutes = key
            committed, open_ = self.series.get(key), branches.get(key)
            note = None
            if kind == "claude":
                reporters = committed.reporters if committed else [None, None]
                families = ((0, 1) if limit in ("5h", "7d") else (1,) if limit == "7d_oi"
                            else tuple(f for f in (0, 1) if (reporters[f] or -1) >= start))
            elif limit == "codex":
                families = (0, 1)
                note = "Attributing Sign in with ChatGPT inference to the Codex limit is unconfirmed"
            else:
                families = None
                if limit == "imagegen_premium":
                    note = "Image cost and tokens are unavailable because the audit records bytes only"
            stretches, sampled, recent = [], [], []
            for series in (committed, open_):
                if series is not None:
                    stretches += series.stretches[bisect_left(series.stretches, start, key=itemgetter(0)):]
                    sampled += series.sampled[bisect_left(series.sampled, start, key=itemgetter(0)):]
                    recent += series.recent[bisect_left(series.recent, now - DAY, key=itemgetter(0)):]
            latest = (open_ or committed).latest if (open_ or committed) else None
            general_week = kind == "claude" and limit == "7d"
            row = series_figures(stretches, sampled, recent, latest, families, now, general_week,
                                 plan_lookup(billing, kind, name), minutes or CLAUDE_WINDOW_MINUTES.get(limit),
                                 weekly=limit in ("7d", "7d_oi") if kind == "claude" else minutes == 10080)
            row["completion_time_readings"] = hour_counts_from(committed.completion_hours, start) if committed else 0
            row["legacy_history_samples"] = (hour_counts_from(self.legacy_hours.get(name, {}), start)
                                             if general_week else 0)
            rows.append({"kind": kind, "name": name, "limit": limit, "minutes": minutes, "traffic_note": note, **row})
        errors = {source: list(errors) for source, errors in self.errors.items()}
        audit = errors.setdefault("audit", [])
        audit += [warning for warning in self.skipped_files.values() if warning not in audit]
        source_errors = {source: errors for source, errors in errors.items() if errors}
        warnings = [w for source in ("claude", "openai", "audit") for w in source_errors.get(source, ())]
        return {"days": days, "min_step": self.min_step,
                "audit": {"from": None if self.earliest is None else max(self.earliest, start),
                          "limited": False, "skipped_lines": self.skipped_lines, "late": self.late},
                "warnings": warnings, "source_errors": source_errors,
                "summary": quota_rate_summary(rows), "series": rows}

    # -------------------------------------------------- persistence

    def dumps(self):
        """The cache as gzip-compressed JSON."""
        def reading(p):
            return None if p is None else [p.at, p.percent, p.reset, int(p.sampled), int(p.completion_time)]

        def item(entry):
            at, rank, seq, kind, key, payload = entry
            if kind == "r":
                payload = [payload.at, payload.tokens, payload.cost, int(payload.fable)]
            elif kind == "s":
                payload = [reading(payload[0]), payload[1]]
            elif kind != "g":
                payload = reading(payload)
            return [at, rank, seq, kind, None if key is None else list(key), payload]

        def anchor(value):
            return None if value is None else list(value)

        series = [{
            "key": list(s.key), "latest": reading(s.latest), "deadline": s.deadline, "cycle": s.cycle,
            "held": None if s.held is None else [reading(s.held[0]), s.held[1]],
            "anchor": anchor(s.anchor), "sampled_anchor": anchor(s.sampled_anchor),
            "stretches": s.stretches, "sampled": s.sampled, "recent": s.recent, "last_at": s.last_at,
            "reporters": s.reporters, "completion_hours": sorted(s.completion_hours.items()), "gap": s.gap,
        } for s in self.series.values()]
        document = {
            "version": CACHE_VERSION, "fingerprint": self.fingerprint, "min_step": self.min_step,
            "horizon": self.horizon, "frontier": None if self.frontier == float("-inf") else self.frontier,
            "seq": self.seq, "earliest": self.earliest, "skipped_lines": self.skipped_lines, "late": self.late,
            "built_at": self.built_at, "updated_at": self.updated_at,
            "audit_hw": self.audit_hw, "weekly_hw": self.weekly_hw, "provider_hw": self.provider_hw,
            "streams": [[list(key), totals] for key, totals in self.streams.items()],
            "series": series,
            "legacy_hours": {name: sorted(hours.items()) for name, hours in self.legacy_hours.items()},
            "sample_keys": [[*key, at] for key, at in self.sample_keys.items()],
            "skipped_files": self.skipped_files, "from_start": self.from_start,
            "buffer": [item(entry) for entry in self.buffer],
        }
        data = json.dumps(document, separators=(",", ":"), allow_nan=False).encode()
        return gzip.compress(data, compresslevel=1, mtime=0)

    @classmethod
    def loads(cls, data, accounts, providers, prices, min_step, fingerprint):
        """The cache from `dumps`, or None when it is damaged, from another version or computed with
        other prices, accounts, providers, step or code."""
        try:
            with gzip.GzipFile(fileobj=io.BytesIO(data)) as stream:
                raw = read_bounded(stream, CACHE_MAX_BYTES)
            if len(raw) > CACHE_MAX_BYTES:
                return None
            doc = json.loads(raw)
            if doc.get("version") != CACHE_VERSION or doc.get("fingerprint") != fingerprint \
                    or doc.get("min_step") != min_step:
                return None
            cache = cls(accounts, providers, prices, min_step, fingerprint, doc["horizon"])
            cache.frontier = float("-inf") if doc["frontier"] is None else float(doc["frontier"])
            cache.seq, cache.earliest = int(doc["seq"]), doc["earliest"]
            cache.skipped_lines, cache.late = int(doc["skipped_lines"]), int(doc["late"])
            cache.built_at, cache.updated_at = doc["built_at"], doc["updated_at"]
            cache.audit_hw, cache.weekly_hw = doc["audit_hw"], doc["weekly_hw"]
            cache.provider_hw = dict(doc["provider_hw"])

            def reading(p):
                return None if p is None else Reading(p[0], p[1], p[2], bool(p[3]), bool(p[4]))

            def frozen(totals):
                return None if totals is None else tuple((*f[:7], tuple(f[7])) for f in totals)

            for key, totals in doc["streams"]:
                cache.streams[tuple(key)] = totals
            for entry in doc["series"]:
                s = cache.series_for(tuple(entry["key"]))
                s.latest, s.deadline, s.cycle = reading(entry["latest"]), entry["deadline"], entry["cycle"]
                s.held = None if entry["held"] is None else (reading(entry["held"][0]), frozen(entry["held"][1]))
                if entry["anchor"] is not None:
                    a = entry["anchor"]
                    s.anchor = (a[0], a[1], frozen(a[2]))
                if entry["sampled_anchor"] is not None:
                    a = entry["sampled_anchor"]
                    s.sampled_anchor = (a[0], a[1], None if a[2] is None else tuple(a[2]))
                s.stretches = [tuple(x) for x in entry["stretches"]]
                s.sampled = [(a, b, None if c is None else tuple(c)) for a, b, c in entry["sampled"]]
                s.recent = [tuple(x) for x in entry["recent"]]
                s.last_at, s.reporters = entry["last_at"], list(entry["reporters"])
                s.completion_hours.update((int(h), int(n)) for h, n in entry["completion_hours"])
                s.gap = bool(entry["gap"])
            for name, hours in doc["legacy_hours"].items():
                cache.legacy_hours[name].update((int(h), int(n)) for h, n in hours)
            cache.sample_keys = {tuple(k[:4]): k[4] for k in doc["sample_keys"]}
            cache.skipped_files = {str(k): str(v) for k, v in doc["skipped_files"].items()}
            cache.from_start = bool(doc["from_start"])
            for at, rank, seq, kind, key, payload in doc["buffer"]:
                if kind == "r":
                    payload = RequestUsage(payload[0], None if payload[1] is None else tuple(payload[1]),
                                           payload[2], bool(payload[3]))
                elif kind == "s":
                    payload = (reading(payload[0]), payload[1])
                elif kind != "g":
                    payload = reading(payload)
                cache.buffer.append([at, rank, seq, kind, None if key is None else tuple(key), payload])
            return cache
        except (OSError, EOFError, zlib.error, ValueError, TypeError, KeyError, IndexError, AttributeError,
                RecursionError, OverflowError):
            return None


DATED = re.compile(r"\d{8}T\d{6}\.\d{6}")
HEAD_BYTES = 4096


def series_name(key):
    return f"{key[1]}/{key[2]}/{key[3]}"


def quota_record(record):
    return (isinstance(record, list) and len(record) == 4 and isinstance(record[0], str)
            and isinstance(record[1], str) and type(record[2]) is int and isinstance(record[3], list)
            and len(record[3]) == 4 and number(record[3][0]) is not None)


def live_mark(info, offset, head):
    """Where reading of the live audit file stopped, and a digest of its first bytes to recognise it
    after a rotation."""
    return {"inode": None if info is None else [info.st_dev, info.st_ino], "offset": offset,
            "head": hashlib.sha256(head).hexdigest(), "head_len": len(head)}


def head_matches(stream, mark):
    """Whether the stream starts with the bytes the mark recorded; False when it cannot be read."""
    try:
        stream.seek(0)
        head = stream.read(mark["head_len"])
    except (OSError, EOFError, zlib.error):
        return False
    return len(head) == mark["head_len"] and hashlib.sha256(head).hexdigest() == mark["head"]


def plain_readable(directory, name, offset):
    """Whether a rotated audit file can be read up to `offset` (a damaged .gz cannot seek there)."""
    try:
        opened = open_audit_file(directory, name)
        if opened is None:
            return False
        with opened[0] as stream:
            stream.seek(offset)
        return True
    except (OSError, EOFError, zlib.error):
        return False


class AuditFile:
    """A rotated audit file opened for reading, decompressed when it is a .gz."""

    def __init__(self, raw, compressed):
        self.raw = raw
        self.stream = gzip.GzipFile(fileobj=raw) if compressed else raw

    def __enter__(self):
        return self.stream

    def __exit__(self, *exc):
        try:
            if self.stream is not self.raw:
                self.stream.close()
        finally:
            self.raw.close()


def open_audit_file(directory, name):
    """(AuditFile, stat) for a rotated audit file, or None when it is gone. A plain file compressed
    since the listing is read from its .gz."""
    for candidate in (name,) if name.endswith(".gz") or not DATED.search(name) else (name, name + ".gz"):
        try:
            fd = os.open(candidate, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        except OSError as exc:
            if exc.errno in (errno.ENOENT, errno.ELOOP):
                continue
            raise
        raw = os.fdopen(fd, "rb")
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raw.close()
            return None
        return AuditFile(raw, candidate.endswith(".gz")), info
    return None


def complete_lines(stream, offset, counter, *, keep_partial=False):
    """(line, its offset, offset after it) for each non-empty line of a binary stream from `offset`. A line longer
    than AUDIT_TAIL_LINE_BYTES is skipped and counted in `counter.skipped_lines`; with keep_partial a
    last line without a newline is left for the next read."""
    while True:
        line = stream.readline(AUDIT_TAIL_LINE_BYTES + 1)
        if not line:
            return
        size = len(line)
        ended = line.endswith(b"\n")
        if size > AUDIT_TAIL_LINE_BYTES:
            while not ended:
                more = stream.readline(1 << 16)
                if not more:
                    break
                size += len(more)
                ended = more.endswith(b"\n")
            if not ended and keep_partial:
                return
            counter.skipped_lines += 1
            offset += size
            continue
        if not ended and keep_partial:
            return
        start, offset = offset, offset + size
        if line.strip():
            yield line, start, offset


@dataclass(frozen=True)
class Sources:
    """Where the readings and requests are: the audit log, usage_history.json,
    provider_quota_history.json and the history archive directory."""
    audit: Path
    weekly: Path
    provider: Path
    archive: Path | None = None


def fingerprint(accounts, providers, prices, min_step=5):
    """What a cache depends on besides the files it read: PARSER_VERSION, the effective price table,
    the accounts and providers it follows and the step. Billing is applied when reporting."""
    document = json.dumps({"version": CACHE_VERSION, "parser": PARSER_VERSION, "prices": prices,
                           "accounts": sorted(accounts), "providers": sorted(providers), "min_step": min_step,
                           "margin": MARGIN_S}, sort_keys=True)
    return hashlib.sha256(document.encode()).hexdigest()


def build(sources, accounts, providers, prices, now, *, min_step=5, horizon=None, stop=None, key=None, pace=None):
    """A cache from every audit file and history sample since `horizon` (default HORIZON_DAYS back),
    read oldest first, one line at a time, the sources merged by the time each line was written."""
    horizon = now - HORIZON_DAYS * DAY if horizon is None else horizon
    key = key or fingerprint(accounts, providers, prices, min_step)
    cache = QuotaCache(accounts, providers, prices, min_step, key, horizon)
    cache.update(sources, now, stop, since=horizon, pace=pace)
    cache.built_at = now
    return cache


def load_cache(path, accounts, providers, prices, min_step=5, key=None):
    """The cache saved at `path`, or None when it is missing, damaged or out of date."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                return None
            data = stream.read(CACHE_MAX_BYTES + 1)
    except OSError:
        return None
    if len(data) > CACHE_MAX_BYTES:
        return None
    key = key or fingerprint(accounts, providers, prices, min_step)
    return QuotaCache.loads(data, accounts, providers, prices, min_step, key)


def refresh(cache, sources, accounts, providers, prices, now, *, min_step=5, stop=None, pace=None):
    """(cache, rebuilt): `cache` extended with what was written since, or a new one built from the
    archive when there is none, it was computed differently or the audit files do not continue it."""
    key = fingerprint(accounts, providers, prices, min_step)
    if cache is not None and cache.fingerprint == key:
        try:
            cache.extend(sources, now, stop, pace=pace)
            return cache, False
        except CacheStale:
            pass
    return build(sources, accounts, providers, prices, now, min_step=min_step, stop=stop, key=key, pace=pace), True


def pacer(stop, work=.015):
    """A `pace` callback for update(): after each `work` seconds, rest about as long, on `stop` so a
    shutdown does not wait. A build in the gateway's worker thread then holds the GIL about half the
    time instead of all of it."""
    began = [time.perf_counter()]

    def pace():
        spent = time.perf_counter() - began[0]
        if spent >= work:
            stop.wait(min(spent, .5))
            began[0] = time.perf_counter()
    return pace


# ---------------------------------------------------------------- valuation

def plan_lookup(billing, kind, name):
    """A function from a time to (plan name, monthly price, weight or None) for an account or provider
    with billing, else None."""
    if not billing:
        return None
    plans, timelines = billing
    timeline = timelines.get(kind, {}).get(name)
    if not timeline:
        return None

    def plan(ts):
        entry = plan_at(timeline, ts)
        spec = plans[entry[2]]
        weight = spec.get("weight")
        return entry[2], spec["price"], weight if number(weight) else None
    return plan


def series_figures(stretches, sampled, recent, latest, families, now, general_week, plan, minutes, weekly=True):
    """A series' figures. Each stretch is valued against the plan in force at its end (a plan change
    inside a stretch counts from the stretch's end; one before the first billing entry uses the first
    plan): its value multiple uses that plan's price. On a weekly limit its cost and tokens per point
    are also scaled by current weight / weight then, so they are in points of the current plan; weight
    is weekly quota, so other limits are not scaled."""
    current = plan(now) if plan else None
    window_price = subscription_window_price(current[1], minutes) if current else None
    dollar_rates, values, token_rates, fit_rows = [], [], [], []
    plans = defaultdict(int)
    for start, end, rise, facts in stretches if families is not None else ():
        if facts is None or not sum(facts[FAMILY * f] for f in families):
            continue
        then = plan(end) if plan else None
        scale = current[2] / then[2] if weekly and then and current[2] and then[2] else 1
        if not sum(facts[FAMILY * f + 1] for f in families):
            token_rates.append(tuple(sum(facts[FAMILY * f + 4 + i] for f in families) / rise * scale
                                     for i in range(4)))
        if not sum(facts[FAMILY * f + 2] for f in families):
            fable = facts[FAMILY + 3] if 1 in families else 0.0
            other = facts[3] if 0 in families else 0.0
            rate = (fable + other) / rise
            dollar_rates.append(rate * scale)
            if then:
                plans[then[0]] += 1
                value = subscription_value(rate, subscription_window_price(then[1], minutes))
                if value is not None:
                    values.append(value)
            if general_week:
                fit_rows.append((fable, other, rise / scale))
    dollars = spread(dollar_rates)
    tokens = dict(zip(TOKEN_FIELDS, map(median, zip(*token_rates)))) if token_rates else None
    sample_count = len(sampled)
    outside = None
    if families is not None and sample_count:
        outside = sum(counts is not None and not sum(counts[f] for f in families) for _, _, counts in sampled)
    remaining = None
    accepted = [(Reading(at, percent, at if flags & 2 else None), bool(flags & 1)) for at, percent, flags in recent]
    if latest and (latest.reset is None or latest.reset > now):
        left = max(0, 100 - latest.percent)
        usd = left * dollars["median"] if dollars else None
        pace = recent_quota_pace(accepted, now)
        stale = now - latest.at > PROJECTION_STALE_S
        exhausts_at = latest.at if left == 0 else latest.at + DAY * left / pace if pace else None
        hours = max(0, (exhausts_at - now) / 3600) if exhausts_at is not None and not stale else None
        reset_hours = (latest.reset - now) / 3600 if latest.reset is not None else None
        lasts_until_reset = (not stale and latest.reset is not None and left > 0
                             and (pace == 0 or (exhausts_at is not None and exhausts_at > latest.reset)))
        remaining = {"percent": left, "usd": usd,
                     "tokens": {k: left * v for k, v in tokens.items()} if tokens else None,
                     "hours": hours, "reset_in_hours": reset_hours, "lasts_until_reset": lasts_until_reset,
                     "stale": stale, "exhausts_at": exhausts_at,
                     "pace_points_per_day": pace}
    value = spread(values)
    result = {
        "latest": {"at": latest.at, "used_percent": latest.percent, "reset": latest.reset} if latest else None,
        "intervals": len(stretches), "cost_intervals": len(dollar_rates), "token_intervals": len(token_rates),
        "traffic_attributed": families is not None,
        "sampled_intervals": sample_count, "outside_intervals": outside,
        "outside_share": outside / sample_count if outside is not None else None,
        "usd_per_percent": dollars, "tokens_per_percent": tokens, "remaining": remaining,
        "subscription_window_usd": window_price, "value_multiple": value,
        "plan": current[0] if current else None, "plans": dict(plans),
    }
    if general_week:
        fit = fit_fable(fit_rows)
        if fit["fable_usd_per_percent"] is not None:
            fit.update(relative_quota_per_dollar=fit["a"] / fit["b"],
                       fable_value_multiple=subscription_value(fit["fable_usd_per_percent"], window_price),
                       other_value_multiple=subscription_value(fit["other_usd_per_percent"], window_price))
        result["fable_fit"] = fit
    return result


def spread(values):
    if not values:
        return None
    q1, _, q3 = quantiles(values, n=4, method="inclusive") if len(values) > 1 else (None, None, None)
    return {"median": median(values), "q1": q1, "q3": q3}


def subscription_window_price(monthly_price, minutes):
    if number(monthly_price) and number(minutes):
        return monthly_price * minutes / MONTH_MINUTES or None
    return None


def subscription_value(usd_per_percent, window_price):
    if usd_per_percent is None or window_price is None:
        return None
    value = usd_per_percent * 100 / window_price
    return value if isfinite(value) else None


# ---------------------------------------------------------------- audit and history files

def audit_tail(stream, end, size):
    """Yield complete lines in reverse order, using None for an oversized line."""
    start = end - size
    pending = b""
    while end > start:
        offset = max(start, end - 64 * 1024)
        stream.seek(offset)
        parts = stream.read(end - offset).split(b"\n")
        end = offset
        if len(parts) > 1:
            if pending is not None and len(parts[-1]) + len(pending) <= AUDIT_TAIL_LINE_BYTES:
                yield parts[-1] + pending
            else:
                yield None
            yield from reversed(parts[1:-1])
            pending = parts[0]
        elif pending is not None:
            pending = parts[0] + pending if len(parts[0]) + len(pending) <= AUDIT_TAIL_LINE_BYTES else None
    if pending is None or (not start and pending):
        yield pending


def audit_name(audit_name: str):
    """How rotated copies of an audit file named like audit.jsonl are named: audit-STAMP.jsonl while
    compression is pending, audit-STAMP.jsonl.gz after, STAMP the rotation time (UTC, microseconds)."""
    stem, dot, suffix = audit_name.rpartition(".")
    stem, suffix = (stem, dot + suffix) if stem else (audit_name, "")
    return stem, suffix, re.compile(re.escape(stem) + r"-(\d{8}T\d{6}\.\d{6})Z" + re.escape(suffix) + r"(\.gz)?")


def stamp_time(stamp: str) -> float:
    return calendar.timegm(datetime.strptime(stamp[:15], "%Y%m%dT%H%M%S").timetuple()) + int(stamp[16:]) / 1e6


def rotated_audit_files(audit_name_: str, names) -> list:
    """Rotated audit files, newest first, as (file name, rotation time or None). A compressed file
    stands for the plain one with the same stamp: compression renames it into place before removing
    the plain one, so reading only it never counts a record twice. Numbered copies (audit.jsonl.1,
    from releases before compression) come last, .1 first; their time is their mtime."""
    _, _, pattern = audit_name(audit_name_)
    dated, numbered = {}, []
    legacy = re.compile(re.escape(audit_name_) + r"\.([1-9]\d{0,5})")
    for name in names:
        if m := pattern.fullmatch(name):
            if m[2] or m[1] not in dated:
                dated[m[1]] = name
        elif m := legacy.fullmatch(name):
            numbered.append((int(m[1]), name))
    return ([(dated[stamp], stamp_time(stamp)) for stamp in sorted(dated, reverse=True)]
            + [(name, None) for _, name in sorted(numbered)])


def audit_log_lines(audit_path, scan, stop=None, *, errors=None, since=None, max_bytes=None):
    """Lines of the live audit file and then the rotated ones, newest first. Stops before a rotated
    file that ended before `since`, and once `max_bytes` of uncompressed data was read. A compressed
    file is read into memory whole; a damaged one is skipped with a warning."""
    scan.update(limited=False, skipped_lines=0)
    try:
        directory = os.open(audit_path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return
    except OSError:
        if errors is None:
            raise
        errors.append(f"{audit_path.name} directory could not be read")
        return
    remaining = max_bytes
    seen_files = set()
    name = audit_path.name
    try:
        files = [(audit_path.name, None)] + rotated_audit_files(audit_path.name, os.listdir(directory))
        for i, (name, ended) in enumerate(files):
            check_stop(stop)
            if since is not None and ended is not None and ended < since:
                break
            try:
                fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            except OSError as exc:
                if exc.errno not in (errno.ENOENT, errno.ELOOP):
                    raise
                if exc.errno == errno.ENOENT and ended is not None and not name.endswith(".gz"):
                    files.insert(i + 1, (name + ".gz", ended))  # compressed since the listing
                continue
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(stream.fileno())
                inode = info.st_dev, info.st_ino
                if not stat.S_ISREG(info.st_mode) or inode in seen_files:
                    continue
                seen_files.add(inode)
                if i and ended is None and since is not None and info.st_mtime < since:
                    break  # a numbered copy last written before `since`
                if name.endswith(".gz"):
                    try:
                        data = read_bounded(gzip.GzipFile(fileobj=stream), AUDIT_GZ_READ_MAX)
                        if len(data) > AUDIT_GZ_READ_MAX:
                            raise OSError(f"over {AUDIT_GZ_READ_MAX >> 20} MiB uncompressed")
                    except (OSError, EOFError, zlib.error) as exc:
                        warning = f"{name} is damaged and was skipped ({type(exc).__name__})"
                        if errors is None:
                            print(f"warning: {warning}", file=sys.stderr)
                        else:
                            errors.append(warning)
                        continue
                    stream, end = io.BytesIO(data), len(data)
                else:
                    end = info.st_size
                size = end if remaining is None else min(end, remaining)
                for line in audit_tail(stream, end, size):
                    check_stop(stop)
                    if line is None:
                        scan["skipped_lines"] += 1
                    elif line:
                        yield line
                if remaining is not None:
                    remaining -= size
                    if not remaining:
                        scan["limited"] = True
                        break
    except OSError:
        if errors is None:
            raise
        errors.append(f"{name} could not be read")
    finally:
        os.close(directory)


def read_bounded(stream, limit, chunk=1 << 20):
    """Up to limit + 1 bytes of a stream, read a MiB at a time: one read(limit + 1) reserves that much
    memory up front (Python 3.12 and later)."""
    parts, size = [], 0
    while size <= limit:
        part = stream.read(min(chunk, limit + 1 - size))
        if not part:
            break
        parts.append(part)
        size += len(part)
    return b"".join(parts)


def quota_history_file(path, default, warnings):
    bound = 16 * 1024 * 1024
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > bound:
                raise ValueError("invalid history file size or type")
            data = stream.read(bound + 1)
        if len(data) > bound:
            raise ValueError("history file too large")
        result = json.loads(data)
        if not isinstance(result, type(default)):
            raise ValueError("unexpected history file format")
        return result
    except FileNotFoundError:
        pass
    except (OSError, ValueError, RecursionError):
        warnings.append(f"{path.name} could not be read")
    return default


# ---------------------------------------------------------------- report

def quota_limit_label(row):
    limit = {"7d_oi": "Fable 7d", "imagegen_premium": "images"}.get(row["limit"], row["limit"])
    minutes = row["minutes"]
    if minutes == 10080:
        return f"{limit} 7d"
    if minutes:
        window = f"{minutes // 60}h" if minutes % 60 == 0 else f"{minutes}m"
        return f"{limit} {window}"
    return limit


def quota_rate_summary(series):
    summary = []
    for row in series:
        latest, remaining, tokens = row["latest"], row["remaining"], row["tokens_per_percent"]
        summary.append({
            "kind": row["kind"], "account": row["name"], "limit": quota_limit_label(row),
            "used_percent": latest["used_percent"] if latest else None,
            "usd_per_percent": row["usd_per_percent"],
            "subscription_window_usd": row["subscription_window_usd"],
            "value_multiple": row["value_multiple"],
            "output_tokens_per_percent": tokens["output_tokens"] if tokens else None,
            "usd_left": remaining["usd"] if remaining else None,
            "time_left": {k: remaining[k] for k in ("hours", "reset_in_hours", "lasts_until_reset",
                                                    "pace_points_per_day", "stale", "exhausts_at")}
            if remaining else None,
            "samples": row["cost_intervals"],
            "legacy_history_samples": row["legacy_history_samples"],
        })
    return summary


def read_report(sources, accounts, providers, prices, now, *, billing=None, days=14, min_step=5, stop=None,
                cache_path=None):
    """The report over the last `days` days: from the gateway's cache at `cache_path` when it was
    computed the same way and covers them, extended in memory with what was written since (the file
    is left alone); else from a scan of the audit and history files since then."""
    key = fingerprint(accounts, providers, prices, min_step)
    cache = load_cache(cache_path, accounts, providers, prices, min_step, key) if cache_path else None
    saved_at = cache.updated_at if cache is not None else None
    if cache is not None and cache.covers(now, days):
        try:
            cache.extend(sources, now, stop)
        except (CacheStale, OSError):
            cache = None
        else:
            if cache.incomplete:
                cache = None
    else:
        cache = None
    origin = {"cache": cache is not None, "built_at": cache and cache.built_at, "saved_at": saved_at if cache else None}
    if cache is None:
        cache = build(sources, accounts, providers, prices, now, min_step=min_step, horizon=now - days * DAY,
                      stop=stop, key=key)
    report = cache.report(now, days=days, billing=billing, stop=stop)
    report["computed_from"] = origin
    return report
