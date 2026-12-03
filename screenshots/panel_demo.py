"""Serve the panel with made-up demo data, to look at it or screenshot it.

    python3 screenshots/panel_demo.py                  # serve on http://127.0.0.1:8765/rotate/panel
    python3 screenshots/panel_demo.py --shots /tmp/wp-cr/panel/shots   # write panel-390.png and panel-1280.png

--shots runs the cached Playwright headless Chromium (CHROME overrides its path). Standard
library only; the panel is read from rotator.py the way the tests read it, nothing is imported.
"""
import ast
import json
import math
import os
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CHROME = os.environ.get("CHROME", str(Path.home() / ".cache/ms-playwright/chromium_headless_shell-1181/chrome-linux/headless_shell"))
PORT = 8765
H, D = 3600, 86400


def panel_html() -> str:
    tree = ast.parse((ROOT / "rotator.py").read_text())
    return next(ast.literal_eval(n.value) for n in tree.body
                if isinstance(n, ast.Assign) and any(getattr(t, "id", None) == "PANEL_HTML" for t in n.targets))


def daytime(t: float) -> float:
    """Usage comes in working hours: a weight that peaks mid-afternoon and is near zero at night."""
    return max(0.05, math.sin(math.pi * ((t / H) % 24 - 7) / 14)) if 7 <= (t / H) % 24 <= 21 else 0.05


def week(now: float, resets: list, per_day: float, start: float, step: float = 1800, used: float = 30.0) -> list:
    """[ts, used %] every step from start to now: usage climbs in the daytime, drops to 0 at each reset."""
    points, t = [], start
    while t <= now:
        if any(t - step < r <= t for r in resets):
            used = 0.0
        used = min(100.0, used + per_day * daytime(t) * step / D * 2)
        points.append([round(t), round(used, 1)])
        t += step
    return points


def archive_step(days) -> dict:
    """The archive's thinning step, as the server gives it with history beyond its 31 live days."""
    return {"archive_step": max(1800, math.ceil((days - 31) * D / 1500 / 1800) * 1800)} if days and days > 31 else {}


def since(points: list, days) -> list:
    """As the server serves ?days=N: the last N days, the newest point before them, and beyond the 31 live days
    the archive's thinning (30 minutes, coarser so a year is about 1500 points)."""
    if not days:
        return points
    cutoff, live = points[-1][0] - days * D, points[-1][0] - 31 * D
    step = archive_step(days).get("archive_step", 1800)
    first = next((i for i, p in enumerate(points) if p[0] >= cutoff), len(points))
    kept = points[max(first - 1, 0):]
    return [p for i, p in enumerate(kept) if p[0] >= live or i + 1 == len(kept)
            or kept[i + 1][0] // step != p[0] // step]


def demo(now: float, days=None) -> dict:
    """Two Ultra accounts (weight 2 each: 400% of a Max week) and one OpenAI provider of weight 0.9, 120 days back:
    the 31 live days and an archive."""
    now = now // 300 * 300
    a_reset, b_reset, o_reset = now - 4 * D + 5 * H, now - 2 * D - 3 * H, now - 3 * D + 2 * H
    start, past = now - 120 * D, lambda r: [r - k * 7 * D for k in range(18)]
    a = week(now, past(a_reset), 22, start)
    b = week(now, past(b_reset), 30, start)
    series = [[t, round(2 * (u + v), 1), 400] for (t, u), (_, v) in zip(a, b)]
    used = series[-1][1]
    rate = 2 * (22 + 30)  # % of a Max week a day, both accounts
    full = now + (400 - used) / rate * D
    back = a_reset + 7 * D
    projection = [[round(now), used, 400], [round(full), 400, 400], [round(back), 400, 400],
                  [round(back), 200, 400], [round(now + 7.5 * D), 200 + min(200, rate * (now + 7.5 * D - back) / D), 400]]
    # As the server keeps it: a reading every 5 minutes for 14 days, one per 30 minutes before.
    codex = [[t, u, min(r for r in past(o_reset) + [o_reset + 7 * D] if r > t), "usage"]
             for t, u in week(now, past(o_reset), 30, start, 300, 15.0) if t >= now - 14 * D or t % 1800 == 1500]
    o_rate = codex[-1][1] - next(p[1] for p in codex if p[0] >= now - D)  # points a day; enough to run out before the reset
    o_full, o_back, o_end = now + (100 - codex[-1][1]) / o_rate * D, o_reset + 7 * D, now + 7.5 * D
    o_projection = [[round(now), codex[-1][1]], [round(o_full), 100], [round(o_back), 100], [round(o_back), 0],
                    [round(o_end), round(min(100, o_rate * (o_end - o_back) / D), 1)]]
    claim = lambda u, reset: {"label": "7d", "families": ["default", "fable"], "effective_utilization": u,
                              "threshold": .98, "freshness": "current", "status": "allowed", "reset": reset, "seen_at": now - 60}
    five = lambda u: {"label": "5h", "families": ["default", "fable"], "effective_utilization": u, "threshold": .8,
                      "freshness": "current", "status": "allowed", "reset": now + 3 * H, "seen_at": now - 60}
    account = lambda used5, used7, reset: {"priority": 100, "status": "ok", "last_seen": now - 30,
                                           "eligible_by_family": {"default": True, "fable": True},
                                           "claims": {"5h": five(used5), "7d": claim(used7, reset)}}
    usage = lambda r, c: {"requests": r, "input_tokens": r * 900, "output_tokens": r * 400,
                          "cache_read": r * 20000, "cache_write": r * 1500, "cost_usd": c}
    status = {
        "accounts": {"demo-1": account(.42, a[-1][1] / 100, back), "demo-2": account(.12, b[-1][1] / 100, b_reset + 7 * D)},
        "active_by_family": {"default": "demo-1", "fable": "demo-1"}, "manual_by_family": {},
        "strategy": "drain", "weekly": {"series": since(series, days), "projection": projection, "rate_per_day": float(rate),
                                        "eta": round(full), "back": round(back), "back_account": "demo-1", "capacity": 400,
                                        "history_from": series[0][0]} | archive_step(days),
        "runway": {"anthropic": {"default": {"minutes_left": 300}}},
        "providers": {"openai": {"kind": "openai-siwc", "state": "ok", "reported_plan": "pro", "weight": 0.9, "images": {"state": "ok"},
                                 "quotas": {"codex": {"primary": {"used_percent": 22, "window_minutes": 300, "resets_at": now + 2 * H},
                                                      "secondary": {"used_percent": codex[-1][1], "window_minutes": 10080,
                                                                    "resets_at": o_reset + 7 * D},
                                                      "plan": "pro", "seen_at": now - 120},
                                            "imagegen_premium": {"primary": {"used_percent": 0, "window_minutes": 1440,
                                                                             "resets_at": now + 10 * H}, "seen_at": now - 900}}}},
        "recent_events": [{"ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(now - 5 * H)), "family": "default",
                           "from": "demo-2", "to": "demo-1", "reason": "threshold"}],
        "device_pins": {"laptop": {"account_pin": None, "source": "config"}}, "pin_targets": {"demo-1": True, "demo-2": True},
        "usage_resets": [{"id": "d1e2m3o4", "target": "demo-2", "kind": "claude", "type": "weekly",
                          "expires_at": now + 2 * D, "status": "pending", "note": "from support"}],
        "reset_targets": {"demo-1": "claude", "demo-2": "claude", "openai": "openai-siwc"},
        "panel_pin_configured": True, "reset_reminders_enabled": True,
        "grantable_providers": ["anthropic", "openai", "openrouter"], "restart_available": True,
        "api_key_sets": {"router-paid": {"provider": "openrouter", "upstream": "https://openrouter.ai/api",
                                         "keys": ["router-1", "router-2"], "state": "ok", "unavailable": [], "rejected": []}},
        "api_key_providers": {"anthropic": "https://api.anthropic.com", "openai": "https://api.openai.com",
                              "openrouter": "https://openrouter.ai/api"},
    }
    stats = {
        "devices": {"laptop": {"online": True, "last_seen_min": 1, "key_suffix": "9f3a", "last_model": "claude-opus-5-5", "providers": ["anthropic"],
                               "api_key_pins": {}, "account_pin": None},
                    "phone": {"online": False, "last_seen_min": 95, "key_suffix": "27bc", "last_model": "gpt-5.5", "providers": ["openai", "openrouter"],
                              "api_key_pins": {"openrouter": "router-paid"}, "account_pin": None}},
        "by_device": {"laptop": usage(310, 41.2), "phone": usage(40, 3.1)},
        "by_model": {"claude-opus-5-5": usage(250, 38.0), "gpt-5.5": usage(100, 6.3)},
        "by_account": {"demo-1": usage(210, 30.5), "demo-2": usage(100, 10.7)},
        "periods": {"since": "2026-10-01", "7d": {"device": {"laptop": usage(2100, 260), "phone": usage(300, 21)},
                                                  "model": {"claude-opus-5-5": usage(1900, 250), "gpt-5.5": usage(500, 31)}},
                    "30d": {"device": {"laptop": usage(8800, 1090), "phone": usage(1200, 88)}},
                    "all": {"device": {"laptop": usage(15000, 1900), "phone": usage(2000, 150)}},
                    "trend": {"laptop": [30, 42, 38, 51, 47, 40, 45], "phone": [3, 1, 4, 2, 5, 3, 3]}},
        "alerts": [],
        "billing": {name: {"plan": "ultra", "price": 200, "renews": time.strftime("%Y-%m-%d", time.localtime(now + renew * D)),
                           "periods": [{"start": time.strftime("%Y-%m-%d", time.localtime(now - (30 - renew) * D)),
                                        "end": time.strftime("%Y-%m-%d", time.localtime(now + renew * D)),
                                        "days": 30, "elapsed": 30 - renew, "covered": 30 - renew, "plans": ["ultra"],
                                        "price": 200, "used": used, "peak": peak, "limited_h": 0, "blocked_h": 0,
                                        "usage": usage(9000, cost), "pool_used": 58, "pool_peak": 81}]}
                    for name, renew, used, peak, cost in (("demo-1", 9, 44, 71, 1650), ("demo-2", 17, 61, 88, 2100))},
    }
    return {"/rotate/status": status, "/rotate/stats": stats,
            "/rotate/quota-history": {"as_of": now, "history_from": codex[0][0], "providers": {"openai": [{
                "limit": "codex", "minutes": 10080, "points": since(codex, days), "projection": o_projection,
                "eta": round(o_full), "note": None}]}} | archive_step(days),
            "/rotate/quota-rate": {"computed_at": now - 300, "summary": [], "fits": []}}


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        path, _, query = self.path.partition("?")
        days = next((int(v) for k, _, v in (p.partition("=") for p in query.split("&")) if k == "days" and v.isdigit()), None)
        if path == "/rotate/panel":
            body, kind = panel_html().encode(), "text/html"
        elif path in (data := demo(time.time(), days)):
            body, kind = json.dumps(data[path]).encode(), "application/json"
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def main():
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    if "--shots" not in sys.argv:
        print(f"http://127.0.0.1:{PORT}/rotate/panel")
        server.serve_forever()
    out = Path(sys.argv[sys.argv.index("--shots") + 1])
    out.mkdir(parents=True, exist_ok=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    for width, height in ((390, 2400), (1280, 2000)):
        subprocess.run([CHROME, "--headless", "--hide-scrollbars", "--virtual-time-budget=5000",
                        f"--window-size={width},{height}", f"--screenshot={out / f'panel-{width}.png'}",
                        f"http://127.0.0.1:{PORT}/rotate/panel"], check=True, capture_output=True)
        print(out / f"panel-{width}.png")


if __name__ == "__main__":
    main()
