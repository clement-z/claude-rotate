"""Known API key providers (anthropic, openai, openrouter): a fixed upstream, no stored URL,
and a form an older release still reads.

  python3 tests/test_api_key_providers.py
"""
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
from copy import deepcopy
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import api_key_config as K  # noqa: E402

PASS = 0
OLD_RELEASE = "298cde8"  # the last release that needed an upstream for openrouter


def check(name, cond, detail=None):
    global PASS
    print(("ok  " if cond else "FAIL") + " " + name)
    if not cond:
        if detail is not None:
            print(f"     {detail!r}")
        sys.exit(1)
    PASS += 1


def refusal(function, *args):
    try:
        function(*args)
    except ValueError as exc:  # also an older module's ConfigError
        return str(exc)
    return None


def cfg_with(sets):
    return {"providers": {}, "accounts": [], "devices": {}, "api_key_sets": deepcopy(sets)}


def test_known_providers():
    check("anthropic, openai and openrouter have fixed upstreams",
          K.API_ORIGINS == {"anthropic": "https://api.anthropic.com", "openai": "https://api.openai.com",
                            "openrouter": "https://openrouter.ai/api"}, K.API_ORIGINS)
    for provider, upstream in (("openrouter", None), ("openrouter", "https://openrouter.ai/api"),
                               ("openrouter", "https://openrouter.ai/api/"), ("openrouter", "https://openrouter.ai/api/v1"),
                               ("openrouter", "https://openrouter.ai/api/v1/"), ("openai", "https://api.openai.com/v1"),
                               ("openai", "https://api.openai.com/"), ("anthropic", "https://api.anthropic.com")):
        spec = {"provider": provider, "keys": ["k"]} | ({"upstream": upstream} if upstream else {})
        check(f"a {provider} set loads with upstream {upstream}",
              refusal(K.key_sets, cfg_with({"s": spec})) is None, refusal(K.key_sets, cfg_with({"s": spec})))
    for upstream in ("https://eu.openrouter.ai/api", "https://proxy.test/router/"):
        spec = {"provider": "openrouter", "upstream": upstream, "keys": ["k"]}
        check(f"an openrouter set stored with {upstream} still loads, as before the fixed URL",
              refusal(K.key_sets, cfg_with({"s": spec})) is None, refusal(K.key_sets, cfg_with({"s": spec})))
    message = refusal(K.key_sets, cfg_with({"secret-name": {"provider": "openai", "upstream": "https://proxy.test/v1",
                                                            "keys": ["k"]}}))
    check("another URL for a known provider is refused with the fixed URL and the way out",
          message is not None and "https://api.openai.com" in message and "provider name" in message
          and "api_key_sets entry 1" in message and "secret-name" not in message and "proxy.test" not in message,
          message)
    message = refusal(K.key_sets, cfg_with({"s": {"provider": "groq", "keys": ["k"]}}))
    check("a custom provider still needs an HTTP(S) upstream", message is not None and "upstream" in message, message)
    message = refusal(K.key_sets, cfg_with({"s": {"provider": "openrouter", "keys": ["k"], "extra": 1}}))
    check("unknown fields are still refused", message is not None and "api_key_sets entry 1" in message, message)
    sets = {"a": {"provider": "openrouter", "keys": ["k"]},
            "b": {"provider": "openrouter", "upstream": "https://openrouter.ai/api/", "keys": ["l"]}}
    check("sets on the openrouter path with and without the stored default URL share one upstream",
          refusal(K.key_sets, cfg_with(sets)) is None)
    check("a stored openrouter upstream ending in /v1 is used as stored, as before, not as the default",
          K.set_upstream("x", "openrouter", "https://openrouter.ai/api/v1") == "https://openrouter.ai/api/v1"
          and refusal(K.key_sets, cfg_with({"a": sets["a"], "b": sets["b"] | {"upstream": "https://openrouter.ai/api/v1"}}))
          is not None)
    check("anthropic and openai, which never took a URL, still accept theirs with /v1",
          K.set_upstream("x", "openai", "https://api.openai.com/v1") == "https://api.openai.com")


def add_body(cfg, body):
    return K.apply(cfg, {"action": "add_api_key", **body})


def add(cfg, **body):
    return add_body(cfg, body)


def test_add_api_key():
    cfg = cfg_with({})
    result = add(cfg, set="Test", api_key="voice-bridge-tests", provider="openai", upstream="https://api.openai.com/v1",
                 position=0)
    check("the panel's request that failed now adds the key, and the set stores no upstream",
          cfg["api_key_sets"] == {"Test": {"provider": "openai", "keys": ["voice-bridge-tests"]}}
          and result["upstream"] == "https://api.openai.com", (cfg["api_key_sets"], result))
    result = add(cfg, set="router", api_key="r1", provider="openrouter")
    check("a new openrouter set needs no upstream and stores none",
          cfg["api_key_sets"]["router"] == {"provider": "openrouter", "keys": ["r1"]}
          and result["upstream"] == "https://openrouter.ai/api", result)
    add(cfg, set="router", api_key="r2", upstream="https://openrouter.ai/api/v1/")
    check("the known URL for an existing set is no change of URL", cfg["api_key_sets"]["router"]["keys"] == ["r1", "r2"])
    for body, expected in (
            ({"set": "Other", "api_key": "x", "provider": "openai", "upstream": "https://proxy.test/v1"},
             ["API key set 'Other'", "https://api.openai.com", "provider name"]),
            ({"set": "Custom", "api_key": "x", "provider": "groq"}, ["API key set 'Custom'", "URL"]),
            ({"set": "Custom", "api_key": "x", "provider": "groq", "upstream": "ftp://x.test"},
             ["API key set 'Custom'", "HTTP(S)"]),
            ({"set": "Custom", "api_key": "x", "provider": "Bad Name", "upstream": "https://x.test"},
             ["API key set 'Custom'", "provider"]),
            ({"set": "router", "api_key": "x", "upstream": "https://eu.openrouter.ai/api"},
             ["API key set 'router'", "https://openrouter.ai/api", "fixed"]),
            ({"set": "Claude", "api_key": "x", "provider": "anthropic", "upstream": "https://proxy.test"},
             ["API key set 'Claude'", "https://api.anthropic.com", "provider name"]),
            ({"set": "router", "api_key": "x", "provider": "openai"}, ["API key set 'router'", "openrouter"])):
        before = deepcopy(cfg)
        message = refusal(add_body, cfg, body)
        check(f"refused, naming the set and what is wrong: {body}",
              message is not None and all(part in message for part in expected)
              and cfg["api_key_sets"] == before["api_key_sets"], message)
    stored = cfg_with({"legacy": {"provider": "openrouter", "upstream": "https://openrouter.ai/api", "keys": ["a"]}})
    result = add(stored, set="legacy", api_key="b")
    check("an openrouter set stored with its upstream keeps it and takes more keys",
          stored["api_key_sets"]["legacy"] == {"provider": "openrouter", "upstream": "https://openrouter.ai/api",
                                               "keys": ["a", "b"]} and result["upstream"] == "https://openrouter.ai/api")
    eu = cfg_with({})
    result = add(eu, set="eu", api_key="e", provider="openrouter", upstream="https://eu.openrouter.ai/api")
    check("a new openrouter set given another URL, from the CLI, stores it as before",
          eu["api_key_sets"]["eu"] == {"provider": "openrouter", "upstream": "https://eu.openrouter.ai/api", "keys": ["e"]}
          and result["upstream"] == "https://eu.openrouter.ai/api", result)
    add(eu, set="eu", api_key="f", upstream="https://eu.openrouter.ai/api/")
    check("and that URL again is no change of URL", eu["api_key_sets"]["eu"]["keys"] == ["e", "f"])
    eu = cfg_with({})
    result = add(eu, set="eu", api_key="e", provider="openrouter", upstream="https://eu.openrouter.ai/api/v1/")
    check("a URL given with a new openrouter set loses a trailing /v1",
          eu["api_key_sets"]["eu"]["upstream"] == "https://eu.openrouter.ai/api" == result["upstream"], result)
    lan = cfg_with({})
    result = add(lan, set="lan", api_key="l", provider="lan", upstream="https://lan.test/base/v1/")
    check("a new custom set stores its URL before /v1, since clients use https://HOST/NAME/v1",
          lan["api_key_sets"]["lan"] == {"provider": "lan", "upstream": "https://lan.test/base", "keys": ["l"]}
          and result["upstream"] == "https://lan.test/base", result)
    stored = cfg_with({"lan": {"provider": "lan", "upstream": "https://lan.test/v1", "keys": ["a"]}})
    add(stored, set="lan", api_key="b", upstream="https://lan.test/v1")
    check("an existing custom set stored with /v1 keeps it and takes its own URL again",
          stored["api_key_sets"]["lan"] == {"provider": "lan", "upstream": "https://lan.test/v1", "keys": ["a", "b"]})
    # A second set on a provider path takes the stored upstream of the sets already there, as on 298cde8.
    for provider, stored_url in (("lan", "https://lan.test/v1"), ("openrouter", "https://openrouter.ai/api/v1"),
                                 ("openrouter", "https://eu.openrouter.ai/api")):
        for given in (stored_url, stored_url + "/", None):
            cfg = cfg_with({"first": {"provider": provider, "upstream": stored_url, "keys": ["a"]}})
            body = {"set": "second", "api_key": "b", "provider": provider} | ({"upstream": given} if given else {})
            try:
                result, message = add_body(cfg, body), None
            except ValueError as exc:
                result, message = None, str(exc)
            check(f"a second {provider} set given {given} beside one on {stored_url} takes it as stored",
                  message is None and cfg["api_key_sets"]["second"]
                  == {"provider": provider, "keys": ["b"], "upstream": stored_url}
                  and result["upstream"] == stored_url and result["set_created"] is True, message or result)
    cfg = cfg_with({"first": {"provider": "lan", "upstream": "https://lan.test/v1", "keys": ["a"]}})
    message = refusal(add_body, cfg, {"set": "second", "api_key": "b", "provider": "lan", "upstream": "https://lan.test"})
    check("another URL beside them is still refused, by name",
          message is not None and message.startswith("API key set 'second': sets on the same provider path"), message)
    result = add(cfg_with({}), set="new", api_key="n", provider="lan", upstream="https://x.test/v1/v1")
    check("a new set's result says it was created, with the URL as stored, and the message gives both",
          result["set_created"] is True and result["upstream"] == "https://x.test/v1"
          and result["message"] == "API key 'n' in new set 'new' (lan at https://x.test/v1)", result)
    result = add(cfg_with({"new": {"provider": "lan", "upstream": "https://x.test", "keys": ["n"]}}), set="new", api_key="m")
    check("an existing set's result does not", not result.get("set_created")
          and result["message"] == "API key 'm' in 'new'", result)
    # Refusals of the closing check name the set they are about, not an entry number.
    for sets, body, expected in (
            ({"B": {"provider": "openai", "keys": ["main"]}, "C": {"provider": "openai", "keys": ["c"]}},
             {"set": "A", "api_key": "main", "provider": "openai"}, "API key 'main' is already in set 'B'"),
            ({"B": {"provider": "openai", "keys": ["main"]}, "C": {"provider": "openai", "keys": ["c"]}},
             {"set": "C", "api_key": "main"}, "API key 'main' is already in set 'B'"),
            ({"eu": {"provider": "openrouter", "upstream": "https://eu.openrouter.ai/api", "keys": ["e"]}},
             {"set": "Test", "api_key": "t", "provider": "openrouter", "upstream": "https://openrouter.ai/api"},
             "API key set 'Test': sets on the same provider path must use the same upstream"),
            ({}, {"set": "Static", "api_key": "s", "provider": "openrouter"},
             "API key set 'Static' conflicts with an existing provider name or prefix")):
        cfg = cfg_with(sets)
        cfg["providers"] = {"openrouter": {"kind": "static-bearer", "upstream": "https://openrouter.ai/api",
                                           "token_file": "tokens/or.token"}} if body["set"] == "Static" else {}
        message = refusal(add_body, cfg, body)
        check(f"refused by name: {expected}", message is not None and message.startswith(expected)
              and "api_key_sets entry" not in message, message)


def old_module():
    source = subprocess.run(["git", "-C", str(ROOT), "show", f"{OLD_RELEASE}:api_key_config.py"],
                            capture_output=True, text=True)
    if source.returncode != 0:
        return None
    path = Path(tempfile.mkdtemp()) / "old_api_key_config.py"
    path.write_text(source.stdout)
    spec = importlib.util.spec_from_file_location("old_api_key_config", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_older_release_form():
    sets = {"claude": {"provider": "anthropic", "keys": ["a"]},
            "gpt": {"provider": "openai", "upstream": "https://api.openai.com/v1", "keys": ["b"]},
            "router": {"provider": "openrouter", "keys": ["c"]},
            "router-stored": {"provider": "openrouter", "upstream": "https://openrouter.ai/api/", "keys": ["d"]},
            "lan": {"provider": "lan", "upstream": "https://lan.test/v1", "keys": ["e"]},
            "router-eu": {"provider": "openrouter", "upstream": "https://eu.openrouter.ai/api", "keys": ["f"]},
            "router-v1": {"provider": "openrouter", "upstream": "https://openrouter.ai/api/v1", "keys": ["g"]}}
    before = deepcopy(sets)
    older = K.older_release_sets(sets)
    check("the older form writes the default URL for an openrouter set without one or with it up to a /, "
          "keeps another (/v1 included) as stored, "
          "and drops it for anthropic and openai",
          older == {"claude": {"provider": "anthropic", "keys": ["a"]},
                    "gpt": {"provider": "openai", "keys": ["b"]},
                    "router": {"provider": "openrouter", "upstream": "https://openrouter.ai/api", "keys": ["c"]},
                    "router-stored": {"provider": "openrouter", "upstream": "https://openrouter.ai/api", "keys": ["d"]},
                    "lan": {"provider": "lan", "upstream": "https://lan.test/v1", "keys": ["e"]},
                    "router-eu": {"provider": "openrouter", "upstream": "https://eu.openrouter.ai/api", "keys": ["f"]},
                    "router-v1": {"provider": "openrouter", "upstream": "https://openrouter.ai/api/v1", "keys": ["g"]}}
          and sets == before, older)
    check("and keeps an openrouter entry's other fields",
          K.older_release_sets({"o": {"provider": "openrouter", "keys": ["g"], "extra": 1}})
          == {"o": {"provider": "openrouter", "keys": ["g"], "extra": 1, "upstream": "https://openrouter.ai/api"}})
    paths = [{k: v for k, v in older.items() if k not in ("router-eu", "router-v1")}, {"router-eu": older["router-eu"]},
             {"router-v1": older["router-v1"]}]
    check("this release reads the older form", all(refusal(K.key_sets, cfg_with(part)) is None for part in paths))
    check("a malformed entry passes through unchanged", K.older_release_sets({"x": ["junk"]}) == {"x": ["junk"]})
    old = old_module()
    if old is None:
        print(f"skip: git has no {OLD_RELEASE}")
        return
    check(f"{OLD_RELEASE}'s validator refuses an openrouter set without upstream",
          refusal(old.key_sets, cfg_with({"router": {"provider": "openrouter", "keys": ["c"]}})) is not None)
    check(f"{OLD_RELEASE}'s validator reads the older form",
          all(refusal(old.key_sets, cfg_with(part)) is None for part in paths), [refusal(old.key_sets, cfg_with(p)) for p in paths])


ROUTE = r"""
import asyncio, json, sys, httpx
import rotator as R
seen = []
def answer(request):
    seen.append(request)
    return httpx.Response(200, json={"usage": {"input_tokens": 10, "output_tokens": 5, "cost": 0.25}})
route = R.API_KEY_SETS["router"]
route.client._mounts.clear()
route.client._transport = httpx.MockTransport(answer)
async def main():
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=R.app), base_url="http://proxy") as client:
        response = await client.post("/openrouter/v1/chat/completions", json={"model": "m"},
                                     headers={"authorization": "Bearer fake-desk-key"})
    record = json.loads(R.AUDIT_PATH.read_text().splitlines()[-1])
    print(json.dumps({"status": response.status_code, "url": str(seen[-1].url),
                      "auth": seen[-1].headers["authorization"], "openrouter": route.openrouter,
                      "billed": [record.get("billed_cost_usd"), record.get("billed_cost_source")]}))
asyncio.run(main())
"""


def test_stored_openrouter_upstreams():
    for upstream, url, billed in (
            ("https://eu.openrouter.ai/api", "https://eu.openrouter.ai/api/v1/chat/completions", [0.25, "upstream"]),
            ("https://proxy.test/router/", "https://proxy.test/router/v1/chat/completions", [None, None]),
            (None, "https://openrouter.ai/api/v1/chat/completions", [0.25, "upstream"]),
            ("https://openrouter.ai/api/v1", "https://openrouter.ai/api/v1/v1/chat/completions", [0.25, "upstream"])):
        base = Path(tempfile.mkdtemp())
        (base / "tokens").mkdir()
        (base / "tokens" / "sub.token").write_text("fake-subscription")
        (base / "tokens" / "api-key.r1.token").write_text("fake-secret-r1")
        (base / "tokens" / "api-key.r1.token").chmod(0o600)
        spec = {"provider": "openrouter", "keys": ["r1"]} | ({"upstream": upstream} if upstream else {})
        (base / "config.json").write_text(json.dumps({
            "accounts": [{"name": "sub", "token_file": "tokens/sub.token"}],
            "devices": {"desk": {"key": "fake-desk-key", "providers": ["openrouter"],
                                 "api_key_pins": {"openrouter": "router"}}},
            "api_key_sets": {"router": spec}}))
        env = {k: v for k, v in os.environ.items() if not k.startswith("CLAUDE_ROTATE_")} | {
            "CLAUDE_ROTATE_CONFIG": str(base / "config.json"), "CLAUDE_ROTATE_STATE": str(base / "state.json"),
            "CLAUDE_ROTATE_AUDIT": str(base / "audit.jsonl")}
        child = subprocess.run([sys.executable, "-c", ROUTE], cwd=ROOT, env=env, capture_output=True, text=True,
                               timeout=60)
        result = json.loads(child.stdout.splitlines()[-1]) if child.returncode == 0 else child.stderr[-2000:]
        check(f"an openrouter set on {upstream or 'the default URL'} loads and routes there with Bearer auth, "
              f"billed {billed}",
              isinstance(result, dict) and result == {"status": 200, "url": url, "auth": "Bearer fake-secret-r1",
                                                      "openrouter": billed[0] is not None, "billed": billed}, result)


if __name__ == "__main__":
    test_known_providers()
    test_add_api_key()
    test_older_release_form()
    test_stored_openrouter_upstreams()
    print(f"{PASS} API key provider checks passed")
