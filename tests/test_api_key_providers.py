"""Known API key providers (anthropic, openai, openrouter): a fixed upstream, no stored URL,
and a form an older release still reads.

  python3 tests/test_api_key_providers.py
"""
import importlib.util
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
            "b": {"provider": "openrouter", "upstream": "https://openrouter.ai/api/v1", "keys": ["l"]}}
    check("sets on the openrouter path with and without the stored origin share one upstream",
          refusal(K.key_sets, cfg_with(sets)) is None)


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
             ["API key set 'router'", "https://openrouter.ai/api"]),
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
    result = add(cfg_with({}), set="lan", api_key="l", provider="lan", upstream="https://lan.test/v1/")
    check("a custom provider's set stores its URL", result["upstream"] == "https://lan.test/v1", result)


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
            "router-stored": {"provider": "openrouter", "upstream": "https://openrouter.ai/api/v1", "keys": ["d"]},
            "lan": {"provider": "lan", "upstream": "https://lan.test/v1", "keys": ["e"]}}
    before = deepcopy(sets)
    older = K.older_release_sets(sets)
    check("the older form writes the origin for openrouter and drops it for the others",
          older == {"claude": {"provider": "anthropic", "keys": ["a"]},
                    "gpt": {"provider": "openai", "keys": ["b"]},
                    "router": {"provider": "openrouter", "upstream": "https://openrouter.ai/api", "keys": ["c"]},
                    "router-stored": {"provider": "openrouter", "upstream": "https://openrouter.ai/api", "keys": ["d"]},
                    "lan": {"provider": "lan", "upstream": "https://lan.test/v1", "keys": ["e"]}}
          and sets == before, older)
    check("this release reads the older form", refusal(K.key_sets, cfg_with(older)) is None)
    check("a malformed entry passes through unchanged", K.older_release_sets({"x": ["junk"]}) == {"x": ["junk"]})
    old = old_module()
    if old is None:
        print(f"skip: git has no {OLD_RELEASE}")
        return
    check(f"{OLD_RELEASE}'s validator refuses an openrouter set without upstream",
          refusal(old.key_sets, cfg_with({"router": {"provider": "openrouter", "keys": ["c"]}})) is not None)
    check(f"{OLD_RELEASE}'s validator reads the older form", refusal(old.key_sets, cfg_with(older)) is None,
          refusal(old.key_sets, cfg_with(older)))


if __name__ == "__main__":
    test_known_providers()
    test_add_api_key()
    test_older_release_form()
    print(f"{PASS} API key provider checks passed")
