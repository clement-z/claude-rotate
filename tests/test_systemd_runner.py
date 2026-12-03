"""Real local sockets verify readiness, watchdog notifications and shutdown."""
import asyncio
import importlib.util
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import uvicorn

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location('systemd_runner', ROOT / 'deploy/systemd_runner.py')
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)


class StartupTests(unittest.TestCase):
    def test_check_uses_gateway_validation_without_opening_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / "config.json"
            state = root / "state.json"
            state.mkdir()  # A normal state load must fail.
            (root / "fake-account").write_text("fake")
            cfg = {"accounts": [{"name": "fixture", "token_file": "fake-account"}],
                   "devices": {"test": "fake-device"}, "refresh_idle_s": 0}
            env = dict(os.environ, CLAUDE_ROTATE_CONFIG=str(config), CLAUDE_ROTATE_STATE=str(state),
                       CLAUDE_ROTATE_AUDIT=str(root / "audit.jsonl"))
            for edits, error in (({}, None), ({"max_image_request_bytes": 0}, "max_image_request_bytes"),
                                 ({"providers": {"other": {"kind": "invalid"}}}, "kind must be"),
                                 ({"port": "not a port"}, "port must be")):
                with self.subTest(edits=edits):
                    config.write_text(json.dumps(cfg | edits))
                    result = subprocess.run([sys.executable, str(ROOT / "rotator.py"), "--check-config"],
                                            env=env, capture_output=True, text=True, timeout=10)
                    self.assertEqual(result.returncode, 1 if error else 0, result.stderr)
                    if error:
                        self.assertIn(error, result.stderr)
                    self.assertNotIn("state.json", result.stderr)
                    self.assertTrue(state.is_dir())

    def test_check_constructs_providers_without_touching_state(self):
        # Stands in for validation that lives in a provider constructor.
        check = (
            "import runpy, sys, providers\n"
            "def reject(self, name, spec, state_dir):\n"
            "    raise SystemExit(f'providers entry {name}: rejected by its constructor')\n"
            "providers.OpenAISiwc.__init__ = reject\n"
            "sys.argv = ['rotator.py', '--check-config']\n"
            "runpy.run_path('rotator.py', run_name='__main__')\n")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / "config.json"
            state = root / "state.json"
            state.mkdir()  # A normal state load must fail.
            (root / "fake-account").write_text("fake")
            config.write_text(json.dumps({"accounts": [{"name": "fixture", "token_file": "fake-account"}],
                                          "devices": {"test": "fake-device"}, "refresh_idle_s": 0,
                                          "providers": {"chatgpt": {"kind": "openai-siwc", "images": True}}}))
            env = dict(os.environ, CLAUDE_ROTATE_CONFIG=str(config), CLAUDE_ROTATE_STATE=str(state),
                       CLAUDE_ROTATE_AUDIT=str(root / "audit.jsonl"))
            result = subprocess.run([sys.executable, "-c", check], cwd=ROOT, env=env,
                                    capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertIn("rejected by its constructor", result.stderr)
            result = subprocess.run([sys.executable, str(ROOT / "rotator.py"), "--check-config"],
                                    env=env, capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(sorted(p.name for p in root.iterdir()), ["config.json", "fake-account", "state.json"])
            self.assertTrue(state.is_dir())

    def test_runner_records_the_last_start_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / "config.json"
            config.write_text(json.dumps({
                "accounts": [{"name": "fixture", "token_file": "unused", "weight": 0}],
                "devices": {"test": "fake-device"},
            }))
            env = dict(os.environ, CLAUDE_ROTATE_CONFIG=str(config),
                       CLAUDE_ROTATE_STATE=str(root / "state.json"), CLAUDE_ROTATE_AUDIT=str(root / "audit.jsonl"))
            result = subprocess.run([sys.executable, str(ROOT / "deploy/systemd_runner.py")], env=env,
                                    capture_output=True, text=True, timeout=10)
            self.assertNotEqual(result.returncode, 0)
            error_path = root / "startup_error.json"
            self.assertTrue(error_path.is_file(), result.stderr)
            error = json.loads(error_path.read_text())
            self.assertIn("weight must be a number > 0", error["message"])
            self.assertGreater(error["at"], 0)
            self.assertEqual(error_path.stat().st_mode & 0o777, 0o600)

    def test_startup_errors_identify_config_fields_without_echoing_values(self):
        marker = "fake-secret-never-log-this"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "fake-account").write_text("fake")
            config = root / "config.json"
            cfg = {"accounts": [{"name": "fixture", "token_file": "fake-account"}],
                   "devices": {"test": "fake-device"}}
            env = dict(os.environ, CLAUDE_ROTATE_CONFIG=str(config), CLAUDE_ROTATE_STATE=str(root / "state.json"),
                       CLAUDE_ROTATE_AUDIT=str(root / "audit.jsonl"))
            for edits, field in (
                    ({"devices": {"test": {"key": "fake-device", "providers": [marker]}}}, "providers"),
                    ({"devices": {marker: {"key": "fake-device"}}}, "devices"),
                    ({"providers": {marker + "!": {"kind": "openai-siwc"}}}, "provider name"),
                    ({"providers": {"fixture": {"kind": "openai-siwc", marker: True}}}, "unknown key"),
                    ({"accounts": [{"name": marker, "token_file": "fake-account", "weight": 0}]}, "weight"),
                    ({"accounts": [{"name": "fixture", "token_file": marker}]}, "token_file"),
                    ({"api_key_sets": {marker: {"provider": "v1", "keys": ["fixture"]}}}, "api_key_sets entry 1"),
                    ({"providers": {marker: {"kind": "openai-siwc", "model_variants": "fixture"}}},
                     "providers entry 1: model_variants"),
                    ({"providers": {marker: {"kind": "openai-siwc", "model_variants": [
                        {"slug": "fixture-1m", "base": "fixture", "context_window": 0, "display_suffix": " x"}]}}},
                     "providers entry 1: model_variants[0]")):
                with self.subTest(field=field):
                    config.write_text(json.dumps(cfg | edits))
                    result = subprocess.run([sys.executable, str(ROOT / "deploy/systemd_runner.py")], env=env,
                                            capture_output=True, text=True, timeout=10)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertNotIn(marker, result.stdout + result.stderr)
                    message = json.loads((root / "startup_error.json").read_text())["message"]
                    self.assertNotIn(marker, message)
                    self.assertIn(field, message)


# Runs the runner against a stand-in application whose lifespan startup takes
# argv[2] seconds. A no-op SIGTERM handler keeps uvicorn's re-raised signal from
# killing the process, so the test sees what run() itself does after a stop.
STAND_IN = r'''
import asyncio, importlib.util, signal, sys, types
spec = importlib.util.spec_from_file_location("systemd_runner", sys.argv[1])
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)

async def app(scope, receive, send):
    await receive()
    print("lifespan", flush=True)
    await asyncio.sleep(float(sys.argv[2]))
    await send({"type": "lifespan.startup.complete"})
    await receive()
    await send({"type": "lifespan.shutdown.complete"})

sys.modules["rotator"] = types.SimpleNamespace(CFG={"port": 0}, app=app)
signal.signal(signal.SIGTERM, lambda *_: None)
asyncio.run(runner.run())
'''


# The runner under a fake systemd watchdog, serving an app that blocks its event loop
# for argv[2] seconds on each request.
BLOCKING_APP = r'''
import asyncio, importlib.util, sys, time, types
spec = importlib.util.spec_from_file_location("systemd_runner", sys.argv[1])
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)

def stalled_handler(seconds):
    time.sleep(seconds)

async def app(scope, receive, send):
    if scope["type"] == "lifespan":
        await receive()
        await send({"type": "lifespan.startup.complete"})
        await receive()
        await send({"type": "lifespan.shutdown.complete"})
        return
    stalled_handler(float(sys.argv[2]))
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b"ok"})

sys.modules["rotator"] = types.SimpleNamespace(CFG={"port": int(sys.argv[3])}, app=app)
asyncio.run(runner.run())
'''


class StallDumpTests(unittest.TestCase):
    def run_blocking(self, block_s, watchdog=True):
        """Starts the runner, sends one request that blocks the loop for block_s, waits,
        stops it and returns its stderr."""
        with tempfile.TemporaryDirectory() as tmp:
            address = str(Path(tmp) / "notify")
            with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as receiver, socket.socket() as probe:
                receiver.bind(address)
                receiver.settimeout(10)
                probe.bind(("127.0.0.1", 0))
                port = probe.getsockname()[1]
                probe.close()
                env = dict(os.environ, CLAUDE_ROTATE_STATE=str(Path(tmp) / "state.json"),
                           CLAUDE_ROTATE_STALL_DUMP_S="1")
                if watchdog:
                    env.update(NOTIFY_SOCKET=address, WATCHDOG_USEC="30000000")
                else:
                    env.pop("NOTIFY_SOCKET", None)
                proc = subprocess.Popen([sys.executable, "-I", "-c", BLOCKING_APP,
                                         str(ROOT / "deploy/systemd_runner.py"), str(block_s), str(port)],
                                        env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                try:
                    if watchdog:
                        self.assertEqual(receiver.recv(1024), b"READY=1")
                    for _ in range(100):
                        try:
                            client = socket.create_connection(("127.0.0.1", port), timeout=10)
                            break
                        except ConnectionRefusedError:
                            time.sleep(0.05)
                    with client:
                        client.sendall(b"GET / HTTP/1.1\r\nHost: test\r\nConnection: close\r\n\r\n")
                        self.assertIn(b"200 OK", client.recv(1024))
                    time.sleep(2)  # an armed but unfired dump would fire by now
                    proc.send_signal(signal.SIGTERM)
                    _, stderr = proc.communicate(timeout=10)
                finally:
                    proc.kill()
                    proc.wait()
                return stderr

    def test_a_loop_stall_under_the_watchdog_dumps_every_thread(self):
        stderr = self.run_blocking(3)
        self.assertIn("Timeout (0:00:01)!", stderr)
        self.assertIn("most recent call first", stderr)
        self.assertIn("stalled_handler", stderr, "the dump names the function that blocks the loop")
        self.assertEqual(stderr.count("Timeout ("), 1, "one dump per stall")

    def test_a_healthy_loop_and_a_clean_stop_dump_nothing(self):
        stderr = self.run_blocking(0)
        self.assertNotIn("Timeout (", stderr)
        self.assertNotIn("most recent call first", stderr)

    def test_no_dump_without_the_systemd_watchdog(self):
        stderr = self.run_blocking(3, watchdog=False)
        self.assertNotIn("Timeout (", stderr)

    def test_the_timeout_setting(self):
        with patch.dict(os.environ):
            os.environ.pop("CLAUDE_ROTATE_STALL_DUMP_S", None)
            self.assertEqual(runner.stall_dump_timeout(), 20.0)
            for value, expected in (("5", 5.0), ("0.5", 0.5), ("0", None), ("off", 20.0), ("-1", 20.0)):
                os.environ["CLAUDE_ROTATE_STALL_DUMP_S"] = value
                self.assertEqual(runner.stall_dump_timeout(), expected, value)


class StopBeforeReadyTests(unittest.TestCase):
    def test_a_stop_during_startup_is_not_a_start_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = dict(os.environ, CLAUDE_ROTATE_STATE=str(root / "state.json"))
            env.pop("NOTIFY_SOCKET", None)
            proc = subprocess.Popen([sys.executable, "-I", "-c", STAND_IN, str(ROOT / "deploy/systemd_runner.py"), "2"],
                                    env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            try:
                self.assertEqual(proc.stdout.readline().strip(), "lifespan")
                proc.send_signal(signal.SIGTERM)
                _, stderr = proc.communicate(timeout=10)
            finally:
                proc.kill()
                proc.wait()
            self.assertEqual(proc.returncode, 0, stderr)
            self.assertFalse((root / "startup_error.json").exists())


class RunnerTests(unittest.IsolatedAsyncioTestCase):
    async def test_readiness_clears_the_last_start_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            error_path = Path(tmp) / "startup_error.json"
            error_path.write_text(json.dumps({"at": 1, "message": "an earlier failure"}))

            async def app(scope, receive, send):
                pass

            sock = socket.socket()
            sock.bind(("127.0.0.1", 0))
            server = runner.SystemdServer(uvicorn.Config(app, log_level="error", lifespan="off"),
                                          runner.SystemdNotifier())
            with patch.dict(os.environ, {"CLAUDE_ROTATE_STATE": str(Path(tmp) / "state.json")}):
                task = asyncio.create_task(server.serve(sockets=[sock]))
                try:
                    while not server.ready:
                        await asyncio.sleep(0.01)
                    self.assertFalse(error_path.exists())
                finally:
                    server.should_exit = True
                    await asyncio.wait_for(task, 3)

    async def test_ready_watchdog_and_stopping(self):
        with tempfile.TemporaryDirectory() as tmp:
            address = str(Path(tmp) / 'notify')
            with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as receiver:
                receiver.bind(address)
                receiver.setblocking(False)
                with patch.dict(os.environ, {'NOTIFY_SOCKET': address, 'WATCHDOG_USEC': '300000',
                                             'WATCHDOG_PID': str(os.getpid())}):
                    notifier = runner.SystemdNotifier()
                async def app(scope, receive, send):
                    await send({'type': 'http.response.start', 'status': 200, 'headers': []})
                    await send({'type': 'http.response.body', 'body': b'ok'})
                sock = socket.socket()
                sock.bind(('127.0.0.1', 0))
                port = sock.getsockname()[1]
                server = runner.SystemdServer(uvicorn.Config(app, log_level='error', lifespan='off'), notifier)
                # The notifier reads watchdog environment at server startup.
                with patch.dict(os.environ, {'WATCHDOG_USEC': '300000', 'WATCHDOG_PID': str(os.getpid())}):
                    task = asyncio.create_task(server.serve(sockets=[sock]))
                    loop = asyncio.get_running_loop()
                    try:
                        ready = await asyncio.wait_for(loop.sock_recv(receiver, 1024), 3)
                        self.assertEqual(ready, b'READY=1')
                        self.assertTrue(server.started)
                        reader, writer = await asyncio.open_connection('127.0.0.1', port)
                        writer.write(b'GET / HTTP/1.1\r\nHost: test\r\nConnection: close\r\n\r\n')
                        await writer.drain()
                        self.assertIn(b'200 OK', await reader.read())
                        writer.close()
                        await writer.wait_closed()
                        self.assertEqual(await asyncio.wait_for(loop.sock_recv(receiver, 1024), 2), b'WATCHDOG=1')
                    finally:
                        server.should_exit = True
                        await asyncio.wait_for(task, 3)
                    notifications = []
                    while True:
                        try:
                            notifications.append(receiver.recv(1024))
                        except BlockingIOError:
                            break
                    self.assertIn(b'STOPPING=1', notifications)

    async def test_abstract_socket_and_wrong_pid(self):
        address = '\0claude-rotate-test-' + str(os.getpid())
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as receiver:
            receiver.bind(address)
            receiver.settimeout(1)
            with patch.dict(os.environ, {'NOTIFY_SOCKET': '@' + address[1:], 'WATCHDOG_USEC': '300000',
                                         'WATCHDOG_PID': str(os.getpid() + 1)}):
                notifier = runner.SystemdNotifier()
                self.assertIsNone(notifier.watchdog_interval())
                notifier.notify('READY=1')
            self.assertEqual(receiver.recv(1024), b'READY=1')


class ConcurrencyTests(unittest.IsolatedAsyncioTestCase):
    async def test_uvicorn_guard_leaves_room_above_admission_limit(self):
        # Uvicorn counts connections, idle keep-alive ones included: its guard must sit
        # above the proxy's admission limit, or its plain 503s come first.
        unit = (Path(__file__).resolve().parent.parent / 'deploy/claude-rotate.service').read_text()
        admission = int(unit.split('CLAUDE_ROTATE_MAX_CONCURRENT_REQUESTS=')[1].split()[0])
        seen = {}

        class FakeServer:
            ready = True

            def __init__(self, config, notifier):
                seen['config'] = config

            async def serve(self):
                pass

        fake = type(sys)('rotator')
        fake.CFG, fake.app = {}, object()
        with patch.dict(sys.modules, {'rotator': fake}), patch.object(runner, 'SystemdServer', FakeServer):
            await runner.run()
        self.assertEqual(seen['config'].limit_concurrency, runner.LIMIT_CONCURRENCY)
        self.assertEqual(admission, 48)
        self.assertGreaterEqual(runner.LIMIT_CONCURRENCY, 64 + 32)

    async def test_runner_tells_the_app_systemd_will_restart_it(self):
        seen = {}

        class FakeServer:
            ready = True

            def __init__(self, config, notifier):
                pass

            async def serve(self):
                pass

        class Rotator(type(sys)):
            def __getattr__(self, name):  # read at import, as rotator.restart_available() would
                seen['supervisor'] = os.environ.get('CLAUDE_ROTATE_SUPERVISOR')
                return {} if name == 'CFG' else object()

        for notify, expected in (('/run/systemd/notify', 'systemd'), (None, None)):
            with patch.dict(os.environ), patch.dict(sys.modules, {'rotator': Rotator('rotator')}), \
                    patch.object(runner, 'SystemdServer', FakeServer):
                os.environ.pop('CLAUDE_ROTATE_SUPERVISOR', None)
                os.environ.pop('NOTIFY_SOCKET', None)
                if notify:
                    os.environ['NOTIFY_SOCKET'] = notify
                await runner.run()
            self.assertEqual(seen['supervisor'], expected, 'only under systemd (NOTIFY_SOCKET)')


if __name__ == '__main__':
    unittest.main()
