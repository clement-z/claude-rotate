"""Load test, not part of run_all: Codex clients generating images continuously
through a gateway run like production, against a fake upstream on 127.0.0.1.

Each client loops: a streamed /openai/v1/responses with the image_generation tool
(partial_image events carrying multi-MB base64 lines, response.output_item.done with
the image, response.completed with the whole response and its usage), then a
non-streamed /v1/images/generations answer just under max_response_bytes, alternating
between a provider with "images": true (relayed from the ChatGPT backend) and one
without (buffered by the gateway). Each request carries the client's earlier images
as input_image data URLs, so bodies grow until --max-body-mib, then start over. A
503 is sent again after its Retry-After, as Codex retries; after 4 retries (Codex's
request_max_retries) the turn counts as failed.
Optional --claude clients send large streamed /v1/messages requests.

The gateway runs deploy/systemd_runner.py with the Debian unit's environment, pinned
to CPU 0 (taskset), in a user scope with the unit's MemoryHigh, MemoryMax and
MemorySwapMax when `systemd-run --user --scope` works (else RSS only; --cpu-quota
adds a CPUQuota to stand for a slower CPU), under a fake systemd watchdog so the
stall dump is armed. The fake upstream speaks TLS with a throwaway certificate, as
the real ones do (the gateway then reads at most a 16 KiB record at a time and
encrypts what it sends); --no-tls for plain HTTP. It and the clients run on the
other CPUs. A bootstrap in the gateway process rewrites every outgoing httpx request
to the fake upstream: nothing can reach a real endpoint. Config, tokens and
credentials are fake files in a temporary directory, left there with the audit log.

Reported: completed and failed turns and when the last large body (over 1 MiB) was
admitted, so refusals that never end show; the event loop's lag (an in-process sampler, enabled only by this script,
and a probe request every 0.5 s), the gap between watchdog pings, peak RSS, the
cgroup's memory.peak, memory.events and memory.pressure, memory and glibc's heap
(mallinfo2) 5 s after the clients stop, CPU time, the stall dumps
in the gateway's stderr, and every answer's status by kind.

  python3 tests/load_images.py --clients 4 --duration 300
  python3 tests/load_images.py --root /path/to/other/checkout ...   # e.g. an older commit

Needs the gateway's dependencies (run it with the deployment's or a dev venv's python).
Exit status 0 unless the gateway failed to start; the numbers are the result.
"""
import argparse
import asyncio
import base64
import collections
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time

HERE = Path(__file__).resolve()
UNIT = HERE.parent.parent / "deploy" / "claude-rotate.service"
DESK = "dev-load-fake-key"
B64 = base64.b64encode(os.urandom(3 * 2**20)).decode()  # 4 MiB of base64, sliced to size


def b64(mib: float) -> str:
    n = int(mib * 2**20)
    return (B64 * (n // len(B64) + 1))[:n]


def unit_settings():
    env, limits = {}, {}
    for line in UNIT.read_text().splitlines():
        if line.startswith("Environment="):
            name, _, value = line[len("Environment="):].partition("=")
            if name not in ("CLAUDE_ROTATE_CONFIG", "CLAUDE_ROTATE_STATE", "CLAUDE_ROTATE_AUDIT"):
                env[name] = value
        elif line.startswith(("MemoryHigh=", "MemoryMax=", "MemorySwapMax=", "WatchdogSec=")):
            name, _, value = line.partition("=")
            limits[name] = value
    return env, limits


# --- fake upstream (--role upstream) ---

def sse(event: dict) -> bytes:
    return f"event: {event['type']}\ndata: {json.dumps(event, separators=(',', ':'))}\n\n".encode()


class Upstream:
    def __init__(self, args):
        self.args = args
        self.partial, self.image = b64(args.partial_mib), b64(args.image_mib)
        self.served = collections.Counter()

    async def handle(self, reader, writer):
        try:
            while True:
                line = await reader.readline()
                if not line:
                    return
                method, target, _ = line.decode().split(" ", 2)
                headers = {}
                while (header := await reader.readline()) not in (b"\r\n", b"\n", b""):
                    name, _, value = header.decode().partition(":")
                    headers[name.strip().lower()] = value.strip()
                if headers.get("transfer-encoding", "").lower() == "chunked":
                    while size := int((await reader.readline()).split(b";")[0], 16):
                        await reader.readexactly(size + 2)
                    await reader.readline()
                else:
                    await reader.readexactly(int(headers.get("content-length", "0")))
                host = headers.get("host", "").split(":")[0]
                self.served[f"{host} {method} {target}"] += 1
                await self.answer(writer, host, method, target.split("?")[0])
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        finally:
            writer.close()

    async def send(self, writer, status, ctype, body: bytes, extra=""):
        writer.write(f"HTTP/1.1 {status}\r\ncontent-type: {ctype}\r\ncontent-length: {len(body)}\r\n{extra}\r\n"
                     .encode())
        for i in range(0, len(body), self.args.chunk_kib * 1024):
            writer.write(body[i:i + self.args.chunk_kib * 1024])
            await writer.drain()

    async def stream(self, writer, pieces, extra=""):
        """pieces: bytes to send, or a float to sleep; sent chunked in --chunk-kib writes."""
        writer.write(f"HTTP/1.1 200 OK\r\ncontent-type: text/event-stream\r\ntransfer-encoding: chunked\r\n{extra}\r\n"
                     .encode())
        size = self.args.chunk_kib * 1024
        for piece in pieces:
            if isinstance(piece, float):
                await asyncio.sleep(piece)
                continue
            for i in range(0, len(piece), size):
                part = piece[i:i + size]
                writer.write(b"%x\r\n%s\r\n" % (len(part), part))
                await writer.drain()
        writer.write(b"0\r\n\r\n")
        await writer.drain()

    async def answer(self, writer, host, method, path):
        a = self.args
        if host == "api.openai.com" and path == "/v1/responses":
            step = a.gen_s / (a.partials + 2)
            item = {"type": "image_generation_call", "id": "ig_load", "status": "completed",
                    "revised_prompt": "a fox", "result": self.image}
            usage = {"input_tokens": 12000, "input_tokens_details": {"cached_tokens": 8000},
                     "output_tokens": 300, "output_tokens_details": {"reasoning_tokens": 100}}
            pieces = [sse({"type": "response.created", "response": {"id": "resp_load", "status": "in_progress"}}),
                      sse({"type": "response.output_item.added", "output_index": 0,
                           "item": {"type": "image_generation_call", "id": "ig_load", "status": "in_progress"}})]
            for i in range(a.partials):
                pieces += [step, sse({"type": "response.image_generation_call.partial_image", "output_index": 0,
                                      "item_id": "ig_load", "partial_image_index": i,
                                      "partial_image_b64": self.partial})]
            pieces += [step, sse({"type": "response.output_item.done", "output_index": 0, "item": item}),
                       sse({"type": "response.completed", "response": {
                           "id": "resp_load", "status": "completed", "model": "gpt-5.1-codex",
                           "output": [item, {"type": "message", "role": "assistant",
                                             "content": [{"type": "output_text", "text": "Here it is."}]}],
                           "usage": usage}})]
            await self.stream(writer, pieces)
        elif path.endswith("/images/generations"):
            await asyncio.sleep(a.gen_s / 2)
            pad = int(a.images_answer_mib * 2**20) - 200
            await self.send(writer, "200 OK", "application/json", json.dumps({
                "created": int(time.time()), "data": [{"b64_json": b64(pad / 2**20)}],
                "usage": {"input_tokens": 50, "output_tokens": 4000, "total_tokens": 4050}}).encode())
        elif host == "api.anthropic.com" and path == "/v1/messages":
            limits = ("anthropic-ratelimit-unified-status: allowed\r\n"
                      "anthropic-ratelimit-unified-5h-utilization: 0.1\r\n"
                      "anthropic-ratelimit-unified-7d-utilization: 0.1\r\n"
                      f"anthropic-ratelimit-unified-5h-reset: {int(time.time()) + 3600}\r\n"
                      f"anthropic-ratelimit-unified-7d-reset: {int(time.time()) + 86400}\r\n")
            text = [sse({"type": "content_block_delta", "index": 0,
                         "delta": {"type": "text_delta", "text": "word " * 20}}) for _ in range(40)]
            pieces = [sse({"type": "message_start", "message": {"id": "msg_load", "type": "message",
                                                                 "usage": {"input_tokens": 90000,
                                                                           "cache_read_input_tokens": 80000,
                                                                           "output_tokens": 1}}})]
            for i, event in enumerate(text):
                pieces += [a.gen_s / 40, event]
            pieces += [sse({"type": "message_delta", "usage": {"output_tokens": 800}}),
                       sse({"type": "message_stop"})]
            await self.stream(writer, pieces, limits)
        else:  # usage polls and anything else: a small JSON answer
            await self.send(writer, "200 OK", "application/json", b"{}")


async def upstream_main(args):
    upstream = Upstream(args)
    context = None
    if args.tls_dir:
        import ssl
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(Path(args.tls_dir) / "cert.pem", Path(args.tls_dir) / "key.pem")
    server = await asyncio.start_server(upstream.handle, "127.0.0.1", args.upstream_port, limit=2**20, ssl=context)
    async with server:
        await server.serve_forever()


# --- gateway bootstrap (--role gateway) ---

def gateway_main(args):
    import httpx

    port = args.upstream_port

    scheme = "https" if os.environ.get("SSL_CERT_FILE") else "http"

    def redirect(request):
        # Every outgoing request goes to the fake upstream; Host keeps the original name.
        request.url = request.url.copy_with(scheme=scheme, host="127.0.0.1", port=port)

    async_send, sync_send = httpx.AsyncHTTPTransport.handle_async_request, httpx.HTTPTransport.handle_request

    async def handle_async(self, request):
        redirect(request)
        return await async_send(self, request)

    def handle(self, request):
        redirect(request)
        return sync_send(self, request)

    httpx.AsyncHTTPTransport.handle_async_request = handle_async
    httpx.HTTPTransport.handle_request = handle

    import importlib.util
    spec = importlib.util.spec_from_file_location("systemd_runner", Path(args.root) / "deploy/systemd_runner.py")
    runner = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(runner)
    startup = runner.SystemdServer.startup

    import ctypes

    class MallInfo2(ctypes.Structure):
        _fields_ = [(name, ctypes.c_size_t) for name in (
            "arena", "ordblks", "smblks", "hblks", "hblkhd", "usmblks", "fsmblks", "uordblks", "fordblks",
            "keepcost")]

    try:
        mallinfo2 = ctypes.CDLL(None).mallinfo2
        mallinfo2.restype = MallInfo2
    except (OSError, AttributeError):
        mallinfo2 = None

    def heap():
        """glibc's heap in MiB: in use, free but kept, and mmapped blocks."""
        if mallinfo2 is None:
            return None
        info = mallinfo2()
        return {"in_use_mib": round(info.uordblks / 2**20, 1), "free_kept_mib": round(info.fordblks / 2**20, 1),
                "mmapped_mib": round(info.hblkhd / 2**20, 1)}

    if args.tracemalloc:
        import tracemalloc
        tracemalloc.start(8)

    def trace_peak(best=[0]):
        """At a new high of traced memory, the top allocation sites to tracemalloc.txt."""
        current = tracemalloc.get_traced_memory()[0]
        if current <= best[0] * 1.05:
            return
        best[0] = current
        stats = tracemalloc.take_snapshot().statistics("traceback")[:15]
        lines = [f"traced {current / 2**20:.0f} MiB at {time.strftime('%H:%M:%S')}"]
        for stat in stats:
            lines.append(f"\n{stat.size / 2**20:.1f} MiB in {stat.count} blocks")
            lines += [f"  {frame.filename.rsplit('/', 2)[-1]}:{frame.lineno}" for frame in stat.traceback]
        Path(args.lag_file).with_name("tracemalloc.txt").write_text("\n".join(lines) + "\n")

    async def sample(path: Path):
        """The loop's lag: how late a 50 ms sleep wakes, as the max per second, every
        second a stall covers getting its length."""
        loop = asyncio.get_running_loop()
        seconds, worst, samples, start = [], 0.0, 0, loop.time()
        while True:
            before = loop.time()
            await asyncio.sleep(0.05)
            lag = loop.time() - before - 0.05
            samples += 1
            second = int(loop.time() - start)
            while len(seconds) <= second:
                seconds.append(0.0)
            for covered in range(int(before - start), second + 1):
                seconds[covered] = max(seconds[covered], lag)
            if args.tracemalloc and samples % 20 == 0:
                trace_peak()
            if lag > worst or samples % 20 == 0:
                worst = max(worst, lag)
                tmp = path.with_suffix(".tmp")
                tmp.write_text(json.dumps({"max_lag_s": worst, "samples": samples, "per_second": seconds,
                                           "heap": heap()}))
                tmp.replace(path)

    async def startup_with_sampler(self, sockets=None):
        await startup(self, sockets=sockets)
        self.lag_sampler = asyncio.ensure_future(sample(Path(args.lag_file)))

    runner.SystemdServer.startup = startup_with_sampler
    asyncio.run(runner.run())


# --- harness ---

def write_fixture(tmp: Path, port: int):
    (tmp / "tokens").mkdir()
    (tmp / "tokens" / "a.token").write_text("fake-claude-load-token\n")
    creds = tmp / "credentials"
    creds.mkdir(mode=0o700)
    payload = base64.urlsafe_b64encode(json.dumps({"exp": int(time.time()) + 86400}).encode()).rstrip(b"=").decode()
    for name in ("openai", "plain"):
        (creds / f"{name}.json").write_text(json.dumps({
            "access_token": f"fake-siwc-{name}-access", "refresh_token": f"fake-siwc-{name}-refresh",
            "client_id": "fake-siwc-client", "expires_at": time.time() + 30 * 86400}))
    (creds / "openai.codex.json").write_text(json.dumps({
        "access_token": f"eyJhbGciOiJub25lIn0.{payload}.fake", "refresh_token": "fake-cx-refresh",
        "client_id": "app_fake_codex_client", "account_id": "fake-account", "expires_at": time.time() + 86400,
        "source": "codex login", "saved_at": "2026-12-03T00:00:00+00:00", "refresh_saved_at": int(time.time())}))
    (tmp / "config.json").write_text(json.dumps({
        "bind": "127.0.0.1", "port": port,
        "accounts": [{"name": "a", "token_file": "tokens/a.token"}],
        "devices": {"load": {"key": DESK, "providers": ["anthropic", "openai", "plain"]}},
        "providers": {"openai": {"kind": "openai-siwc", "images": True},
                      "plain": {"kind": "openai-siwc"}},
        "refresh_idle_s": 0, "hold_max_s": 0}))
    for path in tmp.rglob("*"):
        path.chmod(0o700 if path.is_dir() else 0o600)


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


# Codex's request_max_retries: after this many retries of a request its turn fails.
MAX_RETRIES = 4
LARGE_BODY = 2**20  # the gateway's SHED_BODY_BYTES


class Stats:
    def __init__(self):
        self.answers = collections.Counter()
        self.durations = collections.defaultdict(list)
        self.errors = collections.Counter()
        self.bytes_in = self.bytes_out = 0
        self.turns_done = self.turns_failed = 0
        self.started = time.monotonic()
        self.last_large_admitted = None  # seconds into the run

    def add(self, kind, status, seconds):
        self.answers[f"{kind} {status}"] += 1
        self.durations[kind].append(seconds)


def responses_body(images: list[str], stream=True) -> bytes:
    content = [{"type": "input_text", "text": "Draw the next frame of the fox comic. " * 20}]
    content += [{"type": "input_image", "image_url": "data:image/png;base64," + image} for image in images]
    return json.dumps({"model": "gpt-5.1-codex", "instructions": "You are Codex. " * 300,
                       "input": [{"type": "message", "role": "user", "content": content}],
                       "tools": [{"type": "image_generation", "partial_images": 3}],
                       "stream": stream, "store": False}).encode()


async def retry_wait(response, stop) -> bool:
    """After a 503, wait its Retry-After (as Codex backs off) and say to send again."""
    if response is None or response.status_code != 503:
        return False
    try:
        await asyncio.wait_for(stop.wait(), float(response.headers.get("retry-after", "5")))
    except asyncio.TimeoutError:
        pass
    return not stop.is_set()


async def codex_client(n, client, base, args, stats, stop):
    """Turns of a streamed /v1/responses then an images request; each request is retried
    on 503 up to MAX_RETRIES times, after which the turn counts as failed."""
    images, image, turn = [], b64(args.image_mib), 0
    headers = {"authorization": f"Bearer {DESK}", "content-type": "application/json"}

    async def responses(body):
        started, r, done = time.monotonic(), None, False
        try:
            async with client.stream("POST", f"{base}/openai/v1/responses", content=body, headers=headers) as r:
                async for chunk in r.aiter_bytes():
                    stats.bytes_in += len(chunk)
                    done = done or b"response.completed" in chunk
                stats.add("responses" + ("" if r.status_code != 200 or done else " (no completed)"),
                          r.status_code, time.monotonic() - started)
        except Exception as exc:
            stats.errors[f"responses {type(exc).__name__}"] += 1
        stats.bytes_out += len(body)
        if r is not None and r.status_code == 200 and len(body) > LARGE_BODY:
            stats.last_large_admitted = round(started - stats.started, 1)
        return r, r is not None and r.status_code == 200 and done

    async def generate(provider):
        started, r = time.monotonic(), None
        try:
            r = await client.post(f"{base}/{provider}/v1/images/generations", headers=headers,
                                  content=json.dumps({"model": "gpt-image-1", "prompt": "a fox", "n": 1}))
            stats.bytes_in += len(r.content)
            stats.add(f"images/{provider}", r.status_code, time.monotonic() - started)
        except Exception as exc:
            stats.errors[f"images/{provider} {type(exc).__name__}"] += 1
        return r, r is not None and r.status_code == 200

    async def attempt(send):
        for _ in range(MAX_RETRIES + 1):
            r, ok = await send()
            if ok:
                return True
            if not await retry_wait(r, stop):
                return False
        return False

    while not stop.is_set():
        if (len(images) + 1) * args.image_mib > args.max_body_mib:  # image_mib is base64 already
            images = []  # a new session
        body = responses_body(images)
        provider = "openai" if turn % 2 == 0 else "plain"
        if await attempt(lambda: responses(body)) and await attempt(lambda: generate(provider)):
            stats.turns_done += 1
            images.append(image)
        elif not stop.is_set():
            stats.turns_failed += 1
        turn += 1


async def claude_client(n, client, base, args, stats, stop):
    message = {"role": "user", "content": [{"type": "text", "text": "context " * 120}]}
    count = int(args.claude_mib * 2**20 / len(json.dumps(message)))
    body = json.dumps({"model": "claude-opus-5-5", "max_tokens": 4096, "stream": True,
                       "messages": [message] * count}).encode()
    headers = {"authorization": f"Bearer {DESK}", "content-type": "application/json",
               "anthropic-beta": "oauth-2025-04-20"}
    while not stop.is_set():
        started = time.monotonic()
        r = None
        try:
            async with client.stream("POST", f"{base}/v1/messages", content=body, headers=headers) as r:
                async for chunk in r.aiter_bytes():
                    stats.bytes_in += len(chunk)
                stats.add("claude", r.status_code, time.monotonic() - started)
        except Exception as exc:
            stats.errors[f"claude {type(exc).__name__}"] += 1
        stats.bytes_out += len(body)
        await retry_wait(r, stop)


async def probe(client, base, samples, stop, current):
    while not stop.is_set():
        started = current[0] = time.monotonic()
        try:
            await client.get(f"{base}/v1/models", timeout=120)
            samples.append((time.monotonic() - started, True))
        except Exception:
            samples.append((time.monotonic() - started, False))
        current[0] = None
        await asyncio.sleep(max(0.0, 0.5 - (time.monotonic() - started)))


def proc_stats(pid):
    status = Path(f"/proc/{pid}/status").read_text()
    fields = dict(line.split(":", 1) for line in status.splitlines() if ":" in line)
    stat = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
    ticks = os.sysconf("SC_CLK_TCK")
    return {"rss_mib": int(fields["VmRSS"].split()[0]) / 1024, "hwm_mib": int(fields["VmHWM"].split()[0]) / 1024,
            "cpu_s": (int(stat[11]) + int(stat[12])) / ticks}


def size_bytes(value: str) -> int | None:
    """A systemd size (512M, 1G, 128M) in bytes; None for infinity."""
    if value in ("infinity", "max"):
        return None
    units = {"K": 2**10, "M": 2**20, "G": 2**30, "T": 2**40}
    return int(float(value[:-1]) * units[value[-1]]) if value[-1] in units else int(value)


def scope_check(path: Path | None, limits: dict) -> str:
    """Whether the gateway's cgroup holds the limits asked for: a user manager without
    the memory controller delegated runs the scope without them."""
    if path is None:
        return "no scope"
    wrong = []
    for name, file in (("MemoryHigh", "memory.high"), ("MemoryMax", "memory.max"),
                       ("MemorySwapMax", "memory.swap.max")):
        try:
            actual = (path / file).read_text().strip()
        except OSError:
            wrong.append(f"{file} unreadable")
            continue
        if name in limits and size_bytes(limits[name]) != size_bytes(actual):
            wrong.append(f"{file} is {actual}, not {limits[name]}")
    return "ok" if not wrong else "MISMATCH: " + "; ".join(wrong)


def cgroup_stats(path: Path | None):
    if path is None:
        return None
    out = {}
    for name in ("memory.high", "memory.max", "memory.peak", "memory.current", "memory.swap.peak",
                 "memory.events", "memory.pressure", "cpu.pressure"):
        try:
            out[name] = (path / name).read_text().strip()
        except OSError:
            pass
    return out


async def harness(args):
    import httpx

    cpus = os.cpu_count() or 1
    if cpus > 1:  # CPU 0 is the gateway's alone: the clients build and read their bodies elsewhere
        os.sched_setaffinity(0, set(range(1, cpus)))
    unit_env, limits = unit_settings()
    limits.update(assignment.split("=", 1) for assignment in args.limit)
    tmp = Path(tempfile.mkdtemp(prefix="cr-load-"))
    out = Path(args.out or tmp)
    out.mkdir(parents=True, exist_ok=True)
    gw_port, up_port = free_port(), free_port()
    write_fixture(tmp, gw_port)
    others = f"1-{cpus - 1}" if cpus > 1 else "0"
    py = sys.executable
    tls = []
    if not args.no_tls:
        # TLS like the real upstreams: the gateway reads at most one 16 KiB record at a time.
        subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256",
                        "-nodes", "-days", "1", "-subj", "/CN=fake-upstream", "-addext",
                        "subjectAltName=IP:127.0.0.1", "-keyout", str(tmp / "key.pem"),
                        "-out", str(tmp / "cert.pem")], check=True, capture_output=True)
        tls = ["--tls-dir", str(tmp)]

    upstream = subprocess.Popen(["taskset", "-c", others, py, "-I", str(HERE), "--role", "upstream",
                                 "--upstream-port", str(up_port)] + tls + forwarded(args),
                                stdout=subprocess.DEVNULL, stderr=open(out / "upstream.stderr", "w"))
    notify_path = tmp / "notify"
    notify = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    notify.bind(str(notify_path))
    notify.setblocking(False)
    lag_file = out / "lag.json"
    env = {k: v for k, v in os.environ.items() if not k.startswith("CLAUDE_ROTATE_") and not k.lower().endswith("_proxy")}
    env.update(unit_env, CLAUDE_ROTATE_CONFIG=str(tmp / "config.json"), CLAUDE_ROTATE_STATE=str(tmp / "state.json"),
               CLAUDE_ROTATE_AUDIT=str(tmp / "audit.jsonl"), NOTIFY_SOCKET=str(notify_path),
               WATCHDOG_USEC=str(int(float(limits["WatchdogSec"].rstrip("s")) * 1e6)),
               CLAUDE_ROTATE_STALL_DUMP_S=str(args.stall_dump_s))
    if tls:
        env["SSL_CERT_FILE"] = str(tmp / "cert.pem")
    env.update(assignment.split("=", 1) for assignment in args.env)
    command = ["taskset", "-c", str(args.gateway_cpu), py, str(HERE), "--role", "gateway",
               "--root", str(Path(args.root).resolve()), "--upstream-port", str(up_port), "--lag-file", str(lag_file)]
    command += ["--tracemalloc"] if args.tracemalloc else []
    scoped = False
    if not args.no_scope and shutil.which("systemd-run"):
        probe_scope = subprocess.run(["systemd-run", "--user", "--scope", "--quiet", "true"], capture_output=True)
        if probe_scope.returncode == 0:
            quota = [f"--property=CPUQuota={args.cpu_quota}"] if args.cpu_quota else []
            command = ["systemd-run", "--user", "--scope", "--quiet", *quota,
                       *[f"--property={k}={v}" for k, v in limits.items() if k.startswith("Memory")], "--"] + command
            scoped = True
    stderr_path = out / "gateway.stderr"
    gateway = subprocess.Popen(command, env=env, cwd=args.root, stdout=subprocess.DEVNULL,
                               stderr=open(stderr_path, "w"))
    loop = asyncio.get_running_loop()
    pings, report = [], {}
    try:
        ready = await asyncio.wait_for(loop.sock_recv(notify, 1024), 60)
        if ready != b"READY=1":
            raise SystemExit(f"gateway said {ready!r}")
        cgroup = None
        if scoped:
            line = Path(f"/proc/{gateway.pid}/cgroup").read_text().strip()
            cgroup = Path("/sys/fs/cgroup" + line.split("::", 1)[1])

        async def watch_notify():
            while True:
                message = await loop.sock_recv(notify, 1024)
                if message == b"WATCHDOG=1":
                    pings.append(time.monotonic())

        async def watch_memory(samples):
            while True:
                try:
                    samples.append(proc_stats(gateway.pid)["rss_mib"])
                except OSError:
                    return
                await asyncio.sleep(0.5)

        rss, probes, stats, stop, probing = [], [], Stats(), asyncio.Event(), [None]
        base = f"http://127.0.0.1:{gw_port}"
        cpu_before = proc_stats(gateway.pid)["cpu_s"]
        started = time.monotonic()
        watchers = [asyncio.ensure_future(watch_notify()), asyncio.ensure_future(watch_memory(rss))]
        limits_http = httpx.Limits(max_connections=64, max_keepalive_connections=64)
        async with httpx.AsyncClient(timeout=httpx.Timeout(600.0), limits=limits_http) as client, \
                httpx.AsyncClient(timeout=120, limits=httpx.Limits(max_connections=2)) as prober:
            tasks = [asyncio.ensure_future(codex_client(i, client, base, args, stats, stop))
                     for i in range(args.clients)]
            tasks += [asyncio.ensure_future(claude_client(i, client, base, args, stats, stop))
                      for i in range(args.claude)]
            tasks.append(asyncio.ensure_future(probe(prober, base, probes, stop, probing)))
            await asyncio.sleep(args.duration)
            # A stall still going on at the end has not closed any gap yet: count it here.
            now = time.monotonic()
            open_ping_gap = now - (pings[-1] if pings else started)
            open_probe = now - probing[0] if probing[0] is not None else 0.0
            open_lag = time.time() - lag_file.stat().st_mtime if lag_file.exists() else 0.0
            stop.set()
            await asyncio.wait(tasks, timeout=args.gen_s * 3 + 60)
            for task in tasks:
                task.cancel()
        elapsed = time.monotonic() - started
        await asyncio.sleep(5)  # idle: what the gateway still holds once every client has stopped
        idle = {"rss_mib": round(proc_stats(gateway.pid)["rss_mib"]), "heap": (
            json.loads(lag_file.read_text()).get("heap") if lag_file.exists() else None)}
        if cgroup is not None:
            stat = dict(line.split() for line in (cgroup / "memory.stat").read_text().splitlines())
            idle |= {"memory_current_mb": round(int((cgroup / "memory.current").read_text()) / 1e6),
                     "anon_mb": round(int(stat["anon"]) / 1e6), "file_mb": round(int(stat["file"]) / 1e6)}
        final = proc_stats(gateway.pid)
        for watcher in watchers:
            watcher.cancel()
        lag = json.loads(lag_file.read_text()) if lag_file.exists() else {}
        probe_times = [t for t, _ in probes] + ([open_probe] if open_probe else [])
        gaps = [b - a for a, b in zip(pings, pings[1:])] + [open_ping_gap]
        per_second = lag.get("per_second", [])
        covered = per_second + ([open_lag] * int(open_lag) if open_lag > 2 else [])
        report = {
            "root": str(Path(args.root).resolve()),
            "settings": {k: getattr(args, k) for k in ("clients", "claude", "duration", "gen_s", "partials",
                                                         "partial_mib", "image_mib", "images_answer_mib",
                                                         "max_body_mib", "claude_mib", "chunk_kib")},
            "cpu": "taskset -c 0" + (f", CPUQuota={args.cpu_quota}" if args.cpu_quota and scoped else ""),
            "upstream": "TLS" if tls else "plain HTTP", "extra_env": args.env,
            "scope": dict(limits) if scoped else "none (RSS only)",
            "seconds": round(elapsed, 1),
            # The sampler writes at least once a second; a stale file is a loop stalled at the end.
            "loop_lag": {"max_s": round(max(lag.get("max_lag_s", 0), open_lag if open_lag > 2 else 0), 3),
                         "stalled_at_end_s": round(open_lag, 1) if open_lag > 2 else 0,
                         "seconds_in_stalls_over_1s": sum(1 for v in covered if v > 1),
                         "seconds_in_stalls_over_5s": sum(1 for v in covered if v > 5),
                         "seconds_in_stalls_over_20s": sum(1 for v in covered if v > 20)},
            "probe": {"count": len(probes), "failed": sum(1 for _, ok in probes if not ok),
                      "max_s": round(max(probe_times, default=0), 3),
                      "p50_s": round(sorted(probe_times)[len(probe_times) // 2], 3) if probe_times else None,
                      "p99_s": round(sorted(probe_times)[int(len(probe_times) * 0.99)], 3) if probe_times else None},
            "watchdog_ping_max_gap_s": round(max(gaps, default=0), 1),
            "rss_mib": {"peak_sampled": round(max(rss, default=0)), "VmHWM": round(final["hwm_mib"]),
                        "end": round(final["rss_mib"])},
            "cpu_s": round(final["cpu_s"] - cpu_before, 1),
            "cpu_share": round((final["cpu_s"] - cpu_before) / elapsed, 2),
            "scope_check": scope_check(cgroup, limits) if scoped else "no scope",
            "cgroup": cgroup_stats(cgroup),
            "turns": {"done": stats.turns_done, "failed": stats.turns_failed,
                      "last_large_admitted_s": stats.last_large_admitted},
            "idle_after": idle,
            "answers": dict(sorted(stats.answers.items())),
            "client_errors": dict(stats.errors),
            "duration_s": {k: {"n": len(v), "max": round(max(v), 1), "mean": round(sum(v) / len(v), 1)}
                           for k, v in sorted(stats.durations.items())},
            "mib_to_gateway": round(stats.bytes_out / 2**20), "mib_from_gateway": round(stats.bytes_in / 2**20),
        }
    finally:
        if gateway.poll() is None:
            gateway.send_signal(signal.SIGTERM)
            try:
                gateway.wait(45)
            except subprocess.TimeoutExpired:
                gateway.kill()
        upstream.kill()
        upstream.wait()
        notify.close()
    stderr = stderr_path.read_text(errors="replace")
    report["gateway_exit"] = gateway.returncode
    report["stall_dumps"] = stderr.count("Timeout (")
    report["gateway_stderr_lines"] = len(stderr.splitlines())
    (out / "report.json").write_text(json.dumps(report, indent=2))
    print(json.dumps(report, indent=2))
    print(f"\nfiles in {out}: report.json, lag.json (per-second loop lag), gateway.stderr, upstream.stderr")
    if report["stall_dumps"]:
        print(f"stall dumps found: see {stderr_path}")


def forwarded(args):
    return [f"--{name.replace('_', '-')}={getattr(args, name)}"
            for name in ("gen_s", "partials", "partial_mib", "image_mib", "images_answer_mib", "chunk_kib")]


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--role", choices=["harness", "upstream", "gateway"], default="harness",
                        help=argparse.SUPPRESS)
    parser.add_argument("--root", default=str(HERE.parent.parent), help="gateway checkout to run (default: this one)")
    parser.add_argument("--clients", type=int, default=4, help="Codex image clients (default 4)")
    parser.add_argument("--claude", type=int, default=0, help="Claude clients with large bodies (default 0)")
    parser.add_argument("--duration", type=float, default=300, help="seconds of load (default 300)")
    parser.add_argument("--gen-s", type=float, default=10, help="seconds an image takes upstream (default 10)")
    parser.add_argument("--partials", type=int, default=3, help="partial_image events per image (default 3)")
    parser.add_argument("--partial-mib", type=float, default=3, help="base64 MiB per partial image (default 3)")
    parser.add_argument("--image-mib", type=float, default=4, help="base64 MiB of the final image (default 4)")
    parser.add_argument("--images-answer-mib", type=float, default=7.5,
                        help="MiB of a /v1/images/generations answer (default 7.5, the cap is 8)")
    parser.add_argument("--max-body-mib", type=float, default=28,
                        help="request body size at which a client starts a new session (default 28)")
    parser.add_argument("--claude-mib", type=float, default=3.5, help="MiB per Claude request body (default 3.5)")
    parser.add_argument("--chunk-kib", type=int, default=16, help="upstream write size in KiB (default 16)")
    parser.add_argument("--stall-dump-s", type=float, default=20, help="the gateway's stall dump timeout (default 20)")
    parser.add_argument("--no-scope", action="store_true", help="no systemd-run memory scope")
    parser.add_argument("--cpu-quota", help="CPUQuota for the scope, e.g. 50%% for a slower CPU (default none)")
    parser.add_argument("--no-tls", action="store_true", help="plain HTTP to the fake upstream")
    parser.add_argument("--limit", action="append", default=[], metavar="NAME=VALUE",
                        help="override one of the unit's MemoryHigh, MemoryMax, MemorySwapMax for the scope "
                             "(repeatable); the unit file is not changed")
    parser.add_argument("--env", action="append", default=[], metavar="NAME=VALUE",
                        help="extra environment for the gateway, e.g. MALLOC_ARENA_MAX=2 (repeatable)")
    parser.add_argument("--tracemalloc", action="store_true",
                        help="trace the gateway's allocations (slower) and write the top sites at each peak "
                             "to tracemalloc.txt")
    parser.add_argument("--gateway-cpu", type=int, default=0, help="CPU the gateway is pinned to (default 0)")
    parser.add_argument("--tls-dir", help=argparse.SUPPRESS)
    parser.add_argument("--out", help="directory for the report and logs (default: the temporary directory)")
    parser.add_argument("--upstream-port", type=int, help=argparse.SUPPRESS)
    parser.add_argument("--lag-file", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.role == "upstream":
        asyncio.run(upstream_main(args))
    elif args.role == "gateway":
        gateway_main(args)
    else:
        asyncio.run(harness(args))


if __name__ == "__main__":
    main()
