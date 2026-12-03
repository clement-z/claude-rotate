"""History retention for the panel's 30-day range: 31 days kept (to the start of that UTC day), older than 14 days
thinned to 30 minutes."""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import providers as P

D, NOW = 86400, 1_800_000_000
PASS = 0


def check(name, cond):
    global PASS
    print(("ok  " if cond else "FAIL") + " " + name)
    if not cond:
        sys.exit(1)
    PASS += 1


def filled(days, series=(("codex", 300), ("codex", 10080), ("imagegen_premium", 1440))):
    """A history with one reading per 5-minute poll for `days`, as the usage poll records it."""
    history = P.QuotaHistory()
    t = NOW - days * D
    while t <= NOW:
        for limit, minutes in series:
            history.add(limit, minutes, [t, 40, NOW + D, "usage"])
        t += P.QUOTA_BUCKET_S
    return history


check("history is kept 31 days", P.HISTORY_DAYS == 31)
history = filled(35)
history.prune(NOW)
points = [p[0] for p in history.snapshot(NOW)[0]["points"]]
recent = [t for t in points if t >= NOW - 14 * D]
older = [t for t in points if t < NOW - 14 * D]
check("points before the UTC day 31 days back leave (for the archive)",
      min(points) >= P.history_cutoff(NOW) > NOW - 32 * D and min(points) < NOW - 31 * D + P.QUOTA_BUCKET_S)
check("the last 14 days keep every 5-minute reading",
      len(recent) == 14 * D // P.QUOTA_BUCKET_S + 1)
slots = [t // 1800 for t in older]
check("14 to 31 days back keeps one reading per 30 minutes", len(slots) == len(set(slots))
      and len(older) >= 17 * 48 - 1)
check("the thinned reading is the latest in its slot",
      all(t % 1800 == 1800 - P.QUOTA_BUCKET_S for t in older[1:-1]))
history.prune(NOW)
check("thinning again changes nothing", [p[0] for p in history.snapshot(NOW)[0]["points"]] == points)
check("a series cap leaves room for 31 days once thinned",
      P.QUOTA_MAX_POINTS >= len(points) + 1)

dense = len(json.dumps(filled(30).snapshot(NOW)))
thinned_history = filled(30)
thinned_history.prune(NOW)
thinned = len(json.dumps(thinned_history.snapshot(NOW)))
print(f"30-day history of 3 series: {dense} bytes unthinned, {thinned} bytes thinned")
check("a 30-day history serves at most 14 days at 5 min plus 17 days at 30 min",
      thinned < dense * 0.6 and thinned < 600_000)

print(f"\nall {PASS} checks passed")
