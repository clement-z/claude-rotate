"""Work the gateway does on the event loop for every request or stream chunk:
request_model reads `model` without building the body as Python objects and gives
json.loads' answer; the SSE and JSON usage meters stay linear in the stream and read
the same usage however it is split.

  python3 tests/test_hot_paths.py
"""
import asyncio
import json
import os
import random
import sys
import time
import tracemalloc
from pathlib import Path
from types import SimpleNamespace

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import rotator as R  # noqa: E402

PASS = 0


def check(name, cond):
    global PASS
    print(("ok  " if cond else "FAIL") + " " + name)
    if not cond:
        sys.exit(1)
    PASS += 1


POST, GET = SimpleNamespace(method="POST"), SimpleNamespace(method="GET")


def loads_model(body: bytes):
    """request_model as it was: the whole body through json.loads."""
    try:
        model = json.loads(body).get("model")
        return model if isinstance(model, str) else None
    except (ValueError, RecursionError, AttributeError):
        return None


# --- request_model gives json.loads' answer ---
cases = [
    b'{"model":"claude-x","messages":[]}',
    b'{"messages":[{"role":"user","content":"hi","model":"inner"}],"model":"claude-last"}',
    b'  \n{"stream":true,"model" : "spaced"}\r\n',
    b'{"model":"first","model":"second"}',
    b'{"model":"first","model":7}',
    b'{"model":7}', b'{"model":null}', b'{"model":{"name":"x"}}', b'{"model":["x"]}',
    b'{"model":"\\u0063laude-\\ud83d\\ude00"}', '{"model":"clé"}'.encode(),
    b'{"input":[1.5e3,-0,true,false,null],"model":"numbers"}',
    b'{"model":"nan","x":NaN,"y":-Infinity}',
    b'{"metadata":{"model":"nested only"}}',
    b'["model","x"]', b'"model"', b'42', b'null', b'{}', b'',
    b'{"model":"x"} trailing', b'{"model":"x"}{}', b'{"model":"x",}', b'{"model":"x"',
    b'{"model":"x","bad":"\\q"}', b'{"model":"x","bad":"\xff"}', b'{model:"x"}',
    b'\xef\xbb\xbf{"model":"bom"}',
    '{"model":"utf16"}'.encode("utf-16"), '{"model":"utf16le"}'.encode("utf-16-le"),
    '{"model":"utf32"}'.encode("utf-32"),
    b'{"model":"deep","x":' + b'[' * 100000 + b']' * 100000 + b'}',
    b'{"x":' + b'[' * 100000 + b'], "model":"broken deep"}',
]
same = [body for body in cases if R.request_model(POST, body) == loads_model(body)]
check("request_model answers as json.loads on valid, invalid, duplicated, nested and non-UTF-8 bodies",
      len(same) == len(cases) or print([b[:60] for b in cases if b not in same]))
check("only POST bodies are read", R.request_model(GET, b'{"model":"x"}') is None)

# A body with an integer longer than int() accepts was None (json.loads raised); the
# model is read now, as the variant rewrite already reads such bodies.
check("an integer past int()'s digit limit no longer hides the model",
      R.request_model(POST, b'{"n":' + b"9" * 5000 + b',"model":"long int"}') == "long int"
      and loads_model(b'{"n":' + b"9" * 5000 + b',"model":"long int"}') is None)

rng = random.Random(34)


def value(depth=0):
    roll = rng.random()
    if depth > 3 or roll < 0.3:
        return rng.choice([rng.randint(-10**6, 10**6), rng.random(), True, None, "s" * rng.randint(0, 20),
                           "é中\U0001f600\"\\\n"])
    if roll < 0.65:
        return [value(depth + 1) for _ in range(rng.randint(0, 4))]
    return {rng.choice(["model", "type", "input", "content", "m"]): value(depth + 1) for _ in range(rng.randint(0, 4))}


mismatch = []
for i in range(3000):
    doc = {k: value() for k in rng.sample(["input", "tools", "model", "stream", "metadata"], rng.randint(0, 5))}
    if rng.random() < 0.6:
        doc["model"] = rng.choice(["gpt-5.1-codex", "claude-opus-5-5", "xé"])
    body = json.dumps(doc, ensure_ascii=rng.random() < 0.5).encode()
    if rng.random() < 0.3:  # damage it
        cut = rng.randrange(len(body) + 1)
        body = body[:cut] + rng.choice([b"", b"}", b",", b'"', b"\\", b"x", b"\xff"]) + body[cut + 1:]
    if R.request_model(POST, body) != loads_model(body):
        mismatch.append(body)
check("request_model answers as json.loads on 3000 random bodies, a third of them damaged",
      not mismatch or print(mismatch[:3]))


def image_body(megabytes: float) -> bytes:
    """A Codex request carrying earlier images as input_image data URLs, model last."""
    image = "data:image/png;base64," + "QUJD" * (256 * 1024)  # 1 MiB
    items = [{"type": "message", "role": "user", "content": [{"type": "input_text", "text": "draw " * 50},
                                                             {"type": "input_image", "image_url": image}]}
             for _ in range(int(megabytes))]
    return json.dumps({"instructions": "x" * 4000, "input": items, "tools": [{"type": "image_generation"}],
                       "stream": True, "model": "gpt-5.1-codex"}).encode()


def chat_body(megabytes: float) -> bytes:
    """A Claude request of many small messages and blocks, model last."""
    message = {"role": "user", "content": [{"type": "text", "text": "word " * 20, "cache_control": None}] * 4}
    one = len(json.dumps(message)) + 1
    return json.dumps({"messages": [message] * int(megabytes * 2**20 / one), "max_tokens": 8,
                       "model": "claude-opus-5-5"}).encode()


def measure(fn, body):
    tracemalloc.start()
    started = time.perf_counter()
    answer = fn(POST, body) if fn is R.request_model else fn(body)
    elapsed = time.perf_counter() - started
    peak = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()
    return answer, elapsed, peak


for label, body in (("30 MiB image body", image_body(30)), ("10 MiB chat body", chat_body(10))):
    old, new = measure(loads_model, body), measure(R.request_model, body)
    print(f"     {label} ({len(body) / 2**20:.0f} MiB): json.loads {old[1] * 1000:.0f} ms, "
          f"peak {old[2] / 2**20:.0f} MiB; request_model {new[1] * 1000:.0f} ms, peak {new[2] / 2**20:.0f} MiB")
    check(f"{label}: same model, and request_model's peak memory is at most 1.2x the body plus 1 MiB",
          old[0] == new[0] and new[0] and new[2] <= 1.2 * len(body) + 2**20)



def utf8_length(text: str, start: int, end: int) -> int:
    return sum(len(text[at:min(at + (1 << 20), end)].encode("utf-8", "surrogatepass"))
               for at in range(start, end, 1 << 20))


def old_rewrite(body: bytes, path: str, variants: dict, collisions: set):
    """rewrite_variant_models as it was: the body decoded to text at up to 4 bytes a
    character, the reference for the bytewise reading."""
    encoding = json.detect_encoding(body)
    text = body.decode(encoding, "surrogatepass")
    model = primary_base = None
    spans = []
    for members, kept in R.model_holders(text, path):
        models = [(value, start, end) for key, value, start, end in members if key == "model"]
        for i, (slug, start, end) in enumerate(models):
            if not isinstance(slug, str):
                continue
            variant = None if slug in collisions else variants.get(slug)
            base = variant["base"] if variant else None
            if kept and i == len(models) - 1 and model is None:
                model, primary_base = slug, base
            if base:
                spans.append((start, end, base))
    if not spans:
        return None, model, primary_base
    spans.sort()
    if encoding != "utf-8":
        pieces, done = [], 0
        for start, end, base in spans:
            pieces += (text[done:start], json.encoder.encode_basestring(base))
            done = end
        pieces.append(text[done:])
        return "".join(pieces).encode("utf-8", "backslashreplace"), model, primary_base
    ascii_only, wire = body.isascii(), memoryview(body)
    pieces, done, offset = [], 0, 0
    for start, end, base in spans:
        head = start - done if ascii_only else utf8_length(text, done, start)
        pieces += (wire[offset:offset + head], json.encoder.encode_basestring(base).encode())
        offset += head + (end - start if ascii_only else utf8_length(text, start, end))
        done = end
    pieces.append(wire[offset:])
    return b"".join(pieces), model, primary_base


def outcome(fn, *args):
    try:
        return fn(*args)
    except (ValueError, RecursionError) as exc:
        return type(exc).__name__ if not isinstance(exc, UnicodeDecodeError) else "ValueError"


VARIANTS = {"sol-big": {"base": "gpt-6.2-sol"}, "astra-big": {"base": "gpt-6.2-astra"}, "caf\u00e9": {"base": "x"}}
slugs = ["sol-big", "astra-big", "gpt-6.2-sol", "caf\u00e9", "\u00e9t\u00e9 \U0001f98a", "s\u006fl-big"]
mismatch = []
for i in range(3000):
    doc = {"input": [value() for _ in range(rng.randint(0, 3))], "model": rng.choice(slugs)}
    if rng.random() < 0.5:
        doc["text"] = {"format": {"type": "text"}, "model": rng.choice(slugs)}
    text = json.dumps(doc, ensure_ascii=rng.random() < 0.3)
    if rng.random() < 0.3:
        text = text.replace("sol-big", "s\\u006fl-big")  # an escaped slug
    body = text.encode()
    if rng.random() < 0.05:
        body = b"\xef\xbb\xbf" + body
    elif rng.random() < 0.05:
        body = text.encode(rng.choice(["utf-16", "utf-16-le", "utf-32"]))
    elif rng.random() < 0.15:
        cut = rng.randrange(len(body) + 1)
        body = body[:cut] + rng.choice([b"\xff", b"\xc3", b"\xed\xa0\x80", b"}", b'"']) + body[cut + 1:]
    path = rng.choice(["/v1/responses", "/v1/realtime/client_secrets", "/v1/chat/completions"])
    if outcome(R.rewrite_variant_models, body, path, VARIANTS, {"astra-big"}) != outcome(
            old_rewrite, body, path, VARIANTS, {"astra-big"}):
        mismatch.append(body)
    if R.request_model(POST, body) != loads_model(body):
        mismatch.append(body)
check("rewrite_variant_models and request_model answer as before on 3000 random UTF-8, UTF-16/32, BOM, "
      "escaped and damaged bodies with non-ASCII text and slugs", not mismatch or print(mismatch[:2]))

big = json.dumps({"model": "sol-big", "input": [{"type": "message", "role": "user", "content": [
    {"type": "input_text", "text": "the fox \U0001f98a, again"}] + [
    {"type": "input_image", "image_url": "data:image/png;base64," + "QUJD" * (7 * 2**18)}] * 4}]},
    ensure_ascii=False).encode()
for name, fn in (("request_model", lambda: R.request_model(POST, big)),
                 ("rewrite_variant_models", lambda: R.rewrite_variant_models(big, "/v1/responses", VARIANTS, set()))):
    tracemalloc.start()
    started = time.perf_counter()
    answer = fn()
    elapsed, peak = time.perf_counter() - started, tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()
    print(f"     {name} on a {len(big) / 2**20:.0f} MiB body with one emoji: {elapsed * 1000:.0f} ms, "
          f"peak {peak / 2**20:.0f} MiB (text at 4 bytes a character took 140 MiB)")
    check(f"{name}: one emoji in a 28 MiB body no longer quadruples the text (peak under 2.3x the body)",
          peak < 2.3 * len(big) and (answer == "sol-big" or answer[1] == "sol-big"))

# A body of many top-level members: each would cost a Python tuple and a loop turn,
# 1.1 s and ~100 MB for 4 MiB. Past JSON_MEMBERS_MAX members request_model costs what
# json.loads does, and the variant rewrite stops.
wide = b'{"model":"m",' + b'"":0,' * (4 * 2**20 // 5) + b'"x":1}'
old_answer, old_s, old_peak = measure(loads_model, wide)
new_answer, new_s, new_peak = measure(R.request_model, wide)
print(f"     4 MiB of tiny members: json.loads {old_s * 1000:.0f} ms, peak {old_peak / 2**20:.1f} MiB; "
      f"request_model {new_s * 1000:.0f} ms, peak {new_peak / 2**20:.1f} MiB")
check("4 MiB of tiny top-level members: request_model gives json.loads' answer at most 3x its time and "
      "1.5x its memory plus 1 MiB",
      new_answer == old_answer == "m" and new_s < 3 * old_s + 0.02 and new_peak < 1.5 * old_peak + 2**20)
edge = b"{" + b",".join(b'"k%d":0' % i for i in range(R.JSON_MEMBERS_MAX - 1)) + b',"model":"edge"}'
check("a body of exactly JSON_MEMBERS_MAX members is still scanned, one more falls back, same answer",
      R.request_model(POST, edge) == "edge"
      and R.request_model(POST, edge.replace(b'"model"', b'"z":0,"model"')) == "edge")
wide = wide.replace(b'"m"', b'"sol-big"')
tracemalloc.start()
started = time.perf_counter()
try:
    R.rewrite_variant_models(wide, "/v1/responses", VARIANTS, set())
    refused = False
except R.JsonTooWide:
    refused = True
elapsed, peak = time.perf_counter() - started, tracemalloc.get_traced_memory()[1]
tracemalloc.stop()
check("rewrite_variant_models stops at JSON_MEMBERS_MAX members, faster than json.loads and in bounded memory",
      refused and elapsed < old_s and peak < 2 * len(wide))
tools = b'{"model":"sol-big","tools":[' + b"{}," * 100000 + b'{"type":"image_generation","model":"sol-big"}]}'
try:
    R.rewrite_variant_models(tools, "/v1/responses", VARIANTS, set())
    refused = False
except R.JsonTooWide:
    refused = True
check("and stops on an array of too many tools", refused)

# A parse must not leave its text to the cyclic collector: under load that collection
# comes late, and each 28 MiB request's text stayed in memory until then.
import gc  # noqa: E402

big_ascii = json.dumps({"model": "sol-big", "tools": [{"type": "image_generation", "model": "sol-big"}],
                        "input": "x" * (8 * 2**20)}).encode()
for path in ("/v1/responses", "/v1/realtime/client_secrets"):
    gc.collect()
    gc.disable()
    try:
        tracemalloc.start()
        R.rewrite_variant_models(big_ascii, path, VARIANTS, set())
        left = tracemalloc.get_traced_memory()[0]
        tracemalloc.stop()
    finally:
        gc.enable()
    check(f"a variant parse on {path} frees its text when it returns, without the cyclic collector "
          f"({left / 2**20:.1f} MiB left)", left < 2**20)

# --- the usage meters ---
P = R.providers


class OldSseUsage:
    """SseUsage.feed as it was (concatenating its line buffer per chunk), the reference
    for what the linear one must read."""

    def __init__(self, *, claude=False, charged=False):
        import codecs
        self.decode = codecs.getincrementaldecoder("utf-8")(errors="replace").decode
        self.claude, self.charged = claude, charged
        self.buf, self.skip, self.usage = "", False, None
        self.terminal, self.ended = False, False

    def feed(self, chunk: bytes) -> None:
        lines = (self.buf + self.decode(chunk)).split("\n")
        self.buf = lines.pop()
        for line in lines:
            if self.skip:
                self.skip = False
                continue
            line = line.rstrip("\r")
            if not line:
                self.ended, self.terminal = self.ended or self.terminal, False
            elif line.startswith("event:"):
                self.terminal = self.terminal or line[6:].strip() in P.TERMINAL
            elif line.startswith("data:"):
                data = line[5:].strip()
                if data == "[DONE]":
                    self.terminal = True
                    continue
                if '"usage"' not in data and not any(name in data for name in P.TERMINAL):
                    continue
                try:
                    event = json.loads(data)
                except (ValueError, RecursionError):
                    continue
                kind = event.get("type") if isinstance(event, dict) else None
                if isinstance(kind, str) and kind in P.TERMINAL:
                    self.terminal = True
                usage = P.usage_of(event, claude=self.claude, charged=self.charged)
                if usage:
                    if self.usage is None:
                        self.usage = {}
                    P.merge_usage(self.usage, usage)
        if len(self.buf) > P.SSE_LINE_MAX:
            self.buf, self.skip = "", True


def random_stream(claude: bool) -> bytes:
    parts = []
    for _ in range(rng.randint(1, 12)):
        eol = rng.choice(["\n", "\r\n"])
        kind = rng.choice(["response.output_text.delta", "response.image_generation_call.partial_image",
                           "message_delta", "response.completed", "message_stop", "ping", ""])
        payload = {"type": kind}
        if rng.random() < 0.5:
            payload["usage"] = ({"input_tokens": rng.randint(0, 900), "output_tokens": rng.randint(0, 900),
                                 "cache_read_input_tokens": rng.randint(0, 50)} if claude else
                                {"input_tokens": rng.randint(0, 900), "output_tokens": rng.randint(0, 900),
                                 "input_tokens_details": {"cached_tokens": rng.randint(0, 50)}})
        if rng.random() < 0.4:  # sometimes past the (lowered) line limit
            payload["partial_image_b64"] = "QUJD" * rng.choice([5, 40, 70, 300])
        if rng.random() < 0.3:
            payload["text"] = "é中\U0001f600"
        lines = ([f"event: {kind}"] if kind and rng.random() < 0.7 else []) + [
            "data: " + (json.dumps(payload, ensure_ascii=False) if rng.random() < 0.9 else
                        rng.choice(["[DONE]", '{"usage": broken', "x" * 500]))]
        if rng.random() < 0.1:
            lines.append(": comment")
        parts.append(eol.join(lines) + eol + (eol if rng.random() < 0.85 else ""))
    return "".join(parts).encode()


def split(data: bytes) -> list[bytes]:
    cuts = sorted(rng.sample(range(1, len(data)), min(len(data) - 1, rng.randint(0, 40)))) if len(data) > 1 else []
    return [data[a:b] for a, b in zip([0] + cuts, cuts + [len(data)])]


saved_max, P.SSE_LINE_MAX = P.SSE_LINE_MAX, 600  # lines of a few hundred bytes exercise the oversize skip
diverged, oversized = [], 0
for i in range(4000):
    claude = rng.random() < 0.5
    data = random_stream(claude)
    old, new = OldSseUsage(claude=claude), P.SseUsage(claude=claude)
    for chunk in split(data):
        old.feed(chunk)
        new.feed(chunk)
        if (old.usage, old.ended, old.terminal) != (new.usage, new.ended, new.terminal):
            diverged.append(data)
            break
    oversized += any(len(text) > P.SSE_LINE_MAX for text in data.decode().split("\n"))
P.SSE_LINE_MAX = saved_max
check(f"SseUsage reads the same usage, terminal and ended state as before on 4000 randomly split streams "
      f"with CRLF, split UTF-8, [DONE], broken JSON and oversized lines ({oversized} streams)",
      not diverged and oversized > 500 or print(diverged[0][:300]))

saved_max, P.SSE_LINE_MAX = P.SSE_LINE_MAX, 100
for label, chunks in (
        ("an oversized line spanning chunks is skipped up to its newline, then reading resumes",
         [b'data: {"usage":{"input_tokens":1,"output_tokens":', b"9" * 150, b'}}\n',
          b'data: {"usage":{"input_tokens":2,"output_tokens":3}}\n\n']),
        ("an oversized line whose newline comes alone", [b"data: " + b"x" * 200, b"\n", b"event: message_stop\n\n"]),
        ("a complete long line inside one chunk is still read",
         [b'data: {"usage":{"input_tokens":4,"output_tokens":5},"pad":"' + b"x" * 200 + b'"}\n\n'])):
    old, new = OldSseUsage(), P.SseUsage()
    for chunk in chunks:
        old.feed(chunk)
        new.feed(chunk)
    check(label, (old.usage, old.ended) == (new.usage, new.ended))
P.SSE_LINE_MAX = saved_max


def feed_time(meter, data: bytes, size: int) -> float:
    started = time.perf_counter()
    for i in range(0, len(data), size):
        meter.feed(data[i:i + size])
    return time.perf_counter() - started


def sse_line(mib: int) -> bytes:
    return (b'event: response.image_generation_call.partial_image\ndata: {"type":"response.image_generation_call'
            b'.partial_image","partial_image_b64":"' + b"QUJD" * (mib * 2**18) + b'"}\n\n'
            b'data: {"type":"response.completed","response":{"usage":{"input_tokens":3,"output_tokens":4}}}\n\n')


def json_doc(mib: int) -> bytes:
    return (b'{"object":"response","data":[{"b64_json":"' + b"QUJD" * (mib * 2**18) + b'"}],'
            b'"usage":{"input_tokens":5,"output_tokens":7}}')


def growth(make_meter, make_data) -> tuple[float, float, object]:
    """Best of three times for 2 and 8 MiB in 4 KiB chunks, and the last meter: a ratio
    holds on a loaded machine where a wall-clock bound would not. Linear is about 4x,
    the old quadratic buffers 16x."""
    times = {}
    for mib in (2, 8):
        data, best = make_data(mib), None
        for _ in range(3):
            meter = make_meter()
            elapsed = feed_time(meter, data, 4096)
            best = elapsed if best is None else min(best, elapsed)
        times[mib] = best
    return times[2], times[8], meter


small, large, meter = growth(P.SseUsage, sse_line)
print(f"     SseUsage: an SSE line in 4 KiB chunks: 2 MiB {small * 1000:.0f} ms, 8 MiB {large * 1000:.0f} ms")
check("an SSE line is read in linear time: 4x the line takes under 8x the time (quadratic: 16x; a 6 MiB "
      "line took 1.9-3.1 s)", large < 8 * small + 0.005 and meter.ended and meter.usage["output_tokens"] == 4)
small, large, meter = growth(P.StreamUsage, json_doc)
print(f"     StreamUsage: a JSON answer in 4 KiB chunks: 2 MiB {small * 1000:.0f} ms, 8 MiB {large * 1000:.0f} ms")
check("a JSON answer is kept in linear time: 4x the answer takes under 8x the time (a 7.5 MiB answer took "
      "0.6 s)", large < 8 * small + 0.005 and meter.usage is None)
meter = P.StreamUsage()
feed_time(meter, json_doc(7), 4096)
check("and a 7 MiB answer's usage is read", meter.usage and meter.usage["output_tokens"] == 7)
meter = P.StreamUsage()
feed_time(meter, b"{" + b" " * P.SSE_LINE_MAX + b"}", 2**20)
check("a JSON answer past SSE_LINE_MAX is dropped for usage", meter.doc is None and meter.usage is None)


# --- request bodies go upstream in slices ---
class Recorder(httpx.AsyncBaseTransport):
    """Reads each request body as a transport over TLS would, slice by slice."""

    def __init__(self):
        self.seen = []

    async def handle_async_request(self, request):
        parts = [part async for part in request.stream]
        self.seen.append((dict(request.headers), max(map(len, parts), default=0), b"".join(parts)))
        return httpx.Response(200)


async def uploads():
    recorder = Recorder()
    async with httpx.AsyncClient(transport=recorder) as client:
        for size in (0, 1000, P.UPLOAD_CHUNK, P.UPLOAD_CHUNK + 1, 16 * 2**20 + 7):
            body = os.urandom(size)
            request = client.build_request("POST", "http://upstream.test/v1/responses",
                                           **P.upload({"content-type": "application/json"}, body))
            await client.send(request)
            await client.send(request)  # a retry sends the same request again
    return recorder.seen


seen = asyncio.run(uploads())
check("bodies up to UPLOAD_CHUNK go as they are, larger ones in slices of at most UPLOAD_CHUNK, so a TLS "
      "write never encrypts a whole multi-MB body at once",
      [largest for _, largest, _ in seen] == [0, 0, 1000, 1000, P.UPLOAD_CHUNK, P.UPLOAD_CHUNK]
      + [P.UPLOAD_CHUNK] * 4)
check("a sliced body keeps its Content-Length (no chunked encoding) and arrives whole, twice for a retry",
      all(headers.get("content-length") == str(len(body)) and "transfer-encoding" not in headers
          for headers, _, body in seen[2:])
      and [len(body) for _, _, body in seen] == [0, 0, 1000, 1000] + [P.UPLOAD_CHUNK] * 2
      + [P.UPLOAD_CHUNK + 1] * 2 + [16 * 2**20 + 7] * 2 and seen[-1][2] == seen[-2][2])

print(f"\nall {PASS} checks passed")
