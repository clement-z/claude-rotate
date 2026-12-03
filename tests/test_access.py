"""Live device and API key administration (/rotate/access) and the restart control.

  python3 tests/test_access.py

The gateway starts on a pre-migration config (devices in string and object form, API
key sets with key files under tokens/); the first change moves them to access.json.
"""
import base64
import hashlib
import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import Mock, patch

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
BASE = Path(tempfile.mkdtemp())
(BASE / "tokens").mkdir()
(BASE / "tokens" / "sub.token").write_text("fake-subscription")
for name in ("primary", "router-one"):
    path = BASE / "tokens" / f"api-key.{name}.token"
    path.write_text(f"fake-secret-{name}")
    path.chmod(0o600)
PIN = "246810"
CFG = {
    "accounts": [{"name": "sub", "token_file": "tokens/sub.token"}],
    "public_url": "https://gw.example",
    "devices": {
        "laptop": "fake-laptop-key",
        "desk": {"key": "fake-desk-key", "providers": ["anthropic", "openrouter"],
                 "api_key_pins": {"openrouter": "router"}},
        "pinned": {"key": "fake-pinned-key", "account_pin": {"account": "sub", "mode": "strict"}},
    },
    "api_key_sets": {
        "claude-paid": {"provider": "anthropic", "keys": ["primary"]},
        "router": {"provider": "openrouter", "upstream": "https://openrouter.ai/api", "keys": ["router-one"]},
    },
}
(BASE / "config.json").write_text(json.dumps(CFG))
os.environ.update(CLAUDE_ROTATE_CONFIG=str(BASE / "config.json"), CLAUDE_ROTATE_STATE=str(BASE / "state.json"),
                  CLAUDE_ROTATE_AUDIT=str(BASE / "audit.jsonl"))

import rotator as R  # noqa: E402

ORIGINAL = R.api_key_config.access_doc(CFG)
JSON = {"content-type": "application/json"}
SEEN = []
SECRETS = ["fake-secret-primary", "fake-secret-router-one", "fake-secret-router-two", "fake-laptop-key",
           "fake-desk-key", "fake-pinned-key"]


def pin_hash(pin=PIN, iterations=1000, salt=b"fake-salt-16-byt"):
    digest = hashlib.pbkdf2_hmac("sha256", pin.encode(), salt, iterations)
    return f"pbkdf2_sha256${iterations}${base64.b64encode(salt).decode()}${base64.b64encode(digest).decode()}"


async def upstream(self, request):
    SEEN.append((request.url.host, request.headers.get("x-api-key") or request.headers.get("authorization")))
    return httpx.Response(200, json={"usage": {"input_tokens": 1, "output_tokens": 1}})


class Access(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        R.ACCESS_PATH.unlink(missing_ok=True)
        keys = BASE / R.api_key_config.KEYS_DIR_NAME
        for path in keys.glob("*") if keys.exists() else ():
            path.unlink()
        R.use_access(*R.access_tables(ORIGINAL, BASE / "tokens"))
        R.CFG["access_migrated"] = False
        stored = (1000, b"fake-salt-16-byt", base64.b64decode(pin_hash().split("$")[3]))
        self.patches = [patch.multiple(R, PANEL_PIN=stored, UNLOCKS={}, PIN_THROTTLE=R.PinThrottle(), DEVICE_PIN_OVERRIDES={}),
                        patch.object(httpx.AsyncHTTPTransport, "handle_async_request", upstream)]
        for p in self.patches:
            p.start()
        R.AUDIT_PATH.unlink(missing_ok=True)
        SEEN.clear()
        self.clients, self.answers = [], []

    async def asyncTearDown(self):
        for client in self.clients:
            await client.aclose()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()

    def client(self, key="fake-laptop-key", **headers):
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=R.app), base_url="http://proxy",
                                   headers={"Authorization": f"Bearer {key}"} | headers)
        self.clients.append(client)
        return client

    async def admin(self, unlock=True, key="fake-laptop-key", headers=None):
        client = self.client(key)
        if unlock:
            r = await client.post("/rotate/unlock", content=json.dumps({"pin": PIN}), headers=JSON)
            self.assertEqual(r.status_code, 200, r.text)
        return client

    async def act(self, client, body, status=200, headers=None):
        r = await client.post("/rotate/access", content=json.dumps(body), headers=JSON | (headers or {}))
        self.answers.append(r.text)
        self.assertEqual(r.status_code, status, r.text)
        return r.json()

    async def claude(self, key):
        return (await self.client(key).post("/v1/messages", content=b'{"model":"claude-x"}', headers=JSON)).status_code

    async def test_device_lifecycle_applies_at_once(self):
        admin = await self.admin()
        added = await self.act(admin, {"action": "add_device", "device": "phone"})
        key = added["key"]
        self.assertTrue(key.startswith("dev-phone-"))
        self.assertIn(f"  export CLAUDE_CODE_OAUTH_TOKEN={key}", added["lines"])
        self.assertIn(f"Dashboard: https://gw.example/rotate/panel?key={key}", added["lines"])
        self.assertEqual(await self.claude(key), 200)
        # Migrated on this first change: every device and key moved, the config untouched.
        doc = json.loads(R.ACCESS_PATH.read_text())
        self.assertEqual(set(doc["devices"]), {"laptop", "desk", "pinned", "phone"})
        self.assertEqual(doc["devices"]["desk"], CFG["devices"]["desk"])
        self.assertEqual(doc["api_key_sets"], CFG["api_key_sets"])
        keys = BASE / "api-keys"
        self.assertEqual((keys / "api-key.primary.token").read_text(), "fake-secret-primary")
        self.assertEqual(oct(R.ACCESS_PATH.stat().st_mode & 0o777), "0o600")
        self.assertEqual(oct((keys / "api-key.router-one.token").stat().st_mode & 0o777), "0o600")
        self.assertEqual(json.loads((BASE / "config.json").read_text()), CFG)
        # Revoking needs confirm, then refuses the key on the next request.
        refused = await self.act(admin, {"action": "remove_device", "device": "phone"}, 400)
        self.assertEqual(refused["reason"], "confirm")
        self.assertEqual(await self.claude(key), 200)
        R.DEVICE_PIN_OVERRIDES["phone"] = None  # "Auto until restart" from the panel
        await self.act(admin, {"action": "remove_device", "device": "phone", "confirm": True})
        self.assertEqual(await self.claude(key), 401)
        self.assertNotIn("phone", R.DEVICE_PIN_OVERRIDES, "a device added again later starts without it")
        rows = [json.loads(line) for line in R.AUDIT_PATH.read_text().splitlines()]
        self.assertEqual([r["admin"] for r in rows if r.get("admin", "").startswith("access_")],
                         ["access_add_device", "access_remove_device"])
        self.assertNotIn(key, R.AUDIT_PATH.read_text())
        stats = (await admin.get("/rotate/stats")).text + (await admin.get("/rotate/status")).text
        self.assertFalse(any(secret in stats for secret in SECRETS))

    async def test_grants_and_pins_apply_at_once(self):
        admin = await self.admin()
        laptop = self.client("fake-laptop-key")
        r = await laptop.post("/openrouter/v1/chat/completions", content=b"{}", headers=JSON)
        self.assertEqual(r.status_code, 403)
        refused = await self.act(admin, {"action": "pin_key_set", "device": "laptop", "set": "router"}, 400)
        self.assertIn("provider grant", refused["error"])
        granted = await self.act(admin, {"action": "grant", "device": "laptop", "providers": ["openrouter"]})
        self.assertIn("now reaches anthropic, openrouter (was anthropic)", granted["message"])
        await self.act(admin, {"action": "pin_key_set", "device": "laptop", "set": "router"})
        r = await laptop.post("/openrouter/v1/chat/completions", content=b"{}", headers=JSON)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(SEEN[-1], ("openrouter.ai", "Bearer fake-secret-router-one"))
        await self.act(admin, {"action": "unpin_key_set", "device": "laptop", "provider": "openrouter"})
        await self.act(admin, {"action": "ungrant", "device": "laptop", "providers": ["openrouter"]}, 400)
        await self.act(admin, {"action": "ungrant", "device": "laptop", "providers": ["openrouter"], "confirm": True})
        r = await laptop.post("/openrouter/v1/chat/completions", content=b"{}", headers=JSON)
        self.assertEqual(r.status_code, 403)
        # An account pin is stored and shows as the configured pin.
        router = R.API_KEY_SETS["router"]
        await self.act(admin, {"action": "pin_account", "device": "laptop", "account": "sub", "mode": "fallback"})
        self.assertIs(R.API_KEY_SETS["router"], router, "an unchanged set keeps its object and connections")
        self.assertFalse(router.client.is_closed)
        status = (await admin.get("/rotate/status")).json()
        self.assertEqual(status["device_pins"]["laptop"],
                         {"account_pin": {"account": "sub", "mode": "fallback"}, "source": "config"})
        await self.act(admin, {"action": "unpin_account", "device": "laptop"})
        status = (await admin.get("/rotate/status")).json()
        self.assertEqual(status["device_pins"]["laptop"]["source"], "automatic")
        # An Anthropic API key pin sends the device's Claude traffic to the key set.
        await self.act(admin, {"action": "pin_key_set", "device": "laptop", "set": "claude-paid"})
        self.assertEqual(await self.claude("fake-laptop-key"), 200)
        self.assertEqual(SEEN[-1], ("api.anthropic.com", "fake-secret-primary"))
        unchanged = await self.act(admin, {"action": "pin_key_set", "device": "laptop", "set": "claude-paid"})
        self.assertFalse(unchanged["changed"])

    async def test_api_keys_apply_at_once(self):
        admin = await self.admin()
        desk = self.client("fake-desk-key")
        body = {"action": "add_api_key", "set": "router", "api_key": "router-two", "position": 0,
                "secret": "fake-secret-router-two"}
        answer = await self.act(admin, body)
        self.assertEqual(answer["keys"], ["router-two", "router-one"])
        self.assertEqual((await desk.post("/openrouter/v1/chat/completions", content=b"{}", headers=JSON)).status_code,
                         200)
        self.assertEqual(SEEN[-1], ("openrouter.ai", "Bearer fake-secret-router-two"))
        # Replacing a secret needs confirm; a removed key is not used.
        await self.act(admin, body | {"secret": "fake-secret-router-two"}, 400)
        await self.act(admin, {"action": "remove_api_key", "set": "router", "api_key": "router-two"}, 400)
        await self.act(admin, {"action": "remove_api_key", "set": "router", "api_key": "router-two", "confirm": True})
        self.assertFalse((BASE / "api-keys" / "api-key.router-two.token").exists())
        await desk.post("/openrouter/v1/chat/completions", content=b"{}", headers=JSON)
        self.assertEqual(SEEN[-1], ("openrouter.ai", "Bearer fake-secret-router-one"))
        # A new set on a new OpenAI-compatible provider path, then a device pinned to it.
        await self.act(admin, {"action": "add_api_key", "set": "groq", "api_key": "groq-one", "provider": "groq",
                               "upstream": "https://api.groq.example/openai", "secret": "fake-secret-groq"})
        await self.act(admin, {"action": "grant", "device": "desk", "providers": ["groq"]})
        await self.act(admin, {"action": "pin_key_set", "device": "desk", "set": "groq"})
        await desk.post("/groq/v1/chat/completions", content=b"{}", headers=JSON)
        self.assertEqual(SEEN[-1], ("api.groq.example", "Bearer fake-secret-groq"))
        audit = R.AUDIT_PATH.read_text()
        self.assertNotIn("fake-secret", audit)
        self.assertIn('"api_key": "router-two"', audit)
        added = [json.loads(line) for line in audit.splitlines() if '"access_add_api_key"' in line]
        self.assertEqual([(r["set"], r["provider"], r["upstream"], r["position"]) for r in added],
                         [("router", "openrouter", "https://openrouter.ai/api", 0),
                          ("groq", "groq", "https://api.groq.example/openai", 0)])

    async def test_refusals(self):
        before = R.CFG["access_doc"]
        locked = await self.admin(unlock=False)
        r = await locked.post("/rotate/access", content=json.dumps({"action": "add_device", "device": "x"}),
                              headers=JSON)
        self.assertEqual((r.status_code, r.json()["reason"]), (401, "locked"))
        admin = await self.admin()
        r = await admin.post("/rotate/access", content=json.dumps({"action": "add_device", "device": "x"}),
                             headers=JSON | {"sec-fetch-site": "cross-site"})
        self.assertEqual(r.status_code, 403)
        r = await admin.post("/rotate/access", content=json.dumps({"action": "add_device", "device": "x"}))
        self.assertEqual(r.status_code, 403)
        # A device without the anthropic grant cannot reach the admin at all.
        await self.act(admin, {"action": "add_device", "device": "router-only", "providers": ["openrouter"]})
        other = self.client(R.CFG["access_doc"]["devices"]["router-only"]["key"])
        r = await other.post("/rotate/access", content=json.dumps({"action": "remove_device", "device": "laptop"}),
                             headers=JSON)
        self.assertEqual(r.status_code, 401)
        before = R.CFG["access_doc"]
        for body in ({"action": "add_device", "device": "two words"},
                     {"action": "add_device", "device": "../x"},
                     {"action": "add_device", "device": "laptop"},
                     {"action": "add_device", "device": "x", "providers": ["nope"]},
                     {"action": "add_device", "device": "x", "key": "chosen"},
                     {"action": "explode"},
                     {"action": "grant", "device": "nobody", "providers": ["openrouter"]},
                     {"action": "pin_account", "device": "laptop", "account": "nobody", "mode": "strict"},
                     {"action": "pin_account", "device": "laptop", "account": "sub", "mode": "loose"},
                     {"action": "add_api_key", "set": "bad set", "api_key": "k", "provider": "groq",
                      "upstream": "https://x.example", "secret": "fake-s"},
                     {"action": "add_api_key", "set": "s", "api_key": "k", "provider": "groq",
                      "upstream": "ftp://x.example", "secret": "fake-s"},
                     {"action": "add_api_key", "set": "s", "api_key": "k", "provider": "groq",
                      "upstream": "https://user@x.example", "secret": "fake-s"},
                     {"action": "add_api_key", "set": "s", "api_key": "k", "provider": "groq",
                      "upstream": "https://x.example", "secret": "has space"},
                     {"action": "add_api_key", "set": "s", "api_key": "k", "provider": "groq",
                      "upstream": "https://x.example"},
                     {"action": "add_device", "device": "x", "secret": "fake-s"},
                     {"action": "remove_api_key", "set": "router", "api_key": "router-one", "confirm": True},
                     {"action": "remove_api_key", "set": "router", "api_key": "nope", "confirm": True},
                     {"action": ["remove_device"], "device": "desk", "confirm": True},
                     {"action": "pin_key_set", "device": "laptop", "set": ["router"]},
                     {"action": "unpin_key_set", "device": "desk", "provider": ["openrouter"]},
                     {"action": "add_device", "device": 7},
                     {"action": "grant", "device": "laptop", "providers": "openrouter"},
                     {"action": "add_api_key", "set": "router", "api_key": "k", "position": "1", "secret": "fake-s"},
                     {"action": "pin_account", "device": "laptop", "account": {"a": 1}, "mode": "strict"}):
            answer = await self.act(admin, body, 400)
            self.assertNotIn("fake-s", json.dumps(answer))
        self.assertEqual(R.CFG["access_doc"], before)
        self.assertFalse((BASE / "api-keys" / "api-key.k.token").exists())
        self.assertFalse(any(secret in text for text in self.answers for secret in SECRETS))

    async def test_storage_failure_says_what_may_have_changed(self):
        admin = await self.admin()
        original = R.providers.write_private

        def failing(path, text, **kwargs):
            if path.name == "access.json":
                raise OSError(28, "No space left on device")
            return original(path, text, **kwargs)

        built, tables = [], R.access_tables

        def recording(*args):
            result = tables(*args)
            built.extend(result[2])
            return result

        with patch.object(R.providers, "write_private", failing), patch.object(R, "access_tables", recording), \
                redirect_stderr(io.StringIO()):
            answer = await self.act(admin, {"action": "add_api_key", "set": "router", "api_key": "router-one",
                                            "secret": "fake-secret-router-new", "confirm": True}, 500)
        self.assertEqual(answer["reason"], "storage")
        self.assertTrue(all(c.is_closed for c in built if c is not R.API_KEY_SETS["router"].client),
                        "the comparison clients are closed")
        self.assertNotIn("nothing changed", answer["error"])
        self.assertIn("may already", answer["error"])
        self.assertNotIn("fake-secret", json.dumps(answer))
        self.assertTrue(built)

    async def test_no_lockout_from_the_panel(self):
        admin = await self.admin()
        await self.act(admin, {"action": "grant", "device": "laptop", "providers": ["openrouter"]})
        for body in ({"action": "remove_device", "device": "laptop", "confirm": True},
                     {"action": "ungrant", "device": "laptop", "providers": ["anthropic"], "confirm": True}):
            answer = await self.act(admin, body, 409)
            self.assertEqual(answer["reason"], "own_device")
        await self.act(admin, {"action": "remove_device", "device": "pinned", "confirm": True})
        await self.act(admin, {"action": "ungrant", "device": "desk", "providers": ["anthropic"], "confirm": True})
        # A tailnet user: the last device with the anthropic grant stays.
        with patch.object(R, "PANEL_TAILNET", True):
            tailnet = httpx.AsyncClient(transport=httpx.ASGITransport(app=R.app), base_url="http://proxy",
                                        headers={"tailscale-user-login": "fake@example.com"})
            self.clients.append(tailnet)
            r = await tailnet.post("/rotate/unlock", content=json.dumps({"pin": PIN}), headers=JSON)
            self.assertEqual(r.status_code, 200)
            answer = await self.act(tailnet, {"action": "remove_device", "device": "laptop", "confirm": True}, 409)
            self.assertEqual(answer["reason"], "last_admin")
        self.assertIn("laptop", R.CFG["devices"])

    async def test_restart_answers_then_shuts_down(self):
        admin = await self.admin()
        shutdown = Mock()
        # An ordinary shell: a terminal run as a systemd user unit, or macOS Terminal's XPC_SERVICE_NAME.
        for shell in ({"INVOCATION_ID": "fake-terminal-unit"}, {"XPC_SERVICE_NAME": "0"},
                      {"XPC_SERVICE_NAME": "application.com.apple.Terminal.fake"}):
            with patch.dict(os.environ, shell), patch.object(R, "request_shutdown", shutdown):
                os.environ.pop("CLAUDE_ROTATE_SUPERVISOR", None)
                self.assertIs((await admin.get("/rotate/status")).json()["restart_available"], False, shell)
                r = await admin.post("/rotate/restart", content=b'{"confirm": true}', headers=JSON)
                self.assertEqual((r.status_code, r.json()["reason"]), (409, "no_supervisor"))
        shutdown.assert_not_called()
        with patch.dict(os.environ, {"XPC_SERVICE_NAME": "com.example.claude-rotate"}):
            self.assertIs((await admin.get("/rotate/status")).json()["restart_available"], True, "launchd, our label")
        with patch.dict(os.environ, {"CLAUDE_ROTATE_SUPERVISOR": "systemd"}), patch.object(R, "request_shutdown", shutdown):
            self.assertIs((await admin.get("/rotate/status")).json()["restart_available"], True)
            locked = self.client()
            r = await locked.post("/rotate/restart", content=b'{"confirm": true}', headers=JSON)
            self.assertEqual(r.status_code, 401)
            r = await admin.post("/rotate/restart", content=b"{}", headers=JSON)
            self.assertEqual((r.status_code, r.json()["reason"]), (400, "confirm"))
            r = await admin.post("/rotate/restart", content=b'{"confirm": true}',
                                 headers=JSON | {"sec-fetch-site": "cross-site"})
            self.assertEqual(r.status_code, 403)
            shutdown.assert_not_called()
            with redirect_stderr(io.StringIO()):
                r = await admin.post("/rotate/restart", content=b'{"confirm": true}', headers=JSON)
        self.assertEqual(r.json(), {"restarting": True})
        shutdown.assert_called_once_with()
        self.assertIn('"admin": "restart"', R.AUDIT_PATH.read_text())


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class RealRestart(unittest.TestCase):
    """A gateway process started from migrated files exits through its lifespan shutdown."""

    def test_restart_flushes_and_exits(self):
        base = Path(tempfile.mkdtemp())
        (base / "tokens").mkdir()
        (base / "tokens" / "sub.token").write_text("fake-subscription")
        (base / "api-keys").mkdir(mode=0o700)
        key_file = base / "api-keys" / "api-key.primary.token"
        key_file.write_text("fake-secret-primary")
        key_file.chmod(0o600)
        port = free_port()
        cfg = {"accounts": [{"name": "sub", "token_file": "tokens/sub.token"}], "port": port,
               "panel_pin_hash": pin_hash(iterations=100_000), "refresh_idle_s": 0}
        (base / "config.json").write_text(json.dumps(cfg))
        doc = {"version": 1, "devices": {"laptop": {"key": "fake-laptop-key", "api_key_pins": {
            "anthropic": "claude-paid"}, "providers": ["anthropic"]}},
               "api_key_sets": {"claude-paid": {"provider": "anthropic", "keys": ["primary"]}}}
        (base / "access.json").write_text(json.dumps(doc))
        env = dict(os.environ, CLAUDE_ROTATE_SUPERVISOR="systemd", CLAUDE_ROTATE_CONFIG=str(base / "config.json"),
                   CLAUDE_ROTATE_STATE=str(base / "state.json"), CLAUDE_ROTATE_AUDIT=str(base / "audit.jsonl"))
        # rotator's own uvicorn.run, with flush_state marking that the lifespan shutdown ran.
        runner = ("import sys, uvicorn; sys.path.insert(0, sys.argv[1]); import rotator as R\n"
                  "flush = R.flush_state\n"
                  "def marked():\n    open('flushed', 'w').close(); flush()\n"
                  "R.flush_state = marked\n"
                  "uvicorn.run(R.app, host='127.0.0.1', port=R.CFG['port'], log_level='warning')\n")
        proc = subprocess.Popen([sys.executable, "-c", runner, str(ROOT)], env=env, cwd=base,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            url = f"http://127.0.0.1:{port}"
            auth = {"Authorization": "Bearer fake-laptop-key"}
            for _ in range(100):
                try:
                    with urllib.request.urlopen(urllib.request.Request(url + "/rotate/status", headers=auth),
                                                timeout=2) as answer:
                        status = json.load(answer)
                    break
                except OSError:
                    time.sleep(0.1)
            else:
                self.fail("the gateway did not start: " + proc.stderr.read())
            self.assertEqual(status["api_key_sets"]["claude-paid"]["state"], "ok")
            with httpx.Client(base_url=url, headers=auth | JSON) as client:
                self.assertEqual(client.post("/rotate/unlock", content=json.dumps({"pin": PIN})).status_code, 200)
                r = client.post("/rotate/restart", content=b'{"confirm": true}')
                self.assertEqual(r.json(), {"restarting": True})
            proc.wait(timeout=20)
        finally:
            proc.kill()
            proc.wait()
        self.assertIn("restart requested", proc.stderr.read())
        self.assertTrue((base / "flushed").exists())


if __name__ == "__main__":
    unittest.main(verbosity=1)
