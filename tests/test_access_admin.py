"""claude-rotate-admin and access.json: the one-time migration out of config.json, and the
device and API key commands against a running gateway (a fake on loopback).

  python3 tests/test_access_admin.py
"""
import atexit
import http.server
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_admin import ROOT, TOKEN, Fixture, mode  # noqa: E402

PASS = 0
DEVICES = {
    "laptop": "dev-laptop-0123456789abcdef",
    "codex": {"key": "dev-codex-0123456789abcdef", "providers": ["openai"]},
    "pinned": {"key": "dev-pinned-0123456789abcdef", "account_pin": {"account": "acct-1", "mode": "strict"}},
    "paid": {"key": "dev-paid-0123456789abcdef", "providers": ["anthropic", "openrouter"],
             "api_key_pins": {"anthropic": "claude-paid", "openrouter": "router"}},
}
SETS = {"claude-paid": {"provider": "anthropic", "keys": ["first", "second"]},
        "router": {"provider": "openrouter", "upstream": "https://openrouter.ai/api", "keys": ["route", "shared"]}}


def check(name, cond, detail=None):
    global PASS
    print(("ok  " if cond else "FAIL") + " " + name)
    if not cond:
        if detail is not None:
            print(f"     {detail!r}")
        sys.exit(1)
    PASS += 1


def legacy(f):
    """An installed host before this release: devices, pins and API key sets in config.json."""
    assert f.run("init").returncode == 3
    (f.tokens / "acct-1.token").write_text(TOKEN)
    cfg = f.cfg() | {"accounts": [{"name": "acct-1", "token_file": "tokens/acct-1.token"}],
                     "providers": {"openai": {"kind": "openai-siwc"}},
                     "devices": DEVICES, "api_key_sets": SETS}
    f.config.write_text(json.dumps(cfg, indent=2))
    for name in ("first", "second", "route"):
        path = f.tokens / f"api-key.{name}.token"
        path.write_text(f"fake-secret-{name}\n")
        path.chmod(0o600)
    os.link(f.tokens / "acct-1.token", f.tokens / "api-key.shared.token")  # unusable: another credential's file
    orphan = f.tokens / "api-key.orphan.token"  # in no set, and not even text
    orphan.write_bytes(b"\xff\xfe-fake")
    orphan.chmod(0o600)
    return cfg


def gateway_env(f):
    return f.env | {"CLAUDE_ROTATE_CONFIG": str(f.config), "CLAUDE_ROTATE_STATE": str(f.state),
                    "CLAUDE_ROTATE_AUDIT": str(f.tmp / "audit.jsonl")}


OLD_RELEASE = "cb06093"  # the last release before access.json
_old_tree = []


def old_release_starts(config: Path) -> bool:
    """Whether the release before access.json accepts this config.json: its own --check-config
    when git has that commit, else its first shape check (a nonempty devices object)."""
    if not _old_tree:
        tree = Path(tempfile.mkdtemp(prefix="claude-rotate-old-release-"))
        atexit.register(shutil.rmtree, tree, True)
        archive = subprocess.run(["git", "-C", str(ROOT), "archive", OLD_RELEASE], capture_output=True)
        if archive.returncode == 0 and subprocess.run(["tar", "-x", "-C", str(tree)], input=archive.stdout).returncode == 0:
            _old_tree.append(tree)
        else:
            _old_tree.append(None)
    if _old_tree[0] is None:
        devices = json.loads(config.read_text()).get("devices")
        return isinstance(devices, dict) and bool(devices)
    state = Path(tempfile.mkdtemp(prefix="claude-rotate-old-state-"))
    atexit.register(shutil.rmtree, state, True)
    env = dict(os.environ, CLAUDE_ROTATE_CONFIG=str(config), CLAUDE_ROTATE_STATE=str(state / "state.json"),
               CLAUDE_ROTATE_AUDIT=str(state / "audit.jsonl"))
    check = subprocess.run([sys.executable, "-B", str(_old_tree[0] / "rotator.py"), "--check-config"], env=env,
                           capture_output=True, text=True, timeout=60)
    return check.returncode == 0


def backups(f, kind="pre-access"):
    return sorted(f.etc.glob(kind + "-*"))


def test_migration():
    f = Fixture()
    try:
        cfg = legacy(f)
        original = f.config.read_bytes()
        tokens = {p.name: p.read_bytes() for p in f.tokens.glob("api-key.*")}
        f.set_active(False)
        f.reset_calls()
        check("the release before access.json starts on the fixture", old_release_starts(f.config))
        r = f.run("migrate-access")
        check("migrate-access copies and names the backup",
              r.returncode == 0 and str(f.access) in r.stdout and "unchanged until migrate-access --finish" in r.stdout, r)
        check("the shared key is reported, not copied",
              "API key 'shared' is not usable" in r.stdout and not (f.api_keys / "api-key.shared.token").exists(),
              r.stdout)
        check("a key file no set lists, not even UTF-8, is reported and does not block the copy",
              "api-key.orphan.token is in no API key set" in r.stdout
              and not (f.api_keys / "api-key.orphan.token").exists(), r.stdout)
        doc = json.loads(f.access.read_text())
        check("access.json holds every device, grant, pin and set as config.json had them",
              doc == {"version": 1, "devices": DEVICES, "api_key_sets": SETS}, doc)
        check("access.json and the key files are 0600 in a 0700 directory",
              mode(f.access) == 0o600 and mode(f.api_keys) == 0o700
              and all(mode(p) == 0o600 for p in f.api_keys.iterdir()))
        check("the API keys are copied with their secrets",
              {p.name: p.read_text() for p in f.api_keys.iterdir()}
              == {f"api-key.{n}.token": f"fake-secret-{n}" for n in ("first", "second", "route")})
        check("the copy leaves config.json and tokens/ as they were, so the previous release still starts",
              f.config.read_bytes() == original and {p.name: p.read_bytes() for p in f.tokens.glob("api-key.*")} == tokens
              and old_release_starts(f.config))
        check("one backup with the config, and a root-only record of the copy",
              len(backups(f)) == 1 and (backups(f)[0] / "config.json").read_bytes() == original
              and mode(backups(f)[0]) == 0o700 and mode(f.etc / "access-migration.json") == 0o600, backups(f))
        check("migration touches no service", f.calls() == [], f.calls())
        state = {p: p.read_bytes() for p in (f.config, f.access, *f.api_keys.iterdir())}
        r = f.run("migrate-access")
        check("a second copy changes nothing",
              r.returncode == 0 and "nothing to migrate" in r.stdout
              and {p: p.read_bytes() for p in state} == state and len(backups(f)) == 1, r)
        probe = ("import json, rotator as R; print(json.dumps([sorted(R.DEVICE_BY_KEY.values()), "
                 "{n: r.status()['state'] for n, r in R.API_KEY_SETS.items()}, R.CFG['account_pins'], "
                 "R.CFG['api_key_pins']['paid']]))")
        expected = [sorted(DEVICES), {"claude-paid": "ok", "router": "degraded"},
                    {"pinned": {"account": "acct-1", "mode": "strict"}},
                    {"anthropic": "claude-paid", "openrouter": "router"}]
        started = subprocess.run([sys.executable, "-c", probe], cwd=ROOT, env=gateway_env(f), capture_output=True,
                                 text=True, timeout=30)
        check("the gateway starts from the copied files, config.json's copies ignored with a warning",
              started.returncode == 0 and json.loads(started.stdout.splitlines()[-1]) == expected
              and "devices and api_key_sets ignored" in started.stderr, started)
        # --finish, after the new release runs: config.json and tokens/ lose the moved entries.
        r = f.run("migrate-access", "--finish")
        backup = backups(f)[0]
        check("--finish strips config.json and moves the key files into the copy's backup",
              r.returncode == 0 and str(backup) in r.stdout and len(backups(f)) == 1
              and f.cfg() == {k: v for k, v in cfg.items() if k not in ("devices", "api_key_sets")}
              and not list(f.tokens.glob("api-key.*"))
              and {p.name: p.read_bytes() for p in (backup / "tokens").iterdir()} == tokens
              and not (f.etc / "access-migration.json").exists(), r)
        r = f.run("migrate-access", "--finish")
        check("a second --finish changes nothing", r.returncode == 0 and "nothing to migrate" in r.stdout, r)
        started = subprocess.run([sys.executable, "-c", probe], cwd=ROOT, env=gateway_env(f), capture_output=True,
                                 text=True, timeout=30)
        check("then the gateway starts without the warning",
              started.returncode == 0 and json.loads(started.stdout.splitlines()[-1]) == expected
              and "ignored" not in started.stderr, started)
        check("check reads the migrated files", f.run("check").returncode == 0)
        # Changes after the upgrade, then --revert for an older release.
        assert f.run("add-user", "new-phone", "--no-restart").returncode == 0
        assert f.run("remove-user", "codex", "--no-restart").returncode == 0
        r = f.run("add-api-key", "router-new", "route-new", "--provider", "openrouter", "--no-restart",
                  input="fake-secret-route-new\n")
        check("a new openrouter set needs no --upstream, takes the URL the set beside it stores, and the CLI names it",
              r.returncode == 0 and json.loads(f.access.read_text())["api_key_sets"]["router-new"]
              == {"provider": "openrouter", "keys": ["route-new"], "upstream": "https://openrouter.ai/api"}
              and "new API key set 'router-new': openrouter at https://openrouter.ai/api" in r.stdout, r)
        r = f.run("add-api-key", "--help")
        check("--upstream is described as the URL before /v1", r.returncode == 0 and "the URL before /v1" in r.stdout, r)
        f.set_active(True)
        r = f.run("migrate-access", "--revert")
        check("--revert refuses while the service runs", r.returncode == 1 and "stop the service" in r.stderr
              and f.access.exists(), r)
        f.set_active(False)
        current = json.loads(f.access.read_text())
        before_revert = f.config.read_bytes()
        r = f.run("migrate-access", "--revert")
        reverted = f.cfg()
        check("--revert puts access.json's current entries back into config.json",
              r.returncode == 0 and reverted["devices"] == current["devices"] and "codex" not in reverted["devices"]
              and "new-phone" in reverted["devices"] and reverted["api_key_sets"] == SETS | {"router-new": {
                  "provider": "openrouter", "upstream": "https://openrouter.ai/api", "keys": ["route-new"]}}
              and {k: v for k, v in reverted.items() if k not in ("devices", "api_key_sets")}
              == {k: v for k, v in cfg.items() if k not in ("devices", "api_key_sets")}, r)
        check("--revert copies the API keys back to tokens/ with mode 0600 and keeps a backup",
              {p.name: p.read_text() for p in f.tokens.glob("api-key.*")}
              == {f"api-key.{n}.token": f"fake-secret-{n}" for n in ("first", "second", "route", "route-new")}
              and all(mode(p) == 0o600 for p in f.tokens.glob("api-key.*"))
              and (backups(f, "pre-revert")[0] / "config.json").read_bytes() == before_revert)
        check("--revert moves access.json and api-keys/ aside, and the previous release starts",
              not f.access.exists() and len(list(f.state_dir.glob("access.json.reverted-*"))) == 1
              and not f.api_keys.exists() and len(list(f.state_dir.glob("api-keys.reverted-*"))) == 1
              and old_release_starts(f.config))
        # M1: changes made on the older release win at the next upgrade.
        cfg = f.cfg()
        del cfg["devices"]["laptop"]
        cfg["devices"]["old-side"] = "dev-old-side-0123456789abcdef"
        f.config.write_text(json.dumps(cfg))
        r = f.run("migrate-access")
        doc = json.loads(f.access.read_text())
        check("after --revert the next upgrade copies afresh: a revocation on the older release holds",
              r.returncode == 0 and "laptop" not in doc["devices"] and "old-side" in doc["devices"], r)
    finally:
        f.cleanup()


def test_interrupted_finish():
    """N1: --finish killed after config.json lost its entries, before the key files moved."""
    f = Fixture()
    try:
        legacy(f)
        f.set_active(False)
        assert f.run("migrate-access").returncode == 0
        doc = f.access.read_bytes()
        script = """
import os, runpy, sys
main = runpy.run_path(sys.argv[1])["main"]
g = main.__globals__
original = g["write_config"]
def write_config(cfg, entries=None):
    original(cfg, entries)
    if entries == {}:
        os._exit(9)  # killed between the two steps
g["write_config"] = write_config
sys.exit(main(["migrate-access", "--finish"]))
"""
        killed = subprocess.run([sys.executable, "-c", script, str(ROOT / "deploy" / "claude_rotate_admin.py")],
                                env=f.env, capture_output=True, text=True, timeout=30)
        check("the kill lands between stripping config.json and moving the keys",
              killed.returncode == 9 and "devices" not in f.cfg() and list(f.tokens.glob("api-key.*")), killed)
        r = f.run("migrate-access")
        check("the copy step then neither refuses nor touches access.json",
              r.returncode == 0 and f.access.read_bytes() == doc, r)
        r = f.run("migrate-access", "--finish")
        check("a rerun of --finish completes the moves",
              r.returncode == 0 and not list(f.tokens.glob("api-key.*")) and not (f.etc / "access-migration.json").exists()
              and f.access.read_bytes() == doc and json.loads(doc)["devices"] == DEVICES
              and len(list(next(f.etc.glob("pre-access-*")).glob("tokens/api-key.*"))) == 5, r)
    finally:
        f.cleanup()
    # F1: interrupted, then a rollback without --revert: config.json restored, a revocation on the old release.
    f = Fixture()
    try:
        legacy(f)
        f.set_active(False)
        assert f.run("migrate-access").returncode == 0
        killed = subprocess.run([sys.executable, "-c", script, str(ROOT / "deploy" / "claude_rotate_admin.py")],
                                env=f.env, capture_output=True, text=True, timeout=30)
        assert killed.returncode == 9, killed
        restored = json.loads((next(f.etc.glob("pre-access-*")) / "config.json").read_text())
        del restored["devices"]["laptop"]  # remove-user stolen-laptop on the old release
        f.config.write_text(json.dumps(restored, indent=2))
        doc = f.access.read_bytes()
        for args in (("migrate-access",), ("migrate-access", "--finish")):
            r = f.run(*args)
            check(f"after a rollback, {' '.join(args)} compares instead of trusting the pending flag",
                  r.returncode == 1 and "device 'laptop' only in access.json" in r.stderr
                  and f.access.read_bytes() == doc and "laptop" not in f.cfg()["devices"], r)
    finally:
        f.cleanup()


def test_conflicts():
    """config.json edited after the copy (a rollback without --revert): the operator chooses."""
    f = Fixture()
    try:
        legacy(f)
        f.set_active(False)
        assert f.run("migrate-access").returncode == 0
        cfg = f.cfg()
        del cfg["devices"]["laptop"]
        cfg["devices"]["added-later"] = "dev-added-later-0123456789abcdef"
        f.config.write_text(json.dumps(cfg, indent=2))
        (f.tokens / "api-key.first.token").write_text("fake-secret-first-replaced")
        state = {p: p.read_bytes() for p in (f.config, f.access, *f.api_keys.iterdir(), *f.tokens.iterdir())}
        for args in (("migrate-access",), ("migrate-access", "--finish")):
            r = f.run(*args)
            check(f"{' '.join(args)} refuses differing entries and names them, never their keys",
                  r.returncode == 1 and "device 'laptop' only in access.json" in r.stderr
                  and "device 'added-later' only in config.json" in r.stderr
                  and "API key file api-key.first.token differs" in r.stderr and "--keep-config" in r.stderr
                  and "--keep-access keeps access.json" in r.stderr
                  and "dev-" not in r.stderr and "fake-secret" not in r.stderr
                  and {p: p.read_bytes() for p in state} == state, r)
        stripped = f.cfg()
        f.config.write_text(json.dumps({k: v for k, v in stripped.items() if k not in ("devices", "api_key_sets")}))
        r = f.run("migrate-access", "--keep-config")
        check("--keep-config refuses a config.json without devices: it would revoke every key",
              r.returncode == 1 and "no devices" in r.stderr and f.access.read_bytes() == state[f.access], r)
        stripped["api_key_sets"]["router"]["keys"] = ["shared"]  # router-1 'route' dropped on the old release
        f.config.write_text(json.dumps(stripped, indent=2))
        f.set_active(True)
        f.reset_calls()
        r = f.run("migrate-access", "--keep-config")
        doc = json.loads(f.access.read_text())
        check("--keep-config: access.json and api-keys/ follow config.json and tokens/, the old access.json kept",
              r.returncode == 0 and "added-later" in doc["devices"] and "laptop" not in doc["devices"]
              and (f.api_keys / "api-key.first.token").read_text() == "fake-secret-first-replaced"
              and any((b / "access.json").exists() for b in backups(f)), r)
        check("--keep-config moves api-keys/ files of keys config.json no longer lists into the backup",
              not (f.api_keys / "api-key.route.token").exists()
              and any((b / "api-keys/api-key.route.token").exists() for b in backups(f)), r)
        check("--keep-config restarts a running gateway so the kept revocations hold",
              any(c.startswith("restart") for c in f.calls()) and "is live" in r.stdout, (r, f.calls()))
        f.set_active(False)
        r = f.run("migrate-access", "--finish")
        check("then --finish completes", r.returncode == 0 and "devices" not in f.cfg(), r)
        g = Fixture()
        try:
            legacy(g)
            g.set_active(False)
            assert g.run("migrate-access").returncode == 0
            cfg = g.cfg()
            cfg["devices"]["stale"] = "dev-stale-0123456789abcdef"
            g.config.write_text(json.dumps(cfg))
            r = g.run("migrate-access", "--keep-access")
            check("--keep-access: access.json stays", r.returncode == 0 and "stale" not in g.access.read_text(), r)
            r = g.run("migrate-access", "--finish")
            moved = [b for b in backups(g) if "stale" in (b / "config.json").read_text()]
            check("then --finish removes config.json's copies, kept in the backup",
                  r.returncode == 0 and "devices" not in g.cfg() and moved, r)
        finally:
            g.cleanup()
    finally:
        f.cleanup()


def test_newline_is_no_difference():
    """A key file that differs from its copy only by the trailing newline the copy strips is the same key."""
    f = Fixture()
    try:
        legacy(f)
        f.set_active(False)
        assert f.run("migrate-access").returncode == 0
        (f.etc / "access-migration.json").unlink()  # no record: compared with access.json itself
        r = f.run("migrate-access")
        check("no record, same entries, keys equal but for the newline: nothing to migrate",
              r.returncode == 0 and "nothing to migrate" in r.stdout, r)
    finally:
        f.cleanup()


def test_commands_migrate_first():
    f = Fixture()
    try:
        legacy(f)
        f.set_active(False)
        before = f.snapshot()
        r = f.run("add-user", "laptop", "--no-restart")
        check("a refused device command on an unmigrated host writes nothing, not even the copy",
              r.returncode == 1 and "already exists" in r.stderr and f.snapshot() == before, r)
        r = f.run("add-user", "phone", "--no-restart")
        check("a device command on an unmigrated host copies first and changes access.json only",
              r.returncode == 0 and "pre-access-" in r.stdout and "export CLAUDE_CODE_OAUTH_TOKEN=" in r.stdout
              and set(f.view()["devices"]) == {*DEVICES, "phone"} and f.cfg()["devices"] == DEVICES, r)
        r = f.run("migrate-access", "--finish")
        check("config.json unchanged since the copy: --finish needs no choice", r.returncode == 0
              and "devices" not in f.cfg() and "phone" in f.view()["devices"], r)
    finally:
        f.cleanup()


class FakeGateway:
    """The gateway's unlock and /rotate/access answers, recording what the admin sent."""

    def __init__(self):
        posts, auths = self.posts, self.auths = [], []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                posts.append((self.path, body))
                auths.append(self.headers.get("Authorization"))
                target = DEVICES.get(body.get("device"))
                own = target is not None and self.headers.get("Authorization") == "Bearer " + (
                    target if isinstance(target, str) else target["key"])
                if self.path == "/rotate/unlock":
                    status, answer = ((200, {}) if body.get("pin") == "246810"
                                      else (429, {"error": "Too many wrong PIN codes; try again in 15 min.",
                                                  "reason": "throttled"}) if body.get("pin") == "111111"
                                      else (401, {"error": "wrong PIN code"}))
                elif self.headers.get("Cookie") != "claude_rotate_unlock=fake-token":
                    status, answer = 401, {"error": "locked"}
                elif body.get("device") == "nobody":
                    status, answer = 400, {"error": "no device 'nobody' with a usable key; nothing changed"}
                elif own and (body["action"] == "remove_device"
                              or body["action"] == "ungrant" and "anthropic" in body["providers"]):
                    status, answer = 409, {"error": "the panel cannot revoke the device it runs as",
                                           "reason": "own_device"}
                elif body.get("device") == "pinned" and body["action"] == "grant":
                    status, answer = 200, {"message": "device 'pinned' already reaches anthropic; nothing changed",
                                           "changed": False}
                else:
                    status, answer = 200, {"message": f"did {body['action']}", "changed": True}
                    if body["action"] == "add_device":
                        answer |= {"key": "dev-new-key", "lines": ["device 'new' registered.", "  export X=1"]}
                data = json.dumps(answer).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                if self.path == "/rotate/unlock" and status == 200:
                    self.send_header("Set-Cookie", "claude_rotate_unlock=fake-token; HttpOnly; Path=/rotate")
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        self.server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


def test_commands_through_a_running_gateway():
    f = Fixture()
    gateway = FakeGateway()
    try:
        legacy(f)
        f.set_active(False)
        assert f.run("migrate-access").returncode == 0
        assert f.run("set-panel-pin", "--no-restart", input="246810\n246810\n").returncode == 0
        f.config.write_text(json.dumps(f.cfg() | {"port": gateway.server.server_address[1]}))
        files = {p: p.read_bytes() for p in (f.config, f.access, *f.api_keys.iterdir())}
        f.set_active(True)
        f.reset_calls()
        cases = [
            (("add-user", "new", "--providers", "openai"),
             {"action": "add_device", "device": "new", "providers": ["openai"], "what": "--providers"}),
            (("grant", "laptop", "openai"),
             {"action": "grant", "device": "laptop", "providers": ["openai"], "what": "PROVIDERS"}),
            (("revoke", "laptop", "openai"),
             {"action": "ungrant", "device": "laptop", "providers": ["openai"], "what": "PROVIDERS"}),
            (("pin-device", "laptop", "acct-1", "--mode", "fallback"),
             {"action": "pin_account", "device": "laptop", "account": "acct-1", "mode": "fallback"}),
            (("unpin-device", "pinned"), {"action": "unpin_account", "device": "pinned"}),
            (("pin-api-key-set", "laptop", "claude-paid"),
             {"action": "pin_key_set", "device": "laptop", "set": "claude-paid"}),
            (("unpin-api-key-set", "paid", "openrouter"),
             {"action": "unpin_key_set", "device": "paid", "provider": "openrouter"}),
            (("add-api-key", "claude-paid", "third"),
             {"action": "add_api_key", "set": "claude-paid", "api_key": "third", "secret": "fake-secret-third"}),
            (("remove-api-key", "claude-paid", "first"),
             {"action": "remove_api_key", "set": "claude-paid", "api_key": "first"}),
            (("remove-user", "codex"), {"action": "remove_device", "device": "codex"}),
        ]
        for args, body in cases:
            stdin = "246810\nfake-secret-third\n" if args[0] == "add-api-key" else "246810\n"
            r = f.run(*args, input=stdin)
            check(f"{args[0]} goes through the gateway with the PIN code and confirm",
                  r.returncode == 0 and gateway.posts[-2:] == [("/rotate/unlock", {"pin": "246810"}),
                                                               ("/rotate/access", body | {"confirm": True})]
                  and "is live" in r.stdout and "fake-secret" not in r.stdout + r.stderr, (r, gateway.posts[-2:]))
            if args[0] == "add-user":
                check("add-user prints the gateway's client settings", "  export X=1" in r.stdout, r.stdout)
            if args[0] in ("grant", "revoke"):
                check(f"{args[0]} prints the gateway's message", "did " in r.stdout, r.stdout)
        check("through the gateway nothing is written here and nothing restarted",
              {p: p.read_bytes() for p in files} == files and not any("restart" in c for c in f.calls()), f.calls())
        r = f.run("grant", "nobody", "openai", input="246810\n")
        check("a gateway refusal is the command's refusal",
              r.returncode == 1 and "no device 'nobody'" in r.stderr, r)
        r = f.run("grant", "laptop", "openai", input="000000\n")
        check("a wrong PIN code changes nothing", r.returncode == 1 and "wrong PIN code" in r.stderr
              and gateway.posts[-1][0] == "/rotate/unlock", r)
        r = f.run("grant", "pinned", "anthropic", input="246810\n")
        check("an unchanged answer from the gateway says so",
              r.returncode == 0 and "nothing changed" in r.stdout and "is live" not in r.stdout, r)
        # Root is not held back by the panel: a PIN lockout, --offline, or a refusal of the panel's own rules.
        count = len(gateway.posts)
        f.reset_calls()
        r = f.run("grant", "laptop", "openrouter", input="111111\n")
        check("a PIN lockout: the change is written here and the service restarted, and it says so",
              r.returncode == 0 and "lockout" in r.stdout and "restarted" in r.stdout
              and "openrouter" in f.view()["devices"]["laptop"]["providers"] and len(gateway.posts) == count + 1, r)
        f.reset_calls()
        r = f.run("revoke", "laptop", "openrouter", "--offline")
        check("--offline writes the files and restarts without asking the gateway",
              r.returncode == 0 and "--offline" in r.stdout and "restarted" in r.stdout
              and f.view()["devices"]["laptop"] == "dev-laptop-0123456789abcdef"
              and len(gateway.posts) == count + 1 and any("restart" in c for c in f.calls()), r)
        f.reset_calls()
        r = f.run("remove-user", "laptop", input="246810\n")
        check("revoking the device the CLI would unlock as goes through the gateway as another device",
              r.returncode == 0 and "is live" in r.stdout and gateway.posts[-1][1]["action"] == "remove_device"
              and gateway.auths[-2] == gateway.auths[-1] != "Bearer dev-laptop-0123456789abcdef"
              and not any("restart" in c for c in f.calls()), (r, gateway.auths[-2:]))
        for other in ("pinned", "paid"):
            assert f.run("remove-user", other, "--offline").returncode == 0
        assert f.run("grant", "laptop", "openrouter", "--offline").returncode == 0
        f.reset_calls()
        r = f.run("revoke", "laptop", "openrouter", input="246810\n")
        check("revoking another provider of the last anthropic device still goes through the gateway as it",
              r.returncode == 0 and "is live" in r.stdout and gateway.auths[-1] == "Bearer dev-laptop-0123456789abcdef"
              and gateway.posts[-1][1]["action"] == "ungrant" and not any("restart" in c for c in f.calls()), r)
        r = f.run("remove-user", "laptop", input="246810\n")
        check("the last device with the anthropic grant is revoked here, with a warning",
              r.returncode == 0 and "warning" in r.stdout and "laptop" not in f.view()["devices"], r)
        # Without a panel PIN code the change is stored here and the service restarted, as before.
        cfg = f.cfg()
        del cfg["panel_pin_hash"]
        f.config.write_text(json.dumps(cfg))
        count = len(gateway.posts)
        r = f.run("grant", "codex", "openrouter")
        check("with no panel PIN code: stored in access.json and the service restarted",
              r.returncode == 0 and "restarted" in r.stdout and len(gateway.posts) == count
              and f.view()["devices"]["codex"]["providers"] == ["openai", "openrouter"], r)
    finally:
        gateway.server.shutdown()
        f.cleanup()


if __name__ == "__main__":
    test_migration()
    test_interrupted_finish()
    test_conflicts()
    test_newline_is_no_difference()
    test_commands_migrate_first()
    test_commands_through_a_running_gateway()
    print(f"all {PASS} checks passed")
