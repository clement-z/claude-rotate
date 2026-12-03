"""claude-rotate-admin under a temporary prefix with a fake systemctl and dummy secrets.

  python3 tests/test_admin.py

Nothing here touches /etc, /opt, /var or a real service: CLAUDE_ROTATE_PREFIX points
every managed path into a temporary directory and a recording systemctl stub is
first on PATH.
"""
import http.server
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ADMIN = ROOT / "deploy" / "claude_rotate_admin.py"
UNIT_TEXT = (ROOT / "deploy" / "claude-rotate.service").read_text()
TOKEN = "sk-ant-oat01-dummy-admin-test-token-0001"

FAKE_SYSTEMCTL = r"""#!/bin/sh
# Recording systemd stub for tests. State lives in $FAKE_SYSTEMD_DIR.
d="$FAKE_SYSTEMD_DIR"
echo "$*" >> "$d/calls.log"
[ -e "$d/fail-all" ] && exit 1
state() { cat "$d/active" 2>/dev/null || echo inactive; }
enabled() { cat "$d/enabled" 2>/dev/null || echo disabled; }
case "$1" in
  is-active) [ "$(state)" = active ] ;;
  is-enabled) enabled ;;
  enable|start|restart)
    if [ -e "$d/fail-start" ]; then echo inactive > "$d/active"; echo "Job for claude-rotate.service failed." >&2; exit 1; fi
    [ "$1" = enable ] && echo enabled > "$d/enabled"
    echo active > "$d/active" ;;
  stop)
    [ -e "$d/fail-stop" ] && exit 1
    [ -x "$d/on-stop" ] && "$d/on-stop"
    echo inactive > "$d/active" ;;
  disable) echo disabled > "$d/enabled"; case "$*" in *--now*) echo inactive > "$d/active" ;; esac ;;
  show) printf 'ActiveState=%s\nSubState=running\nNRestarts=0\nUnitFileState=%s\nMainPID=0\n' "$(state)" "$(enabled)" ;;
  daemon-reload) if [ -e "$d/fail-reload" ]; then exit 1; fi ;;
  reset-failed) ;;
  *) echo "fake systemctl: unexpected $*" >&2; exit 9 ;;
esac
"""


class Fixture:
    def __init__(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="claude-rotate-admin-test-"))
        self.prefix = self.tmp / "prefix"
        self.prefix.mkdir()
        (self.prefix / "etc/systemd/system").mkdir(parents=True)
        (self.prefix / "etc/systemd/system/claude-rotate.service").write_text(UNIT_TEXT)
        self.fake = self.tmp / "fake-systemd"
        self.fake.mkdir()
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        (self.bin / "systemctl").write_text(FAKE_SYSTEMCTL)
        (self.bin / "systemctl").chmod(0o700)
        self.env = dict(os.environ, CLAUDE_ROTATE_PREFIX=str(self.prefix), FAKE_SYSTEMD_DIR=str(self.fake),
                        PATH=str(self.bin) + os.pathsep + os.environ["PATH"])
        self.etc = self.prefix / "etc/claude-rotate"
        self.config = self.etc / "config.json"
        self.tokens = self.etc / "tokens"
        self.state_dir = self.prefix / "var/lib/claude-rotate"
        self.state = self.state_dir / "state.json"
        self.access = self.state_dir / "access.json"  # devices and API key sets, once migrated
        self.api_keys = self.state_dir / "api-keys"

    def run(self, *args, input=None, env=None):
        return subprocess.run([sys.executable, "-I", str(ADMIN), *args], env=env or self.env, input=input,
                              text=True, capture_output=True, timeout=60)

    def calls(self):
        log = self.fake / "calls.log"
        return log.read_text().splitlines() if log.exists() else []

    def reset_calls(self):
        (self.fake / "calls.log").unlink(missing_ok=True)

    def set_active(self, active):
        (self.fake / "active").write_text("active" if active else "inactive")

    def cfg(self):
        return json.loads(self.config.read_text())

    def view(self):
        """The configuration as the admin sees it: config.json with access.json's devices and API key sets."""
        cfg = self.cfg()
        if self.access.exists():
            cfg.update({k: v for k, v in json.loads(self.access.read_text()).items() if k != "version"})
        return cfg

    def snapshot(self):
        """Everything a device or API key command may write: config, access.json, keys, backups."""
        read = lambda p: p.read_bytes() if p.exists() else None  # noqa: E731
        keys = sorted((p.name, p.read_bytes()) for p in self.api_keys.iterdir()) if self.api_keys.exists() else []
        return (read(self.config), read(self.access), keys, sorted(p.name for p in self.etc.glob("pre-*")),
                sorted((p.name, p.read_bytes()) for p in self.tokens.iterdir() if p.is_file()))

    def write_view(self, cfg):
        self.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.access.write_text(json.dumps({"version": 1, "devices": cfg["devices"],
                                           "api_key_sets": cfg.get("api_key_sets", {})}))
        self.config.write_text(json.dumps({k: v for k, v in cfg.items() if k not in ("devices", "api_key_sets")}))

    def cleanup(self):
        shutil.rmtree(self.tmp, ignore_errors=True)


def mode(path):
    return stat.S_IMODE(os.lstat(path).st_mode)


def test_init_creates_empty_config_and_modes(f):
    r = f.run("init")
    assert r.returncode == 3, r
    assert "setup needed" in r.stdout and "add-token" in r.stdout and "add-user" in r.stdout
    cfg = f.cfg()
    assert cfg["accounts"] == [] and cfg["devices"] == {}
    assert "REPLACE-WITH" not in f.config.read_text()
    assert mode(f.config) == 0o640 and mode(f.etc) == 0o750 and mode(f.tokens) == 0o750
    assert f.run("check").returncode == 3
    # Adoption normalizes modes and keeps content.
    f.config.chmod(0o600)
    f.tokens.chmod(0o700)
    r = f.run("init")
    assert r.returncode == 3 and "adopted" in r.stdout
    assert mode(f.config) == 0o640 and mode(f.tokens) == 0o750
    # Fresh unconfigured install: activate must leave the unit disabled, never loop.
    f.reset_calls()
    r = f.run("activate")
    assert r.returncode == 3 and "setup needed" in r.stdout, r
    assert any(c.startswith("disable --now") for c in f.calls())
    assert not any(c.startswith(("start", "restart", "enable")) for c in f.calls())


def test_invalid_names_do_nothing(f):
    before = f.config.read_bytes()
    for bad in ("two words", "quote'name", "../outside", "a" * 65, "-leading", ""):
        for cmd in (("add-user", bad), ("add-token", bad), ("remove-user", bad), ("remove-token", bad), ("rotate", bad)):
            r = f.run(*cmd, input=TOKEN)
            assert r.returncode == 1, (cmd, r)
            assert not bad or bad not in r.stdout
    assert f.config.read_bytes() == before
    assert list(f.tokens.iterdir()) == []


def test_add_token_and_renewal(f):
    f.set_active(False)
    f.reset_calls()
    r = f.run("add-token", "acct-1", input=TOKEN + "\n")
    assert r.returncode == 3, r  # stored, but no device yet: setup needed, service disabled
    assert TOKEN not in r.stdout + r.stderr
    token_file = f.tokens / "acct-1.token"
    assert token_file.read_text() == TOKEN and mode(token_file) == 0o640
    assert f.cfg()["accounts"] == [{"name": "acct-1", "token_file": "tokens/acct-1.token"}]
    assert not any(c.startswith(("start", "restart", "enable")) for c in f.calls())
    # Bad tokens are refused without touching anything.
    before = token_file.read_bytes()
    for bad in ("", "sk-ant-oat01-", "not-a-token", "sk-ant-oat01-with space", "sk-ant-oat01-ok\nextra line"):
        r = f.run("add-token", "acct-1", input=bad)
        assert r.returncode == 1, (bad, r)
        assert token_file.read_bytes() == before
    # Renewal keeps account settings and replaces only the token.
    cfg = f.cfg()
    cfg["accounts"][0]["disabled"] = True
    cfg["accounts"][0]["priority"] = 5
    f.config.write_text(json.dumps(cfg))
    renewed = TOKEN.replace("0001", "0002")
    r = f.run("add-token", "acct-1", "--no-restart", input=renewed)
    assert r.returncode == 0 and "replaced" in r.stdout, r
    assert token_file.read_text() == renewed
    assert f.cfg()["accounts"][0] == {"name": "acct-1", "token_file": "tokens/acct-1.token", "disabled": True, "priority": 5}
    cfg["accounts"][0].pop("disabled")
    f.config.write_text(json.dumps(cfg))
    # --token-file and the add-account alias.
    source = f.tmp / "second.token"
    source.write_text(TOKEN.replace("0001", "0003") + "\n")
    r = f.run("add-account", "acct-2", "--token-file", str(source), "--no-restart")
    assert r.returncode == 0, r
    assert (f.tokens / "acct-2.token").read_text() == TOKEN.replace("0001", "0003")
    assert [a["name"] for a in f.cfg()["accounts"]] == ["acct-1", "acct-2"]


def test_add_user_activation_and_duplicates(f):
    f.set_active(False)
    f.reset_calls()
    r = f.run("add-user", "alice-laptop")
    assert r.returncode == 0, r
    cfg = f.view()
    assert f.cfg()["devices"] == {}, "devices live in access.json; config.json keeps its copy until --finish"
    key = cfg["devices"]["alice-laptop"]
    assert key.startswith("dev-alice-laptop-") and len(key) == len("dev-alice-laptop-") + 32
    assert f"export CLAUDE_CODE_OAUTH_TOKEN={key}" in r.stdout
    assert "export ANTHROPIC_BASE_URL=" in r.stdout
    assert "is live" in r.stdout
    assert any(c.startswith("enable --now") for c in f.calls())
    # Duplicate: refused, nothing changes, no service action.
    before = f.config.read_bytes(), f.access.read_bytes()
    f.reset_calls()
    r = f.run("add-user", "alice-laptop")
    assert r.returncode == 1 and (f.config.read_bytes(), f.access.read_bytes()) == before, r
    assert "already exists" in r.stderr and f.calls() == []
    # Active service: a second device restarts and is live; alias accepted.
    f.set_active(True)
    f.reset_calls()
    r = f.run("add-device", "bob-desktop")
    assert r.returncode == 0 and "restarted" in r.stdout and "is live" in r.stdout, r
    assert any(c.startswith("restart") for c in f.calls())
    assert set(f.view()["devices"]) == {"alice-laptop", "bob-desktop"}
    assert f.view()["devices"]["alice-laptop"] == key


def test_readiness_needs_enabled_nonempty_token(f):
    cfg = f.cfg()
    saved = json.dumps(cfg)
    for acct in cfg["accounts"]:
        acct["disabled"] = True
    f.config.write_text(json.dumps(cfg))
    r = f.run("check")
    assert r.returncode == 3 and "no enabled account" in r.stdout, r
    f.config.write_text(saved)
    tokens = {a["name"]: (f.tokens / f"{a['name']}.token").read_bytes() for a in cfg["accounts"]}
    (f.tokens / "acct-2.token").write_bytes(b"")
    r = f.run("check")
    assert r.returncode == 0 and "empty" in r.stdout, r  # acct-1 still carries the service
    (f.tokens / "acct-1.token").write_bytes(b"")
    r = f.run("check")
    assert r.returncode == 3, r
    for name, data in tokens.items():
        (f.tokens / f"{name}.token").write_bytes(data)
    assert f.run("check").returncode == 0


def test_inherited_lock_descriptor(f):
    lock = f.prefix / "run/claude-rotate.lock"
    script = (
        "import fcntl, os, subprocess, sys\n"
        f"fd = os.open({str(lock)!r}, os.O_RDWR | os.O_CREAT, 0o600)\n"
        "fcntl.flock(fd, fcntl.LOCK_EX)\n"
        "env = dict(os.environ, CLAUDE_ROTATE_LOCK_FD=str(fd))\n"
        f"r = subprocess.run([sys.executable, '-I', {str(ADMIN)!r}, 'check'], env=env, pass_fds=[fd], timeout=20)\n"
        "sys.exit(r.returncode)\n")
    r = subprocess.run([sys.executable, "-c", script], env=f.env, text=True, capture_output=True, timeout=60)
    assert r.returncode == 0, r  # no deadlock: the child reused the parent's held lock
    # A descriptor for another file, or for a lock held by a third party, is refused.
    other = f.tmp / "other.lock"
    other.write_text("")
    script = (
        "import fcntl, os, subprocess, sys\n"
        f"fd = os.open({str(other)!r}, os.O_RDWR)\n"
        "env = dict(os.environ, CLAUDE_ROTATE_LOCK_FD=str(fd))\n"
        f"r = subprocess.run([sys.executable, '-I', {str(ADMIN)!r}, 'add-user', 'nope'], env=env, pass_fds=[fd], timeout=20, capture_output=True, text=True)\n"
        "print(r.stderr); sys.exit(r.returncode)\n")
    r = subprocess.run([sys.executable, "-c", script], env=f.env, text=True, capture_output=True, timeout=60)
    assert r.returncode == 1 and "is not" in r.stdout, r
    assert "nope" not in f.view()["devices"]


def test_restart_failure_is_reported(f):
    (f.fake / "fail-start").write_text("")
    try:
        f.set_active(True)
        r = f.run("add-user", "carol-phone")
        assert r.returncode == 2, r
        assert "NOT live" in r.stdout and "FAILED" in r.stdout and "journalctl" in r.stdout
        assert "is live" not in r.stdout
        assert "carol-phone" in f.view()["devices"]  # stored, honestly reported as not live
    finally:
        (f.fake / "fail-start").unlink()
    r = f.run("remove-user", "carol-phone", "--no-restart")
    assert r.returncode == 0 and "NOT live until" in r.stdout
    # A missing unit cannot be live either.
    unit = f.prefix / "etc/systemd/system/claude-rotate.service"
    unit.rename(unit.with_suffix(".bak"))
    try:
        r = f.run("add-user", "dave-tablet")
        assert r.returncode == 2 and "unit is not installed" in r.stdout, r
    finally:
        unit.with_suffix(".bak").rename(unit)
    f.run("remove-user", "dave-tablet", "--no-restart")


def test_concurrent_add_users_are_serialized(f):
    f.set_active(True)
    names = [f"worker-{i}" for i in range(8)]
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda n: f.run("add-user", n, "--no-restart"), names))
    assert all(r.returncode == 0 for r in results), [r.stderr for r in results]
    devices = f.view()["devices"]
    assert all(n in devices for n in names)
    assert len(set(devices.values())) == len(devices)
    for n in names:
        assert f.run("remove-user", n, "--no-restart").returncode == 0
    assert not any(n in f.view()["devices"] for n in names)


def test_status_has_no_secrets(f):
    f.set_active(False)
    r = f.run("status", "--json")
    assert r.returncode == 0, r
    report = json.loads(r.stdout)
    text = r.stdout
    assert TOKEN not in text and TOKEN.replace("0001", "0002") not in text
    for key in f.view()["devices"].values():
        assert key not in text
        assert key[-4:] in text
    assert report["ready"] is True
    acct = report["accounts"][0]
    assert acct["token_file_present"] is True and "valid" not in json.dumps(acct)
    assert report["active_account"] == "acct-1"
    human = f.run("status")
    assert human.returncode == 0 and "token file present" in human.stdout and TOKEN not in human.stdout
    assert "token validity is only visible through real upstream traffic" in human.stdout


def test_status_reports_last_start_error(f):
    f.state_dir.mkdir(parents=True, exist_ok=True)
    marker = f.state_dir / "startup_error.json"
    error = {"at": time.time(), "message": "max_request_bytes must be an integer"}
    marker.write_text(json.dumps(error))
    try:
        status = f.run("status")
        assert "last start error" in status.stdout and error["message"] in status.stdout
        assert json.loads(f.run("status", "--json").stdout)["last_start_error"] == error
    finally:
        marker.unlink()


def test_status_provider_billing(f):
    f.set_active(False)
    original = f.config.read_bytes()
    cfg = f.cfg()
    cfg["plans"] = {"chatgpt-prolite": {"price": 50}}
    cfg["providers"] = {"openai": {"kind": "openai-siwc",
                                  "billing": [{"from": "2026-11-01", "plan": "chatgpt-prolite"}]}}
    try:
        f.config.write_text(json.dumps(cfg))
        r = f.run("status", "--json")
        assert r.returncode == 0, r
        assert json.loads(r.stdout)["provider_billing"] == {"openai": {"plan": "chatgpt-prolite", "price": 50}}
        human = f.run("status")
        assert human.returncode == 0 and "provider openai: configured plan chatgpt-prolite, $50/mo" in human.stdout
    finally:
        f.config.write_bytes(original)


def test_status_live_query_uses_header(f):
    seen = {}
    now = round(time.time())
    reset = now + 3600
    active = {"default": "acct-1", "fable": "acct-2"}
    claims = {"5h": {"utilization": 0.75, "reset": now - 60, "seen_at": now - 900},
              "7d": {"utilization": 0.42, "status": "allowed", "reset": reset, "seen_at": now - 600},
              "7d_oi": {"utilization": 1, "status": "rejected", "reset": reset, "seen_at": now - 720},
              "learned": {"utilization": 0.8, "reset": now - 60, "seen_at": now - 3600}}
    live_claims = {
        "5h": claims["5h"] | {"families": ["default", "fable"], "freshness": "awaiting_reading", "threshold": 0.8},
        "7d": claims["7d"] | {"families": ["default", "fable"], "freshness": "current",
                              "threshold": 0.98, "effective_utilization": 0.42},
        "7d_oi": claims["7d_oi"] | {"families": ["fable"], "freshness": "current", "threshold": 0.98,
                                    "effective_utilization": 1, "block_reason": "rejected", "blocked_until": reset,
                                    "unrelated": TOKEN},
        "learned": claims["learned"] | {"families": ["default"], "freshness": "awaiting_reading"},
    }
    available = {"default": True, "fable": False}
    cfg = f.view()
    device = next(iter(cfg["devices"]))
    pin = {"account": "acct-2", "mode": "strict"}
    original_config, original_access = f.config.read_bytes(), f.access.read_bytes()
    original_state = f.state.read_bytes() if f.state.exists() else None
    live_payload = {"active_account": active["default"], "active_by_family": active,
                    "storage_errors": {"state_write": {"count": 3, "last_failure": now - 60}},
                    "runway": {"anthropic": {"default": {"minutes_left": 240, "next_reset": now + 3600, "claim": "7d",
                                                         "devices": {"laptop": 0.75, "ci": 0.25}},
                                             "fable": {"minutes_left": None, "note": "no quota readings yet"}},
                               "chatgpt": {"codex": {"minutes_left": 300, "next_reset": now + 3600,
                                                     "relieved": True}}},
                    "accounts": {"acct-1": {"claims": live_claims, "eligible_by_family": available, "last_seen": now}},
                    "device_pins": {device: {"account_pin": None, "source": "runtime"}}}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            seen["path"] = self.path
            seen["auth"] = self.headers.get("Authorization")
            body = json.dumps(live_payload).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        cfg["port"] = server.server_address[1]
        cfg["devices"][device] = {"key": cfg["devices"][device], "account_pin": pin}
        f.write_view(cfg)
        write_state(f, {"active_account": "acct-1", "routes": {f: {"active_account": a} for f, a in active.items()},
                        "accounts": {"acct-1": {"claims": claims, "learned_claims": {"default": ["learned"]},
                                                "last_seen": now}}, "events": []})
        f.set_active(False)
        offline = f.run("status")
        f.set_active(True)
        r = f.run("status", "--json")
        assert r.returncode == 0, r
        report = json.loads(r.stdout)
        assert seen["path"] == "/rotate/status" and seen["auth"].startswith("Bearer dev-")
        assert report["active_by_family"] == report["live"]["active_by_family"] == active
        assert report["live"]["active_account"] == report["active_account"] == active["default"]
        disk, live = report["accounts"][0], report["live"]["accounts"]["acct-1"]
        assert disk["claims"] == live["claims"]
        assert disk["eligible_by_family"] == live["eligible_by_family"] == available
        assert disk["claims"]["5h"]["freshness"] == "awaiting_reading" and TOKEN not in r.stdout
        assert report["device_pins"][device] == {"account_pin": pin, "source": "config"}
        assert report["live"]["device_pins"][device] == {"account_pin": None, "source": "runtime"}
        assert report["live"]["storage_errors"] == {"state_write": {"count": 3, "last_failure": now - 60}}
        human = f.run("status")
        assert seen["auth"][7:] not in human.stdout
        assert report["live"]["runway"]["anthropic"]["default"]["minutes_left"] == 240
        reset_text = time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(now + 3600))
        assert (f"runway anthropic/default (7d): 240 min left at the 30-minute rate, next reset {reset_text}; "
                "devices laptop 75%, ci 25%") in human.stdout, human.stdout
        assert "runway anthropic/fable: no quota readings yet" in human.stdout
        assert (f"runway chatgpt/codex: 300 min left at the 30-minute rate, relieved by reset at {reset_text}"
                in human.stdout), human.stdout
        assert f"storage errors: state_write 3 failures, last {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(now - 60))}" in human.stdout, \
            human.stdout
        for text in (human.stdout, offline.stdout):
            assert "default acct-1, fable acct-2" in text
            assert "    7d: 42% used, resets in 60 min" in text
            assert "    Fable 7d: 100% used, rejected, resets in 60 min, seen 12 min ago" in text
            assert all(word not in text for word in ("5h:", "learned:", "allowed", "default/fable", "seen 10 min ago"))
        assert "acct-2, strict (config)" in offline.stdout
        assert "auto until restart (runtime)" in human.stdout

        live_claims["7d_oi"].update(reset=now-60, freshness="awaiting_reading",
                                     effective_utilization=None, blocked_until=now+300)
        human = f.run("status")
        assert human.returncode == 0 and "Fable 7d: rejected, recheck in " in human.stdout, human
        assert "Fable 7d: 100%" not in human.stdout

        # Partial readings and malformed optional fields are diagnostic data.
        del live_claims["7d"]["families"]
        live_claims["learned"].update(families=7, effective_utilization="???", status=False, freshness=None)
        human = f.run("status")
        assert human.returncode == 0 and "    7d: 42% used, resets in " in human.stdout, human
        assert "learned:" not in human.stdout

        # 8249184 has one route and legacy utilization and reset fields.
        live_payload = {"active_account": "acct-2", "pinned": None, "switch_threshold": 0.8,
                        "switch_threshold_7d": 0.98, "strategy": "consume-first", "hold_max_s": 0,
                        "accounts": {"acct-1": {"effective_util_5h": 0.0, "effective_util_7d": 0.64,
                                                "util_7d": 0.64, "reset_7d": reset, "last_seen": now,
                                                "priority": 100, "disabled": False}},
                        "recent_events": [], "storage_errors": {}, "weekly": {}, "providers": {}}
        human = f.run("status")
        assert human.returncode == 0 and "default acct-2, fable acct-2" in human.stdout, human
        assert "    7d: 64% used" in human.stdout and "Fable 7d:" not in human.stdout
        assert "5h:" not in human.stdout and "acct-2, strict (configured, inactive on running version)" in human.stdout
        r = f.run("status", "--json")
        assert r.returncode == 0, r
        report = json.loads(r.stdout)
        assert set(report["live"]["accounts"]["acct-1"]["claims"]) == {"7d"}
        assert report["device_pins"][device] == {"account_pin": pin, "source": "config"}
        assert "device_pins" not in report["live"]

        auth = {"auth_failed": True, "auth_failures": 3, "auth_failed_since": now - 120}
        live_payload["accounts"]["acct-1"].update(auth, eligible_by_family=dict.fromkeys(active, False))
        stored = json.loads(f.state.read_text())
        stored["accounts"]["acct-1"].update(auth)
        write_state(f, stored)
        human = f.run("status")
        assert "Token rejected since " in human.stdout and "3 consecutive upstream 401s" in human.stdout
        f.set_active(False)
        offline = f.run("status")
        assert "Token rejected since " in offline.stdout and "3 consecutive upstream 401s" in offline.stdout
        report = json.loads(f.run("status", "--json").stdout)
        assert not any(report["accounts"][0]["eligible_by_family"].values())
        assert report["active_by_family"] == {"default": None, "fable": "acct-2"}
    finally:
        server.shutdown()
        server.server_close()
        f.set_active(False)
        f.config.write_bytes(original_config)
        f.access.write_bytes(original_access)
        if original_state is None:
            f.state.unlink(missing_ok=True)
        else:
            f.state.write_bytes(original_state)


def test_status_reports_malformed_config_pin(f):
    original_config, original_access = f.config.read_bytes(), f.access.read_bytes()
    cfg = f.view()
    device = next(iter(cfg["devices"]))
    key = cfg["devices"][device]
    cfg["devices"][device] = {"key": key, "account_pin": {"account": "acct-2"}}
    f.set_active(False)
    try:
        f.write_view(cfg)
        human = f.run("status")
        problem = f"device '{device}': account_pin needs a configured account, mode strict or fallback"
        assert human.returncode == 0 and "setup needed" in human.stdout and problem in human.stdout, human
        assert "invalid config pin" in human.stdout and key not in human.stdout
        r = f.run("status", "--json")
        assert r.returncode == 0, r
        report = json.loads(r.stdout)
        assert not report["ready"] and any(p.startswith(problem) for p in report["problems"])
        assert report["device_pins"][device] == {"account_pin": None, "source": "config"}
        assert key not in r.stdout
    finally:
        f.config.write_bytes(original_config)
        f.access.write_bytes(original_access)


def write_state(f, state):
    f.state_dir.mkdir(parents=True, exist_ok=True)
    f.state.write_text(json.dumps(state))


def test_ratelimits_live_offline_and_rotated(f):
    original_config = f.config.read_bytes()
    original_state = f.state.read_bytes() if f.state.exists() else None
    paths = []
    now = round(time.time())
    table = {"acct-1": {"claude-fable-5": {"time": now, "status": 429, "path": "/v1/messages",
                                          "headers": {"unified-7d_oi-utilization": "1"}}}}
    advertised = True

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            assert self.headers.get("Authorization", "").startswith("Bearer dev-")
            paths.append(self.path)
            if self.path == "/rotate/status":
                payload = {"active_account": "acct-1"}
                if advertised:
                    payload["ratelimits_available"] = True
            else:
                assert advertised and self.path == "/rotate/ratelimits"
                payload = {"latest_ratelimits": table}
            body = json.dumps(payload).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    audit = f.prefix / "var/log/claude-rotate/audit.jsonl"
    audit.parent.mkdir(parents=True)

    def record(*labels, **extra):
        return json.dumps({"ts": "2026-11-27T10:00:00+0100", "device": "laptop", "model": "claude-fable-5",
                           "rate_limits": [{"account": "acct-1", "verdict": "burst", "retry_after": "30",
                                            "headers": {"fable": "spent"},
                                            "error": {"message": label, "type": "rate_limit_error"}}
                                           for label in labels], **extra}) + "\n"

    try:
        cfg = f.cfg()
        cfg["port"] = server.server_address[1]
        f.config.write_text(json.dumps(cfg))
        f.state_dir.mkdir(parents=True, exist_ok=True)
        snapshot = f.state_dir / "ratelimit_headers.json"
        snapshot.write_text(json.dumps({"acct-1": {"claude-opus-5":
                            {"time": now, "status": 200, "path": "/v1/messages",
                             "headers": {"unified-status": "allowed"}}}}))
        audit.with_suffix(".jsonl.2").write_text(record("oldest", "old", "older"))
        audit.with_suffix(".jsonl.1").write_text(record("rotated", padding="x" * 80_000))
        audit.write_text(record("retry", "returned") + '{"status":429}\n{truncated\n')
        os.link(audit.with_suffix(".jsonl.2"), audit.with_suffix(".jsonl.3"))
        f.set_active(True)
        result = f.run("ratelimits", "--json")
        assert result.returncode == 0, result
        report = json.loads(result.stdout)
        assert report["source"] == "live" and report["latest_ratelimits"] == table
        assert paths == ["/rotate/status", "/rotate/ratelimits"]
        entries = report["rate_limits"]
        assert [e["error"]["message"] for e in entries] == ["returned", "retry", "rotated", "older", "old"]
        assert entries[0] == {"time": "2026-11-27T10:00:00+0100", "device": "laptop", "model": "claude-fable-5",
                              "account": "acct-1", "verdict": "burst", "retry_after": "30",
                              "headers": {"fable": "spent"},
                              "error": {"type": "rate_limit_error", "message": "returned"}}
        human = f.run("ratelimits", "--last", "1")
        assert human.returncode == 0 and "acct-1 / claude-fable-5" in human.stdout
        assert "HTTP 429  /v1/messages" in human.stdout and "Retry-After 30" in human.stdout
        assert "message: returned" in human.stdout and "message: retry" not in human.stdout

        advertised = False
        paths.clear()
        old = f.run("ratelimits", "--json", "--last", "1")
        assert old.returncode == 0, old
        report = json.loads(old.stdout)
        assert report["source"] == "unavailable" and "does not report" in report["detail"]
        assert not report["latest_ratelimits"] and report["rate_limits"] == entries[:1]
        assert paths == ["/rotate/status"]  # Never send the newer path to an older gateway.

        f.set_active(False)
        offline = f.run("ratelimits", "--json", "--last", "3")
        assert offline.returncode == 0, offline
        report = json.loads(offline.stdout)
        assert report["source"] == "ratelimit_headers.json" and "up to a minute old" in report["detail"]
        assert list(report["latest_ratelimits"]["acct-1"]) == ["claude-opus-5"]
        assert report["rate_limits"] == entries[:3]
        rotated = f.run("ratelimits", "--json", "--last", "100")
        assert rotated.returncode == 0, rotated
        assert len(json.loads(rotated.stdout)["rate_limits"]) == 6

        def timed_record(label, at):
            row = json.loads(record(label))
            row["rate_limits"][0]["at"] = at
            return json.dumps(row) + "\n"

        newer_at = 1_800_000_000.125
        audit.with_suffix(".jsonl.1").write_text(timed_record("newer answer", newer_at))
        audit.write_text(timed_record("earlier answer that finished later", newer_at - 600))
        reordered = f.run("ratelimits", "--json", "--last", "1")
        assert reordered.returncode == 0, reordered
        entry = json.loads(reordered.stdout)["rate_limits"][0]
        assert entry["error"]["message"] == "newer answer"
        assert datetime.fromisoformat(entry["time"]).timestamp() == newer_at

        with audit.open("wb") as stream:
            stream.truncate(33 * 1024 * 1024)
        limited = f.run("ratelimits", "--json", "--last", "1")
        assert limited.returncode == 0, limited
        report = json.loads(limited.stdout)
        assert report["audit_limited"] and not report["rate_limits"]

        for path in audit.parent.glob("audit.jsonl*"):
            path.unlink()
        audit.write_text(record("valid but oversized", padding="x" * (1024 * 1024)) * 2)
        skipped = f.run("ratelimits", "--json")
        assert skipped.returncode == 0, skipped
        report = json.loads(skipped.stdout)
        assert report["audit_skipped_lines"] == 2 and not report["rate_limits"]
        human = f.run("ratelimits")
        assert "Skipped 2 oversized audit line(s)" in human.stdout and "No 429s found in scanned lines" in human.stdout
        audit.unlink()
        empty = f.run("ratelimits")
        assert empty.returncode == 0 and "No 429s found" in empty.stdout and "(ratelimit_headers.json)" in empty.stdout

        def assert_unreadable():
            result = f.run("ratelimits", "--json")
            assert result.returncode == 0, result
            report = json.loads(result.stdout)
            assert report["source"] == "unavailable" and "unreadable" in report["detail"]
            assert not report["latest_ratelimits"]

        with snapshot.open("wb") as stream:
            stream.write(b" " * (8 * 1024 * 1024))
            stream.write(json.dumps(table).encode())
        assert_unreadable()
        snapshot.unlink()
        os.mkfifo(snapshot)
        assert_unreadable()
        snapshot.unlink()
    finally:
        server.shutdown()
        server.server_close()
        f.set_active(False)
        f.config.write_bytes(original_config)
        if original_state is None:
            f.state.unlink(missing_ok=True)
        else:
            f.state.write_bytes(original_state)


def test_rotate_rejections_do_not_mutate(f):
    cfg = f.cfg()
    cfg["accounts"] = [{"name": "acct-1", "token_file": "tokens/acct-1.token"},
                       {"name": "acct-2", "token_file": "tokens/acct-2.token"},
                       {"name": "acct-3", "token_file": "tokens/acct-3.token", "disabled": True},
                       {"name": "acct-4", "token_file": "tokens/acct-4.token"}]
    f.config.write_text(json.dumps(cfg))
    (f.tokens / "acct-4.token").unlink(missing_ok=True)
    write_state(f, {"active_account": "acct-1", "accounts": {"acct-2": {"util_5h": 0.95, "reset_5h": time.time() + 3600}},
                    "events": [], "custom": "keep"})
    before_state, before_cfg = f.state.read_bytes(), f.config.read_bytes()
    f.set_active(True)
    f.reset_calls()
    for target, reason in (("nonexistent", "not in the configuration"), ("acct-3", "disabled"),
                           ("acct-4", "missing"), ("acct-2", "5h window")):
        r = f.run("rotate", target)
        assert r.returncode == 1 and reason in r.stderr, (target, r)
    r = f.run("rotate")  # every other account is ineligible
    assert r.returncode == 1 and "no other eligible" in r.stderr, r
    r = f.run("rotate", "acct-1")
    assert r.returncode == 1 and "already active for every eligible family" in r.stderr
    assert f.state.read_bytes() == before_state and f.config.read_bytes() == before_cfg
    assert f.calls() == []  # never stopped the service for a refusal


def test_rotate_refuses_split_route_noop(f):
    reset = time.time() + 3600
    write_state(f, {"active_account": "acct-1", "routes": {
        "default": {"active_account": "acct-1"}, "fable": {"active_account": "acct-2"}},
        "accounts": {"acct-1": {"claims": {"7d_oi": {"utilization": 1, "reset": reset}}},
                     "acct-2": {"blocks_by_family": {"default": {"until": reset, "reason": "rejected"}}}},
        "events": []})
    before = f.state.read_bytes()
    f.set_active(True)
    f.reset_calls()
    for args in (("acct-2",), ()):
        r = f.run("rotate", *args)
        assert r.returncode == 1 and "acct-2" in r.stderr and "already active for every eligible family" in r.stderr
    assert f.state.read_bytes() == before and f.calls() == []


def test_rotate_switches_after_stop_and_preserves_state(f):
    hook = f.fake / "on-stop"
    hook.write_text("#!/bin/sh\n" + f"{sys.executable} - <<'EOF'\n"
                    "import json\n"
                    f"p = {str(f.state)!r}\n"
                    "s = json.load(open(p))\n"
                    "s['accounts']['acct-1'] = {'util_5h': 0.42, 'last_seen': 1.0}\n"
                    "s['drained'] = True\n"
                    "json.dump(s, open(p, 'w'))\nEOF\n")
    hook.chmod(0o700)
    write_state(f, {"active_account": "acct-1", "accounts": {"acct-2": {"util_5h": 0.1}}, "events": [], "custom": "keep"})
    f.set_active(True)
    f.reset_calls()
    r = f.run("rotate")
    assert r.returncode == 0, r
    assert "active account is now 'acct-2'" in r.stdout and "cooldown" in r.stdout
    calls = f.calls()
    assert calls.index("stop claude-rotate.service") < calls.index("start claude-rotate.service")
    state = json.loads(f.state.read_text())
    assert state["active_account"] == "acct-2" and state["custom"] == "keep"
    assert state["drained"] is True and state["accounts"]["acct-1"]["util_5h"] == 0.42  # written during stop, kept
    assert state["accounts"]["acct-2"] == {"util_5h": 0.1}
    assert abs(state["last_switch_ts"] - time.time()) < 60
    assert state["routes"] == {family: {"active_account": "acct-2", "last_switch_ts": state["last_switch_ts"],
                                       "manual_account": None} for family in ("default", "fable")}
    assert state["events"][-1]["reason"] == "manual" and state["events"][-1]["to"] == "acct-2"
    assert mode(f.state) == 0o600
    hook.unlink()
    # Explicit target and wrap-around while stopped: no systemctl start/stop.
    f.set_active(False)
    f.reset_calls()
    r = f.run("rotate", "acct-1")
    assert r.returncode == 0 and "applies at the next start" in r.stdout, r
    assert json.loads(f.state.read_text())["active_account"] == "acct-1"
    assert not any(c.startswith(("stop", "start")) for c in f.calls())
    # Start failure after the switch is reported with the previous account.
    f.set_active(True)
    (f.fake / "fail-start").write_text("")
    try:
        r = f.run("rotate", "acct-2")
        assert r.returncode == 2 and "FAILED" in r.stdout and "'acct-1'" in r.stdout and "journalctl" in r.stdout, r
        assert json.loads(f.state.read_text())["active_account"] == "acct-2"
    finally:
        (f.fake / "fail-start").unlink()
    # Stop failure: nothing changes.
    (f.fake / "fail-stop").write_text("")
    try:
        f.set_active(True)
        before = f.state.read_bytes()
        r = f.run("rotate", "acct-1")
        assert r.returncode == 1 and "stopped state" in r.stderr and f.state.read_bytes() == before, r
    finally:
        (f.fake / "fail-stop").unlink()
    # A unit that is activating (auto-restart) is stopped before the file is written.
    (f.fake / "active").write_text("activating")
    f.reset_calls()
    r = f.run("rotate", "acct-1")
    assert r.returncode == 0, r
    calls = f.calls()
    assert calls.index("stop claude-rotate.service") < calls.index("start claude-rotate.service")
    assert json.loads(f.state.read_text())["active_account"] == "acct-1"
    # Eligibility is re-checked against the drained state; the service is started again.
    hook = f.fake / "on-stop"
    hook.write_text("#!/bin/sh\n" + f"{sys.executable} - <<'EOF'\n"
                    "import json, time\n"
                    f"p = {str(f.state)!r}\n"
                    "s = json.load(open(p))\n"
                    "s['accounts']['acct-2'] = {'util_5h': 0.99, 'reset_5h': time.time() + 3600}\n"
                    "json.dump(s, open(p, 'w'))\nEOF\n")
    hook.chmod(0o700)
    f.set_active(True)
    f.reset_calls()
    r = f.run("rotate", "acct-2")
    assert r.returncode == 1 and "no longer eligible" in r.stderr and "service started again" in r.stderr, r
    assert json.loads(f.state.read_text())["active_account"] == "acct-1"
    assert "start claude-rotate.service" in f.calls()
    hook.unlink()
    # The drained state can exclude the target for just one family.
    state = json.loads(f.state.read_text())
    state["accounts"]["acct-2"] = {"util_5h": 0.1}
    write_state(f, state)
    hook.write_text("#!/bin/sh\n" + f"{sys.executable} - <<'EOF'\n"
                    "import json, time\n"
                    f"p = {str(f.state)!r}\n"
                    "s = json.load(open(p))\n"
                    "s['accounts']['acct-2'] = {'claims': {'7d_oi': {'utilization': 1, 'reset': time.time() + 3600}}}\n"
                    "json.dump(s, open(p, 'w'))\nEOF\n")
    hook.chmod(0o700)
    r = f.run("rotate", "acct-2")
    assert r.returncode == 0, r
    state = json.loads(f.state.read_text())
    assert state["active_account"] == state["routes"]["default"]["active_account"] == "acct-2"
    assert state["routes"]["fable"]["active_account"] == "acct-1"
    hook.unlink()
    # No state file yet: the default shape is created.
    f.state.unlink()
    f.set_active(False)
    r = f.run("rotate", "acct-2")
    assert r.returncode == 0, r
    assert json.loads(f.state.read_text())["accounts"].keys() >= {"acct-1", "acct-2"}


def test_remove_token_and_setup_needed(f):
    cfg = f.cfg()
    cfg["accounts"] = [a for a in cfg["accounts"] if a["name"] in ("acct-1", "acct-2")]
    f.config.write_text(json.dumps(cfg))
    # A symlinked token file is never deleted.
    outside = f.tmp / "outside.token"
    outside.write_text("keep")
    link = f.tokens / "acct-2.token"
    link.unlink()
    link.symlink_to(outside)
    r = f.run("remove-token", "acct-2", "--no-restart")
    assert r.returncode == 0 and "left in place" in r.stdout, r
    assert outside.exists() and link.is_symlink()
    link.unlink()
    assert [a["name"] for a in f.cfg()["accounts"]] == ["acct-1"]
    r = f.run("remove-token", "acct-2")
    assert r.returncode == 1 and "does not exist" in r.stderr
    # Removing the last account: service stopped and disabled, setup needed, exit 3.
    f.set_active(True)
    f.reset_calls()
    r = f.run("remove-account", "acct-1")
    assert r.returncode == 3 and "setup needed" in r.stdout and "stopped and disabled" in r.stdout, r
    assert not (f.tokens / "acct-1.token").exists() and f.cfg()["accounts"] == []
    assert any(c.startswith("disable --now") for c in f.calls())
    r = f.run("remove-user", "nobody")
    assert r.returncode == 1 and "does not exist" in r.stderr


def test_set_url_and_symlinked_config(f):
    for bad in ("ftp://x", "host.example", "https://", "https://h ost"):
        assert f.run("set-url", bad).returncode == 1, bad
    r = f.run("set-url", "https://proxy.tail1234.ts.net/")
    assert r.returncode == 0 and f.cfg()["public_url"] == "https://proxy.tail1234.ts.net"
    r = f.run("add-user", "eve-laptop", "--no-restart")
    assert "export ANTHROPIC_BASE_URL=https://proxy.tail1234.ts.net" in r.stdout
    assert "/rotate/panel?key=" in r.stdout
    real = f.config.read_bytes()
    f.config.unlink()
    (f.tmp / "elsewhere.json").write_bytes(real)
    f.config.symlink_to(f.tmp / "elsewhere.json")
    try:
        r = f.run("add-user", "mallory")
        assert r.returncode == 1 and "symbolic link" in r.stderr, r
        assert "mallory" not in (f.tmp / "elsewhere.json").read_text()
    finally:
        f.config.unlink()
        f.config.write_bytes(real)


def test_api_key_admin(f):
    assert f.run("add-token", "paid-test-sub", input=TOKEN).returncode == 0
    assert f.run("add-user", "paid-test-device").returncode == 0
    secret = "fake-paid-secret-test"
    before = f.view()["devices"]["paid-test-device"]
    f.reset_calls()
    add = f.run("add-api-key", "paid", "first", "--provider", "anthropic", input=secret)
    assert add.returncode == 0, add
    assert "restart claude-rotate.service" in f.calls()
    path = f.api_keys / "api-key.first.token"
    assert path.read_text().strip() == secret and mode(path) == 0o600
    assert secret not in add.stdout + add.stderr + f.config.read_text() + f.access.read_text()
    key_owner = path.stat().st_uid
    f.reset_calls()
    assert f.run("init").returncode == 0
    assert path.stat().st_uid == key_owner and mode(path) == 0o600
    assert f.run("activate").returncode == 0
    assert "restart claude-rotate.service" in f.calls() and not any("disable --now" in c for c in f.calls())
    startup = subprocess.run([sys.executable, "-c", "import rotator"], cwd=ROOT, capture_output=True,
                             env=f.env | {"CLAUDE_ROTATE_CONFIG": str(f.config),
                                          "CLAUDE_ROTATE_STATE": str(f.state),
                                          "CLAUDE_ROTATE_AUDIT": str(f.tmp / "audit.jsonl")}, timeout=15)
    assert startup.returncode == 0, startup.stderr
    path.chmod(0o640)
    f.reset_calls()
    result = f.run("activate")
    assert result.returncode == 0 and "warning: API key 'first'" in result.stdout
    assert not any("disable --now" in c for c in f.calls())
    path.chmod(0o600)
    account = f.tokens / "paid-test-sub.token"
    saved = account.read_bytes()
    account.unlink()
    account.hardlink_to(path)
    f.reset_calls()
    result = f.run("activate")
    assert result.returncode == 0 and "API key 'first' shares a credential file" in result.stdout, result
    assert "restart claude-rotate.service" in f.calls() and not any("disable --now" in c for c in f.calls())
    result = f.run("add-api-key", "paid", "extra", input=secret + "-extra")
    assert result.returncode == 0 and "API key 'first' shares a credential file" in result.stdout, result
    assert f.run("remove-api-key", "paid", "extra").returncode == 0
    # Removing a shared key unlinks only its name; the account's token stays.
    result = f.run("remove-api-key", "paid", "first")
    assert result.returncode == 0, result
    assert not path.exists() and "paid" not in f.view().get("api_key_sets", {}) and account.read_text() == secret
    assert f.run("add-api-key", "paid", "first", "--provider", "anthropic", input=secret).returncode == 0
    account.unlink()
    account.write_bytes(saved)
    account.chmod(0o640)
    script = """
import runpy, sys
readiness = runpy.run_path(sys.argv[1])["readiness"]
uid, gid = readiness.__globals__["service_ids"]()
readiness.__globals__["service_ids"] = lambda: (uid + 1, gid)
print(readiness(readiness.__globals__["load_config"]())[2])
"""
    result = subprocess.run([sys.executable, "-c", script, str(ADMIN)], env=f.env, text=True,
                            capture_output=True, timeout=15)
    assert result.returncode == 0 and "API key 'first' token file is not owned by the service" in result.stdout, result
    assert f.run("add-api-key", "paid", "second", input=secret + "-second").returncode == 0
    assert f.view()["api_key_sets"]["paid"]["keys"] == ["first", "second"]
    assert f.run("pin-api-key-set", "paid-test-device", "paid").returncode == 0
    entry = f.view()["devices"]["paid-test-device"]
    assert entry["key"] == before and entry["api_key_pins"] == {"anthropic": "paid"}
    assert f.run("pin-device", "paid-test-device", "paid-test-sub", "--mode", "strict").returncode == 1
    assert f.run("remove-api-key", "paid", "first").returncode == 0 and not path.exists()
    assert f.run("remove-api-key", "paid", "second").returncode == 1
    assert (f.api_keys / "api-key.second.token").exists()
    assert f.run("unpin-api-key-set", "paid-test-device", "anthropic").returncode == 0
    assert f.view()["devices"]["paid-test-device"] == before
    assert f.run("remove-api-key", "paid", "second").returncode == 0
    assert not (f.api_keys / "api-key.second.token").exists()
    assert "paid" not in f.view().get("api_key_sets", {})
    assert f.run("add-api-key", "router", "route", "--provider", "openrouter", "--upstream",
                 "https://openrouter.ai/api", input=secret).returncode == 0
    assert f.run("pin-api-key-set", "paid-test-device", "router").returncode == 1
    assert f.run("grant", "paid-test-device", "openrouter").returncode == 0
    assert f.run("pin-api-key-set", "paid-test-device", "router").returncode == 0
    pinned = f.view()["devices"]["paid-test-device"]
    result = f.run("revoke", "paid-test-device", "openrouter")
    assert result.returncode == 1 and "unpin" in result.stderr
    assert f.view()["devices"]["paid-test-device"] == pinned
    assert f.run("unpin-api-key-set", "paid-test-device", "openrouter").returncode == 0
    assert f.run("revoke", "paid-test-device", "openrouter").returncode == 0
    assert f.view()["devices"]["paid-test-device"] == before
    assert f.run("remove-api-key", "router", "route").returncode == 0


def test_key_write_recovery(f):
    """A failure between the key file and access.json leaves a state a rerun repairs."""
    script = """
import runpy, sys
from unittest.mock import patch

main = runpy.run_path(sys.argv[1])["main"]
failure = PermissionError("injected API key update failure")
original = main.__globals__["install_credential_file"]
def install(name, *args, **kwargs):
    if name == "access.json":
        raise failure
    return original(name, *args, **kwargs)
with patch.dict(main.__globals__, install_credential_file=install):
    sys.exit(main(sys.argv[2:]))
"""
    def fail(*args, input=None):
        return subprocess.run([sys.executable, "-c", script, str(ADMIN), *args],
                              env=f.env, input=input, text=True, capture_output=True, timeout=15)

    add = ("add-api-key", "recover", "recover", "--provider", "anthropic")
    remove = ("remove-api-key", "recover", "recover")
    path = f.api_keys / "api-key.recover.token"
    secret = "fake-recovery-test-secret"
    result = fail(*add, input=secret)
    assert result.returncode == 1 and "injected" in result.stderr
    assert path.is_file() and "recover" not in f.view()["api_key_sets"]
    assert f.run(*add, input=secret).returncode == 0
    result = fail(*remove)
    assert result.returncode == 1 and "injected" in result.stderr
    assert not path.exists() and "recover" in f.view()["api_key_sets"]
    assert f.run(*remove).returncode == 0 and "recover" not in f.view()["api_key_sets"]
    f.reset_calls()
    for args in (remove, ("remove-api-key", "unknown-set", "never-added")):
        result = f.run(*args)
        assert result.returncode == 1 and "no such API key in this set" in result.stderr, result
    assert not any("restart" in c for c in f.calls())


def test_set_panel_pin(f):
    before = f.config.read_bytes()
    for entry, message in (("12345\n12345\n", "at least 6 digits"), ("246810\n246811\n", "differ")):
        r = f.run("set-panel-pin", "--no-restart", input=entry)
        assert r.returncode == 1 and message in r.stderr, r
        assert f.config.read_bytes() == before
    r = f.run("set-panel-pin", "--no-restart", input="246810\n246810\n")
    assert r.returncode == 0, r
    assert "NOT live until" in r.stdout and "246810" not in r.stdout + r.stderr
    scheme, iterations, salt, digest = f.cfg()["panel_pin_hash"].split("$")
    import base64, hashlib
    assert scheme == "pbkdf2_sha256" and int(iterations) >= 600_000
    assert hashlib.pbkdf2_hmac("sha256", b"246810", base64.b64decode(salt), int(iterations)) == base64.b64decode(digest)
    assert mode(f.config) == 0o640


class FakeGateway:
    """Answers the admin's loopback calls the way the gateway would."""

    def __init__(self, resets):
        self.requests, self.resets, self.storage = [], resets, False
        gateway = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def answer(self, status, payload, cookie=None):
                body = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                if cookie:
                    self.send_header("Set-Cookie", cookie)
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                gateway.requests.append(("GET", self.path, dict(self.headers), None))
                self.answer(200, {"usage_resets": gateway.resets})

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                gateway.requests.append(("POST", self.path, dict(self.headers), body))
                if self.path == "/rotate/unlock":
                    if body.get("pin") == "246810":
                        self.answer(200, {"unlocked_until": time.time() + 300},
                                    "claude_rotate_unlock=fake-token; HttpOnly; Max-Age=300; Path=/rotate; SameSite=strict")
                    else:
                        self.answer(401, {"error": "wrong PIN code", "reason": "wrong_pin"})
                elif self.headers.get("Cookie") != "claude_rotate_unlock=fake-token":
                    self.answer(401, {"error": "Enter the panel PIN code", "reason": "locked"})
                elif self.path == "/rotate/resets" and gateway.storage:
                    self.answer(500, {"reset": body | {"id": "d1d2d3d4d5d6"}, "reason": "storage",
                                      "storage_error": "writing usage_resets.json failed",
                                      "error": "Recorded in memory, not saved: writing usage_resets.json failed; "
                                               "lost if the gateway restarts."})
                elif self.path == "/rotate/resets":
                    self.answer(200, {"reset": body | {"id": "c1c2c3c4c5c6", "status": "pending"},
                                      "reset_reminders_enabled": False})
                elif self.path == "/rotate/resets/applied":
                    self.answer(200, {"reset": gateway.resets[0] | {"status": "applied"}, "refresh": "probe"})
                else:
                    self.answer(200, {"deleted": body["id"]})

            def log_message(self, *args):
                pass

        self.server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_):
        self.server.shutdown()
        self.server.server_close()

    def posts(self):
        return [(path, body) for method, path, _, body in self.requests if method == "POST"]


def test_usage_reset_commands(f):
    f.set_active(False)
    assert f.run("add-user", "reset-admin", "--no-restart").returncode == 0
    now = time.time()
    pending = {"id": "a1b2c3d4e5f6", "target": "acct-1", "kind": "claude", "type": "weekly",
               "expires_at": now + 7200, "note": "fake note", "status": "pending", "seconds_left": 7200}
    done = {"id": "b1b2c3d4e5f6", "target": "acct-1", "kind": "claude", "type": "5h",
            "expires_at": now - 600, "note": None, "status": "expired", "seconds_left": None}
    original = f.config.read_text()
    with FakeGateway([pending, done]) as gateway:
        cfg = f.cfg()
        cfg["port"] = gateway.server.server_address[1]
        f.config.write_text(json.dumps(cfg))
        r = f.run("resets")
        assert r.returncode == 0 and "a1b2c3d4e5f6" in r.stdout and "fake note" in r.stdout, r
        assert "in 2.0 h" in r.stdout and "expired" in r.stdout
        listed = json.loads(f.run("resets", "--json").stdout)
        assert [row["id"] for row in listed["usage_resets"]] == ["a1b2c3d4e5f6", "b1b2c3d4e5f6"]

        r = f.run("add-reset", "acct-1", "fable", "2026-12-10T23:00+01:00", "--note", "from the settings page",
                  input="246810\n")
        assert r.returncode == 0, r
        assert "2026-12-10 22:00 UTC" in r.stdout and "c1c2c3c4c5c6" in r.stdout
        assert "no reminder will be sent" in r.stdout and "reset_expiring" in r.stdout
        assert gateway.posts()[-2:] == [
            ("/rotate/unlock", {"pin": "246810"}),
            ("/rotate/resets", {"target": "acct-1", "type": "fable", "expires_at": 1796940000.0,
                                "note": "from the settings page"})]
        auth = [headers.get("Authorization") for _, _, headers, _ in gateway.requests]
        assert len(set(auth)) == 1 and auth[0].startswith("Bearer "), "unlock and write share one identity"

        gateway.storage = True
        r = f.run("add-reset", "acct-1", "fable", "2026-12-10T23:00+01:00", input="246810\n")
        assert r.returncode == 1, r
        assert ("recorded Fable reset of acct-1 as d1d2d3d4d5d6 in memory, not saved: writing usage_resets.json "
                "failed; lost if the gateway restarts") in r.stdout + r.stderr, r
        gateway.storage = False
        r = f.run("add-reset", "acct-1", "weekly", "2026-12-10T23:00+01:00", input="000000\n")
        assert r.returncode == 1 and "wrong PIN code" in r.stderr
        assert gateway.posts()[-1][0] == "/rotate/unlock"
        r = f.run("add-reset", "acct-1", "weekly", "2026-12-10T23:00")
        assert r.returncode == 1 and "offset" in r.stderr

        count = len(gateway.posts())
        for command in ("reset-applied", "remove-reset"):
            r = f.run(command, "a1b2c3d4e5f6", input="n\n")
            assert r.returncode == 1 and "nothing changed" in r.stdout + r.stderr, r
        assert len(gateway.posts()) == count, "a refusal sends nothing"
        r = f.run("reset-applied", "a1b2c3d4e5f6", input="y\n246810\n")
        assert r.returncode == 0, r
        assert "Mark the weekly reset of acct-1, expiring" in r.stdout and "Apply it in Claude or Codex" in r.stdout
        assert gateway.posts()[-1] == ("/rotate/resets/applied", {"id": "a1b2c3d4e5f6", "confirm": True})
        r = f.run("remove-reset", "b1b2c3d4e5f6", input="yes\n246810\n")
        assert r.returncode == 0, r
        assert gateway.posts()[-1] == ("/rotate/resets/delete", {"id": "b1b2c3d4e5f6", "confirm": True})
        r = f.run("reset-applied", "000000000000", input="y\n")
        assert r.returncode == 1 and "no usage reset" in r.stderr

        f.set_active(True)
        r = f.run("status")
        assert "usage resets:" in r.stdout and "weekly reset of acct-1" in r.stdout and "in 2.0 h" in r.stdout, r.stdout
        assert "b1b2c3d4e5f6" not in r.stdout, "status shows pending resets only"
        f.set_active(False)

    (f.state_dir / "usage_resets.json").write_text(json.dumps({"version": 1, "resets": [pending]}))
    r = f.run("resets")
    assert r.returncode == 0 and "a1b2c3d4e5f6" in r.stdout and "usage_resets.json" in r.stdout, r
    (f.state_dir / "usage_resets.json").unlink()
    f.config.write_text(original)


def main():
    f = Fixture()
    order = ["test_init_creates_empty_config_and_modes", "test_invalid_names_do_nothing",
             "test_add_token_and_renewal", "test_add_user_activation_and_duplicates",
             "test_readiness_needs_enabled_nonempty_token", "test_inherited_lock_descriptor",
             "test_restart_failure_is_reported", "test_concurrent_add_users_are_serialized",
             "test_status_has_no_secrets", "test_status_reports_last_start_error", "test_status_provider_billing",
             "test_status_live_query_uses_header", "test_status_reports_malformed_config_pin",
             "test_ratelimits_live_offline_and_rotated",
             "test_rotate_rejections_do_not_mutate", "test_rotate_refuses_split_route_noop",
             "test_rotate_switches_after_stop_and_preserves_state",
             "test_remove_token_and_setup_needed", "test_set_url_and_symlinked_config", "test_api_key_admin",
             "test_key_write_recovery", "test_set_panel_pin", "test_usage_reset_commands"]
    tests = [(n, globals()[n]) for n in order]  # the fixture is built up step by step
    assert sorted(order) == sorted(n for n, g in globals().items() if n.startswith("test_") and callable(g))
    try:
        for name, fn in tests:
            fn(f)
            print(f"ok   {name}")
    finally:
        f.cleanup()
    print(f"{len(tests)} admin checks passed")


if __name__ == "__main__":
    main()
