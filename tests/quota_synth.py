"""Synthetic gateway audit and quota history for quota-rate tests and measurements.

`generate` makes the records of a period; `Install` writes them into a state and log directory as the
gateway would by a given time: audit lines appended to audit.jsonl, rotated by renaming and compressed,
usage_history.json and provider_quota_history.json rewritten whole, history older than 31 days moved
to the archive's day files."""

import gzip
import json
import os
import random
import time
from datetime import datetime, timezone
from pathlib import Path

DAY = 86400
LIVE_DAYS = 31


def iso(t):
    return datetime.fromtimestamp(t, timezone.utc).isoformat()


def stamp(t):
    return time.strftime("%Y%m%dT%H%M%S", time.gmtime(t)) + f".{int(round(t % 1 * 1e6)) % 1000000:06d}Z"


def utc_day(t):
    return time.strftime("%Y-%m-%d", time.gmtime(t))


class Quota:
    """A limit's use: rises with cost, resets at its deadline, now and then credited back."""

    def __init__(self, rng, period, per_dollar, start):
        self.rng, self.period, self.per_dollar = rng, period, per_dollar
        self.used, self.reset = 0.0, start + rng.uniform(0, period)

    def spend(self, t, dollars):
        while t >= self.reset:
            self.used, self.reset = 0.0, self.reset + self.period
        self.used = min(1.0, self.used + dollars * self.per_dollar * self.rng.uniform(.6, 1.4))
        if self.rng.random() < .002:
            self.used = max(0.0, self.used - .2)  # a mid-window credit

    def header(self):
        value = round(self.used, 2)
        if self.rng.random() < .01:
            value = max(0.0, round(value - .01, 2))  # an isolated one-point dip
        return value


def generate(start, end, *, per_day=7500, seed=1, accounts=("a", "b"), provider="work",
             legacy_until=None, max_duration=1200, junk=True):
    """(audit records in write order, weekly samples, provider points by (limit, minutes))."""
    from pricing import api_cost
    rng = random.Random(seed)
    count = int((end - start) / DAY * per_day)
    times = sorted(rng.uniform(start, end) for _ in range(count))
    scale = 1500 / per_day  # about the same rise per day at any request rate
    quotas = {name: {"5h": Quota(rng, 5 * 3600, .02 * scale, start), "7d": Quota(rng, 7 * DAY, .002 * scale, start),
                     "7d_oi": Quota(rng, 7 * DAY, .003 * scale, start),
                     "learned": Quota(rng, DAY, .004 * scale, start)} for name in accounts}
    codex = Quota(rng, 7 * DAY, .01 * scale, start)
    seen = {}  # account -> (util_at, 7d value, reset) of its latest header
    records, samples, points = [], [], {("codex", 10080): [], ("imagegen_premium", 1440): []}
    images = Quota(rng, DAY, .01, start)
    next_sample = start + 1800
    next_point = start + 300
    for t in times:
        while next_sample <= t:
            snapshot = {name: [round(v[1], 4), v[2]] for name, v in seen.items() if v[2] > next_sample}
            if snapshot:
                sample = {"ts": round(next_sample), "accounts": snapshot}
                if legacy_until is None or next_sample >= legacy_until:
                    sample["seen_at"] = {name: seen[name][0] for name in snapshot}
                samples.append(sample)
            next_sample += 1800
        while next_point <= t:
            codex.spend(next_point, 0)
            points["codex", 10080].append([next_point, round(codex.used * 100), codex.reset, "usage"])
            if rng.random() < .05:
                images.spend(next_point, 1)
                points["imagegen_premium", 1440].append([next_point, round(images.used * 100), images.reset, "images"])
            next_point += 300
        roll = rng.random()
        if junk and roll < .03:
            records.append(rng.choice([
                {"ts": iso(t), "account": rng.choice(accounts), "path": "/v1/models", "method": "GET", "status": 200},
                {"ts": iso(t), "admin": "set-panel-pin"},
                {"ts": iso(t), "account": rng.choice(accounts), "path": "/v1/messages/count_tokens", "method": "POST"},
            ]))
            continue
        usage = {"input_tokens": rng.randint(1, 4000), "output_tokens": rng.randint(50, 8000),
                 "cache_read_input_tokens": rng.randint(0, 150_000), "cache_creation_input_tokens": rng.randint(0, 20_000)}
        if roll < .12:
            model = rng.choice(["gpt-6.2-sol", "gpt-5.5"]) if rng.random() > .001 else "gpt-9-unknown"
            record = {"ts": iso(t), "provider": provider, "path": "/openai/v1/responses", "method": "POST",
                      "model": model, "status": 200, "usage": usage}
            codex.spend(t, api_cost(model, usage, provider))
            records.append(record)
            continue
        name = rng.choice(accounts)
        fable = rng.random() < .4
        model = "claude-fable-5-2" if fable else rng.choice(["claude-opus-5-5", "claude-sonnet-5-5"])
        if rng.random() < .001:
            usage = None  # a failed request: no token counts
        duration = min(max_duration, rng.expovariate(1 / 40))
        observed = t - duration
        dollars = api_cost(model, usage or {})
        limits = quotas[name]
        # "learned", a claim of another name: on Fable answers, and on a few others of the first account
        claims = ("5h", "7d") + (("7d_oi", "learned") if fable else ("learned",) if name == accounts[0]
                                 and rng.random() < .1 else ())
        for claim in claims:
            limits[claim].spend(observed, dollars)
        util = {claim: limits[claim].header() for claim in claims}
        record = {"ts": iso(t), "account": name, "path": "/v1/messages", "method": "POST", "model": model,
                  "status": 200, "util": util}
        if usage is not None:
            record["usage"] = usage
        if legacy_until is None or t >= legacy_until:
            record["util_at"] = observed
        if rng.random() < .3:
            record["ratelimit"] = {f"unified-{c}-reset": str(limits[c].reset) for c in util}
        if not seen.get(name) or observed >= seen[name][0]:
            seen[name] = (observed if "util_at" in record else t, util["7d"], limits["7d"].reset)
        records.append(record)
    return records, samples, points


class Install:
    """A gateway's files as of a time: call `at(t)` with increasing times."""

    def __init__(self, root, records, samples, points, *, provider="work", rotate_every=2000, keep_plain=1):
        self.root = Path(root)
        self.logs, self.state = self.root / "logs", self.root / "state"
        self.archive = self.state / "history"
        for path in (self.logs, self.state):
            path.mkdir(parents=True, exist_ok=True)
        self.audit = self.logs / "audit.jsonl"
        self.records = [(datetime.fromisoformat(r["ts"]).timestamp(), json.dumps(r)) for r in records]
        self.samples, self.points, self.provider = samples, points, provider
        self.rotate_every, self.keep_plain = rotate_every, keep_plain
        self.written = 0
        self.pending = False
        self.rotated = []

    def rotate(self, when):
        rotated = self.logs / f"audit-{stamp(when)}.jsonl"
        os.rename(self.audit, rotated)
        self.audit.touch()
        self.rotated.append(rotated)
        for old in self.rotated[:-self.keep_plain] if self.keep_plain else self.rotated:
            if old.exists():
                Path(str(old) + ".gz").write_bytes(gzip.compress(old.read_bytes(), mtime=0))
                old.unlink()

    def at(self, t, *, partial=False):
        """Write what the gateway had written by `t`; with `partial`, also half of the next audit line."""
        while self.written < len(self.records) and self.records[self.written][0] <= t:
            line = self.records[self.written][1] + "\n"
            with open(self.audit, "a") as live:
                live.write(line[len(line) // 2:] if self.pending else line)
            self.pending = False
            self.written += 1
            if self.written % self.rotate_every == 0:
                self.rotate(self.records[self.written - 1][0] + .001)
        if partial and not self.pending and self.written < len(self.records):
            line = self.records[self.written][1] + "\n"
            with open(self.audit, "a") as live:
                live.write(line[:len(line) // 2])
            self.pending = True
        cutoff = (t - LIVE_DAYS * DAY) // DAY * DAY
        live = [s for s in self.samples if cutoff <= s["ts"] <= t]
        old = [s for s in self.samples if s["ts"] < cutoff]
        self.write_archive("weekly", old, lambda s: s["ts"])
        (self.state / "usage_history.json").write_text(json.dumps(live))
        providers = []
        old = []
        for (limit, minutes), series in self.points.items():
            kept = [p for p in series if cutoff <= p[0] <= t]
            old += [[self.provider, limit, minutes, p] for p in series if p[0] < cutoff]
            if kept:
                providers.append({"limit": limit, "minutes": minutes, "points": kept})
        self.write_archive("quota", old, lambda r: r[3][0])
        (self.state / "provider_quota_history.json").write_text(
            json.dumps({"version": 1, "providers": {self.provider: providers} if providers else {}}))

    def write_archive(self, kind, records, ts):
        by_day = {}
        for record in records:
            by_day.setdefault(utc_day(ts(record)), []).append(record)
        if by_day:
            self.archive.mkdir(exist_ok=True)
        for day, batch in by_day.items():
            path = self.archive / f"{kind}-{day}.jsonl.gz"
            if not path.exists():
                path.write_bytes(gzip.compress(("\n".join(json.dumps(r) for r in batch) + "\n").encode(), mtime=0))
