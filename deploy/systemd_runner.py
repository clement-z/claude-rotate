"""Single-process uvicorn runner with systemd readiness and loop liveness.

Uses only the standard library plus the application's existing uvicorn dependency.
No config or application is imported until main(), so this module is inspectable
without reading credentials. Access logging stays disabled: URLs may hold keys.
"""

import asyncio
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time

import uvicorn


class SystemdNotifier:
    def __init__(self):
        address = os.environ.get("NOTIFY_SOCKET")
        self.address = ("\0" + address[1:]) if address and address.startswith("@") else address

    def notify(self, message):
        if self.address is None:
            return
        # Each small datagram has its own socket. Never block the ASGI loop on a
        # full notification queue; failure exits and lets systemd restart us.
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
            sock.setblocking(False)
            sock.sendto(message.encode("utf-8"), self.address)

    def watchdog_interval(self):
        if not self.address:
            return None
        usec = int(os.environ.get("WATCHDOG_USEC", "0"))
        watchpid = os.environ.get("WATCHDOG_PID")
        if usec <= 0 or (watchpid is not None and int(watchpid) != os.getpid()):
            return None
        return usec / 3_000_000  # Three opportunities per watchdog period.


class SystemdServer(uvicorn.Server):
    def __init__(self, config, notifier):
        super().__init__(config)
        self.notifier = notifier
        self.watchdog_interval = None
        self.next_watchdog = 0.0
        self.ready = False
        self.stop_requested = False

    def handle_exit(self, sig, frame):
        # A stop before readiness is an operator action, not a start failure.
        self.stop_requested = True
        super().handle_exit(sig, frame)

    async def startup(self, sockets=None):
        await super().startup(sockets=sockets)
        if self.started and not self.should_exit:
            self.watchdog_interval = self.notifier.watchdog_interval()
            self.notifier.notify("READY=1")
            self.ready = True
            clear_start_error(Path(__file__).resolve().parent.parent)

    async def on_tick(self, counter):
        # uvicorn calls this from its own main loop. A blocked ASGI loop stops
        # these notifications too; there is no thread or extra task to outlive it.
        should_exit = await super().on_tick(counter)
        if should_exit:
            return True
        now = asyncio.get_running_loop().time()
        if self.watchdog_interval is not None and now >= self.next_watchdog:
            self.notifier.notify("WATCHDOG=1")
            self.next_watchdog = now + self.watchdog_interval
        return False

    async def shutdown(self, sockets=None):
        self.notifier.notify("STOPPING=1")
        self.watchdog_interval = None
        await super().shutdown(sockets=sockets)


# Uvicorn's own guard counts open connections, idle keep-alive ones included, and
# answers 503 above it. It sits above the proxy's admission limit (48 by default,
# 64 at most without raising this) so that limit is the one that applies, with room
# left for keep-alive, the panel and the admin routes.
LIMIT_CONCURRENCY = 96


async def run():
    # An absolute script path puts deploy/, not the application root, on sys.path.
    root = Path(__file__).resolve().parent.parent
    sys.path.insert(0, str(root))
    server = None
    try:
        # Under systemd (it passes NOTIFY_SOCKET to this Type=notify unit) Restart=always brings
        # the process back, so the panel may offer a restart.
        if os.environ.get("NOTIFY_SOCKET"):
            os.environ["CLAUDE_ROTATE_SUPERVISOR"] = "systemd"
        from rotator import CFG, app

        config = uvicorn.Config(
            app,
            host=CFG.get("bind", "127.0.0.1"),
            port=CFG.get("port", 8484),
            loop="asyncio",
            http="h11",
            workers=1,
            limit_concurrency=LIMIT_CONCURRENCY,
            access_log=False,
            log_level="warning",
            timeout_graceful_shutdown=30,
        )
        server = SystemdServer(config, SystemdNotifier())
        await server.serve()
        if not server.ready and not server.stop_requested:
            raise SystemExit("uvicorn stopped before reporting readiness")
    except (SystemExit, Exception) as exc:
        if server is None or not (server.ready or server.stop_requested):
            record_start_error(root, exc)
        raise


def start_error_path(root):
    return Path(os.environ.get("CLAUDE_ROTATE_STATE", root / "state.json")).with_name("startup_error.json")


def clear_start_error(root):
    try:
        start_error_path(root).unlink(missing_ok=True)
    except OSError as error:
        print(f"warning: could not clear the last startup error ({type(error).__name__})", file=sys.stderr)


def record_start_error(root, exc):
    # Configuration messages are explicit exits. Leave unexpected exception details in the journal.
    message = exc.code if isinstance(exc, SystemExit) and isinstance(exc.code, str) else (
        f"{type(exc).__name__} during startup. See the service journal.")
    path = start_error_path(root)
    try:
        from providers import write_private

        write_private(path, json.dumps({"at": time.time(), "message": message[:512]}), backup=False)
    except (OSError, ImportError) as error:
        print(f"warning: could not save startup error ({type(error).__name__})", file=sys.stderr)


def check_unit_config(incomplete=False):
    root = Path(__file__).resolve().parent.parent
    manager = "org.freedesktop.systemd1"

    def property_value(*args):
        data = subprocess.check_output(["busctl", "--json=short", *args], text=True)
        return json.loads(data)["data"]

    try:
        path, = property_value("call", manager, "/org/freedesktop/systemd1", manager + ".Manager",
                               "LoadUnit", "s", "claude-rotate.service")

        def service_setting(name):
            return property_value("get-property", manager, path, manager + ".Service", name)

        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", prefix="claude-rotate-check-") as env:
            for assignment in service_setting("Environment"):
                name, value = assignment.split("=", 1)
                value = value.replace("\\", "\\\\").replace('"', '\\"')
                env.write(f'{name}="{value}"\n')
            env.flush()
            # Let systemd apply its normal file precedence and final environment removals.
            properties = [f"EnvironmentFile={env.name}"]
            properties.extend(f"EnvironmentFile={'-' if optional else ''}{file}"
                              for file, optional in service_setting("EnvironmentFiles"))
            for name in ("PassEnvironment", "UnsetEnvironment"):
                properties.append(f"{name}=" + " ".join(json.dumps(item, ensure_ascii=False)
                                                         for item in service_setting(name)))
            return subprocess.call(["systemd-run", "--quiet", "--wait", "--pipe", "--collect",
                                    "--uid=claude-rotate", f"--working-directory={root}",
                                    "--property=RuntimeMaxSec=30s", *["--property=" + p for p in properties],
                                    sys.executable, "-B", str(root / "rotator.py"), "--check-config",
                                    *(["--incomplete"] if incomplete else [])])
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        # Exit 2: the environment could not be read, which is not a configuration error.
        print("could not check the effective systemd service environment", file=sys.stderr)
        return 2


if __name__ == "__main__":
    if sys.argv[1:] in (["--check-unit"], ["--check-unit", "--incomplete"]):
        sys.exit(check_unit_config(incomplete=sys.argv[2:] == ["--incomplete"]))
    asyncio.run(run())
