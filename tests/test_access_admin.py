"""claude-rotate-admin and access.json: the one-time migration out of config.json, and the
device and API key commands against a running gateway (a fake on loopback).

  python3 tests/test_access_admin.py
"""
import http.server
import json
import os
import subprocess
import sys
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
    return cfg


def gateway_env(f):
    return f.env | {"CLAUDE_ROTATE_CONFIG": str(f.config), "CLAUDE_ROTATE_STATE": str(f.state),
                    "CLAUDE_ROTATE_AUDIT": str(f.tmp / "audit.jsonl")}


def test_migration():
    f = Fixture()
    try:
        cfg = legacy(f)
        original = f.config.read_bytes()
        f.set_active(False)
        f.reset_calls()
        r = f.run("migrate-access")
        check("migrate-access moves the entries and names the backup",
              r.returncode == 0 and str(f.access) in r.stdout and "pre-access-" in r.stdout, r)
        check("the shared key is reported, not copied",
              "API key 'shared' was not usable" in r.stdout and not (f.api_keys / "api-key.shared.token").exists(),
              r.stdout)
        doc = json.loads(f.access.read_text())
        check("access.json holds every device, grant, pin and set as config.json had them",
              doc == {"version": 1, "devices": DEVICES, "api_key_sets": SETS}, doc)
        check("access.json and the key files are 0600 in a 0700 directory",
              mode(f.access) == 0o600 and mode(f.api_keys) == 0o700
              and all(mode(p) == 0o600 for p in f.api_keys.iterdir()))
        check("the API keys moved with their secrets",
              {p.name: p.read_text() for p in f.api_keys.iterdir()}
              == {f"api-key.{n}.token": f"fake-secret-{n}" for n in ("first", "second", "route")})
        after = f.cfg()
        check("config.json keeps everything else and loses only devices and api_key_sets",
              after == {k: v for k, v in cfg.items() if k not in ("devices", "api_key_sets")}, after)
        backups = list(f.etc.glob("pre-access-*"))
        check("one backup: the config before the move and the moved key files",
              len(backups) == 1 and (backups[0] / "config.json").read_bytes() == original
              and mode(backups[0]) == 0o700 and mode(backups[0] / "config.json") == 0o600
              and sorted(p.name for p in (backups[0] / "tokens").iterdir())
              == sorted(f"api-key.{n}.token" for n in ("first", "second", "route", "shared"))
              and not list(f.tokens.glob("api-key.*")), backups)
        check("migration touches no service", f.calls() == [], f.calls())
        state = {p: p.read_bytes() for p in (f.config, f.access, *f.api_keys.iterdir())}
        r = f.run("migrate-access")
        check("a second run changes nothing",
              r.returncode == 0 and "nothing to migrate" in r.stdout
              and {p: p.read_bytes() for p in state} == state and len(list(f.etc.glob("pre-access-*"))) == 1, r)
        probe = ("import json, rotator as R; print(json.dumps([sorted(R.DEVICE_BY_KEY.values()), "
                 "{n: r.status()['state'] for n, r in R.API_KEY_SETS.items()}, R.CFG['account_pins'], "
                 "R.CFG['api_key_pins']['paid']]))")
        started = subprocess.run([sys.executable, "-c", probe], cwd=ROOT, env=gateway_env(f), capture_output=True,
                                 text=True, timeout=30)
        check("the gateway starts from the migrated files",
              started.returncode == 0 and json.loads(started.stdout.splitlines()[-1]) == [
                  sorted(DEVICES), {"claude-paid": "ok", "router": "degraded"},
                  {"pinned": {"account": "acct-1", "mode": "strict"}},
                  {"anthropic": "claude-paid", "openrouter": "router"}]
              and "config.json" not in started.stderr, started)
        r = f.run("check")
        check("check reads the migrated files", r.returncode == 0 and "configuration complete" in r.stdout, r)
        # Leftover copies in config.json (a hand edit) are ignored with a warning; migrate-access removes them.
        f.config.write_text(json.dumps(f.cfg() | {"devices": {"ghost": "dev-ghost-0123456789abcdef"}}))
        started = subprocess.run([sys.executable, "-c", "import rotator as R; print(sorted(R.DEVICE_BY_KEY.values()))"],
                                 cwd=ROOT, env=gateway_env(f), capture_output=True, text=True, timeout=30)
        check("a leftover devices table in config.json is ignored, with a warning",
              started.returncode == 0 and "ghost" not in started.stdout and "devices ignored" in started.stderr,
              started)
        time.sleep(1)  # the backup name has one-second resolution
        r = f.run("migrate-access")
        check("migrate-access removes the leftover after a backup",
              r.returncode == 0 and "devices" not in f.cfg() and len(list(f.etc.glob("pre-access-*"))) == 2
              and "ghost" not in f.access.read_text(), r)
    finally:
        f.cleanup()


def test_commands_migrate_first():
    f = Fixture()
    try:
        legacy(f)
        f.set_active(False)
        r = f.run("add-user", "phone", "--no-restart")
        check("a device command on an unmigrated host migrates first",
              r.returncode == 0 and "pre-access-" in r.stdout and "export CLAUDE_CODE_OAUTH_TOKEN=" in r.stdout
              and set(f.view()["devices"]) == {*DEVICES, "phone"} and "devices" not in f.cfg(), r)
    finally:
        f.cleanup()


class FakeGateway:
    """The gateway's unlock and /rotate/access answers, recording what the admin sent."""

    def __init__(self):
        self.posts = []
        posts = self.posts

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                posts.append((self.path, body))
                if self.path == "/rotate/unlock":
                    status, answer = ((200, {}) if body.get("pin") == "246810"
                                      else (401, {"error": "wrong PIN code"}))
                elif self.headers.get("Cookie") != "claude_rotate_unlock=fake-token":
                    status, answer = 401, {"error": "locked"}
                elif body.get("device") == "nobody":
                    status, answer = 400, {"error": "no device 'nobody' with a usable key; nothing changed"}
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
        # Without a panel PIN code the change is stored here and the service restarted, as before.
        cfg = f.cfg()
        del cfg["panel_pin_hash"]
        f.config.write_text(json.dumps(cfg))
        count = len(gateway.posts)
        r = f.run("grant", "laptop", "openai")
        check("with no panel PIN code: stored in access.json and the service restarted",
              r.returncode == 0 and "restarted" in r.stdout and len(gateway.posts) == count
              and f.view()["devices"]["laptop"]["providers"] == ["anthropic", "openai"], r)
    finally:
        gateway.server.shutdown()
        f.cleanup()


if __name__ == "__main__":
    test_migration()
    test_commands_migrate_first()
    test_commands_through_a_running_gateway()
    print(f"all {PASS} checks passed")
