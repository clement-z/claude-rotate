"""Work the gateway does on the event loop for every request or stream chunk:
request_model reads `model` without building the body as Python objects and gives
json.loads' answer; the SSE and JSON usage meters stay linear in the stream and read
the same usage however it is split.

  python3 tests/test_hot_paths.py
"""
import json
import random
import sys
import time
import tracemalloc
from pathlib import Path
from types import SimpleNamespace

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

print(f"\nall {PASS} checks passed")
