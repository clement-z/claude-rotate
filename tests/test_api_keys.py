"""Strict API-key forwarding through the real ASGI routes with synthetic upstreams."""
import asyncio
import gzip
import json
import os
import subprocess
import sys
import time
import tempfile
import zlib
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
BASE = Path(tempfile.mkdtemp())
(BASE / "tokens").mkdir()
(BASE / "tokens" / "sub.token").write_text("fake-subscription")
key_names = ["primary", "backup", "last", "openai-paid", "router-paid"]
for name in key_names:
    path = BASE / "tokens" / f"api-key.{name}.token"
    path.write_text(f"fake-secret-{name}")
    path.chmod(0o600)
cfg = {
    "accounts": [{"name": "sub", "token_file": "tokens/sub.token"}],
    "providers": {"openai": {"kind": "openai-siwc", "images": True}},
    "devices": {
        "desk": {"key": "fake-desk-key", "providers": ["anthropic", "openai", "openrouter"],
                 "api_key_pins": {"anthropic": "claude-paid", "openai": "gpt-paid", "openrouter": "router"}},
        "other": {"key": "fake-other-key", "providers": ["anthropic", "openai", "openrouter"]},
        "unavailable": {"key": "fake-unavailable-key", "providers": ["openai"],
                        "api_key_pins": {"openai": "down-set"}},
    },
    "api_key_sets": {
        "claude-paid": {"provider": "anthropic", "keys": ["primary", "backup", "last"]},
        "gpt-paid": {"provider": "openai", "keys": ["missing-first", "openai-paid"]},
        "down-set": {"provider": "openai", "keys": ["missing-only"]},
        "router": {"provider": "openrouter", "keys": ["router-paid"]},  # the fixed upstream, not stored
    },
    "prices_per_mtok": {"paid-model": [2, 4]},
}
config = BASE / "config.json"
config.write_text(json.dumps(cfg))
os.environ.update(CLAUDE_ROTATE_CONFIG=str(config),
                  CLAUDE_ROTATE_STATE=str(BASE / "state.json"),
                  CLAUDE_ROTATE_AUDIT=str(BASE / "audit.jsonl"))

import rotator as R  # noqa: E402

seen, statuses = [], []


async def no_network(self, request):
    raise AssertionError(f"unexpected network request to {request.url.host}")


httpx.AsyncHTTPTransport.handle_async_request = no_network


class EchoedError(httpx.AsyncByteStream):
    def __init__(self, text):
        self.text = text.encode()

    async def __aiter__(self):
        middle = len(self.text) // 2
        yield self.text[:middle]
        yield self.text[middle:]


def rounded(value):
    if isinstance(value, dict):
        return {k: rounded(v) for k, v in value.items()}
    return round(value, 9) if isinstance(value, float) else value


def answer(req):
    seen.append(req)
    if req.headers.get("x-mock-connect-error"):
        raise httpx.ConnectError("mock connection failure", request=req)
    if req.headers.get("x-mock-empty-usage") == "buffered":
        return httpx.Response(200, json={"usage": {}})
    if req.headers.get("x-mock-empty-usage") == "streamed":
        events = [{"type": "message_start", "message": {"usage": {}}},
                  {"type": "message_delta", "usage": {"output_tokens": 500}}]
        return httpx.Response(200, headers={"content-type": "text/event-stream"},
                              content="".join(f"data: {json.dumps(e)}\n\n" for e in events))
    status = statuses.pop(0) if statuses else 200
    if req.headers.get("x-mock-echo-key"):
        key = req.headers.get("x-api-key") or req.headers["authorization"].removeprefix("Bearer ")
        headers = {"www-authenticate": f'Bearer error_description="invalid {key}"', "x-request-id": "mock-id",
                   "etag": '"upstream-error"', "content-digest": "original"}
        if req.headers["x-mock-echo-key"] == "stream":
            return httpx.Response(status, headers=headers | {"content-type": "text/event-stream"},
                                  stream=EchoedError(f"data: rejected Bearer {key}\n\n"))
        if req.headers["x-mock-echo-key"] == "partial":
            return httpx.Response(status, headers={"www-authenticate": f'Bearer error="key ...{key[-7:]}"',
                                                   "x-error-key": f"{key[:9]}***{key[-4:]}"},
                                  json={"error": f"Incorrect API key provided: {key[:5]}{'*' * 20}{key[-6:]}. "
                                                 f"Not a marker: ...{key[-3:]}, {key[-6:]}, {key[:3]}***, "
                                                 f"{key[1:6]}***"})
        return httpx.Response(status, headers=headers, json={"error": f"rejected Bearer {key}"})
    if req.url.host == "api.anthropic.com":
        doc = {"usage": {"input_tokens": 1000, "output_tokens": 500}}
    else:
        doc = {"usage": {"input_tokens": 1000, "output_tokens": 500}}
        if req.url.host == "openrouter.ai" and not req.headers.get("x-mock-no-cost"):
            doc["usage"]["cost"] = 0.017
            if json.loads(req.content).get("stream"):
                doc["usage"]["cost"] = 0
                event = json.dumps({"type": "response.completed", "response": doc})
                return httpx.Response(200, headers={"content-type": "text/event-stream"},
                                      content=f"data: {event}\n\n")
    return httpx.Response(status, json=doc if status == 200 else {"status": status})


def mock(client):
    client._mounts.clear()
    client._transport = httpx.MockTransport(answer)


async def main():
    for route in R.API_KEY_SETS.values():
        mock(route.client)
    mock(R.client)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=R.app), base_url="http://proxy") as client:
        headers = {"authorization": "Bearer fake-desk-key", "x-api-key": "fake-client-supplied-key",
                   "anthropic-beta": "other-feature, oauth-2025-04-20"}
        body = b'{ "model": "paid-model", "input": "synthetic" }'
        routes = [
            ("/v1/messages", "https://api.anthropic.com/v1/messages", "primary"),
            ("/openai/v1/responses", "https://api.openai.com/v1/responses", "openai-paid"),
            ("/openai/v1/images/generations", "https://api.openai.com/v1/images/generations", "openai-paid"),
            ("/openai/v1/alpha/search", "https://api.openai.com/v1/alpha/search", "openai-paid"),
            ("/openrouter/v1/responses", "https://openrouter.ai/api/v1/responses", "router-paid"),
            ("/openrouter/v1/messages", "https://openrouter.ai/api/v1/messages", "router-paid"),
            ("/v1/chat/completions", "https://api.anthropic.com/v1/chat/completions", "primary"),
        ]
        for path, url, key in routes:
            n = len(seen)
            response = await client.post(path + "?key=fake-desk-key&x=y%20z", headers=headers, content=body)
            assert response.status_code == 200 and len(seen) == n + 1, path
            req = seen[-1]
            assert str(req.url) == url + "?x=y%20z" and req.content == body, path
            if key == "primary":
                assert req.headers["x-api-key"] == "fake-secret-primary", path
                assert req.headers["anthropic-version"] == "2023-06-01", path
                assert req.headers["anthropic-beta"] == "other-feature", path
                assert "authorization" not in req.headers, path
            else:
                assert "x-api-key" not in req.headers and req.headers["authorization"] == f"Bearer fake-secret-{key}", path
        assert R.STATE["accounts"].get("sub", {}).get("auth_failures", 0) == 0
        for codes, expected in [([401, 402, 429], 429), ([429, 500], 500), ([402, 200], 200)]:
            statuses.extend(codes)
            start = len(seen)
            response = await client.post("/v1/messages", headers=headers, content=body)
            assert response.status_code == expected and len(seen) - start == len(codes)
            assert [r.headers["x-api-key"] for r in seen[start:]] == [
                f"fake-secret-{key}" for key in key_names[:len(codes)]]
        assert R.STATE["accounts"].get("sub", {}).get("auth_failures", 0) == 0
        before = len(seen)
        response = await client.post("/openrouter/v1/responses", headers={"authorization": "Bearer fake-other-key"})
        assert response.status_code == 403 and len(seen) == before
        response = await client.post("/openai/v1/responses", headers={"authorization": "Bearer fake-other-key"})
        assert response.status_code == 503 and len(seen) == before  # unpinned SIWC lacks a credential
        response = await client.get("/rotate/stats", headers=headers)
        usage = response.json()["api_keys"]
        assert usage["by_key"]["router-paid"]["billed_cost_usd"] == 0.034
        assert usage["by_key"]["router-paid"]["list_cost_usd"] == 0.008
        assert usage["by_key"]["openai-paid"]["billed_cost_usd"] == 0.012
        assert usage["by_key"]["openai-paid"]["estimated_requests"] == 3
        assert usage["by_device"]["desk"]["billed_cost_usd"] == 0.058
        assert usage["by_device"]["desk"]["list_cost_usd"] == 0.032
        report = response.json()
        assert "paid-model" not in report["by_model"] and "desk" not in report["by_device"]
        assert "paid-model" not in report["periods"]["all"]["model"]
        assert "desk" not in report["periods"]["all"]["device"]
        assert usage["periods"]["7d"]["by_key"]["router-paid"]["billed_cost_usd"] == 0.034
        assert usage["periods"]["30d"]["by_device"]["desk"]["list_cost_usd"] == 0.032
        R.save_rollup()
        persisted = json.loads(R.USAGE_PATH.read_text())
        assert sum(day["by_key"]["router-paid"]["requests"] for day in persisted["api_keys"].values()) == 2
        R.load_rollup()
        assert R.ROLLUP == persisted
        # Code before the API key ledger added API key requests to the device and model totals.
        mixed = {k: deepcopy(v) for k, v in persisted.items() if k != "api_keys"}
        for line in R.AUDIT_PATH.read_text().splitlines():
            rec = json.loads(line)
            if "api_key_set" in rec:
                usage, model = rec.get("usage") or {}, rec.get("model") or "?"
                cost = R.api_cost(rec.get("model"), usage, rec["provider"])
                for kind, key in (("device", rec["device"]), ("model", model)):
                    R.bump(mixed["days"][rec["ts"][:10]][kind], key, usage, cost)
                    R.bump(mixed["total"][kind], key, usage, cost)
        assert rounded(mixed["total"]) != rounded(persisted["total"])
        for legacy in (mixed, mixed | {"api_keys": persisted["api_keys"], "legacy_mixed_api_keys": True}):
            R.USAGE_PATH.write_text(json.dumps(legacy))
            R.load_rollup()
            diff = {k: (R.ROLLUP.get(k), persisted.get(k)) for k in R.ROLLUP.keys() | persisted.keys() if rounded(R.ROLLUP.get(k)) != rounded(persisted.get(k))}
            assert not diff, diff
        assert response.json()["devices"]["desk"]["api_key_pins"] == cfg["devices"]["desk"]["api_key_pins"]
        assert response.json()["by_account"].get("sub") is None
        assert response.json()["by_provider"]["openai"]["requests"] == 1  # the unpinned SIWC failure only
        assert sum(day["openai"]["requests"] for day in R.ROLLUP["providers"].values()) == 1
        audit = R.AUDIT_PATH.read_text()
        assert "fake-secret" not in audit and "fake-client-supplied-key" not in audit
        assert "fake-secret" not in response.text
        R.PANEL_PIN = (1000, b"fake-salt-16-byt", bytes(32))  # panel writes need an unlock
        R.UNLOCKS["fake-unlock-desk"] = ("device:desk", time.time() + 300)
        response = await client.post("/rotate/device-pin", headers=headers | {"cookie": f"{R.UNLOCK_COOKIE}=fake-unlock-desk"},
                                     json={"device": "desk", "use_config": True})
        assert response.status_code == 409
        response = await client.post("/openrouter/v1/responses", headers=headers,
                                     json={"model": "paid-model", "stream": True})
        assert response.status_code == 200 and '"cost": 0' in response.text
        row = json.loads(R.AUDIT_PATH.read_text().splitlines()[-1])
        assert row["billed_cost_usd"] == 0 and row["list_cost_usd"] == 0.004
        assert row["billed_cost_source"] == "upstream" and row["api_key_set"] == "router"
        response = await client.post("/openrouter/v1/responses", headers=headers | {"x-mock-no-cost": "1"},
                                     json={"model": "paid-model"})
        row = json.loads(R.AUDIT_PATH.read_text().splitlines()[-1])
        assert response.status_code == 200 and row["api_key_set"] == "router"
        assert row["billed_cost_usd"] is None and "billed_cost_source" not in row, row  # OpenRouter is not list-priced
        status = (await client.get("/rotate/status", headers=headers)).json()
        assert status["api_key_sets"]["router"]["upstream"] == "https://openrouter.ai/api"
        assert status["api_key_sets"]["gpt-paid"]["upstream"] == "https://api.openai.com"
        assert status["api_key_providers"] == R.api_key_config.API_ORIGINS
        response = await client.post("/v1/messages", headers={"x-api-key": "fake-desk-key",
                                     "anthropic-version": "2025-01-01"}, content=body)
        assert response.status_code == 200 and seen[-1].headers["x-api-key"] == "fake-secret-primary"
        assert seen[-1].headers["anthropic-version"] == "2025-01-01"
        response = await client.post("/openai/v1/responses", headers=headers | {"x-mock-connect-error": "1"}, content=body)
        assert response.status_code == 502
        row = json.loads(R.AUDIT_PATH.read_text().splitlines()[-1])
        assert row["api_key_set"] == "gpt-paid"
        assert sum(day["openai"]["requests"] for day in R.ROLLUP["providers"].values()) == 1
        response = await client.post("/v1/messages", content=body,
                                     headers=headers | {"x-mock-empty-usage": "buffered"})
        assert response.status_code == 200 and response.json() == {"usage": {}}
        row = json.loads(R.AUDIT_PATH.read_text().splitlines()[-1])
        assert row["api_key"] == "primary" and row["usage"] is None
        response = await client.post("/v1/messages", content=body, headers={
            "authorization": "Bearer fake-other-key", "x-mock-empty-usage": "streamed"})
        assert response.status_code == 200 and "message_delta" in response.text
        row = json.loads(R.AUDIT_PATH.read_text().splitlines()[-1])
        assert row["account"] == "sub" and row["usage"]["output_tokens"] == 500
        for encoding, compress in (("gzip", gzip.compress), ("deflate", zlib.compress)):
            wire = compress(body)
            response = await client.post("/openai/v1/responses", content=wire,
                                         headers=headers | {"content-encoding": encoding})
            assert response.status_code == 200 and seen[-1].content == wire
            assert seen[-1].headers["content-encoding"] == encoding
            row = json.loads(R.AUDIT_PATH.read_text().splitlines()[-1])
            assert row["model"] == "paid-model" and row["list_cost_usd"] == row["billed_cost_usd"] == 0.004
            oversized = compress(body + b" " * 1000)
            with patch.object(R, "MAX_REQUEST_BYTES", 96):
                response = await client.post("/openai/v1/responses", content=oversized,
                                             headers=headers | {"content-encoding": encoding})
            assert response.status_code == 200 and seen[-1].content == oversized
            row = json.loads(R.AUDIT_PATH.read_text().splitlines()[-1])
            assert row["model"] is None and row["list_cost_usd"] is None
        for path, style, codes in (("/openai/v1/responses", "json", [401]),
                                   ("/v1/messages", "stream", [401, 402, 429])):
            statuses.extend(codes)
            response = await client.post(path, content=body, headers=headers | {"x-mock-echo-key": style})
            assert response.status_code == codes[-1] and "rejected Bearer [redacted]" in response.text
            assert response.headers["www-authenticate"] == 'Bearer error_description="invalid [redacted]"'
            assert response.headers["x-request-id"] == "mock-id"
            assert "etag" not in response.headers and "content-digest" not in response.headers
            assert "fake-secret" not in R.AUDIT_PATH.read_text()
        statuses.append(401)
        response = await client.post("/openai/v1/responses", content=body,
                                     headers=headers | {"x-mock-echo-key": "partial"})
        key = seen[-1].headers["authorization"].removeprefix("Bearer ")
        assert response.json()["error"] == (f"Incorrect API key provided: [redacted]{'*' * 20}[redacted]. "
                                            f"Not a marker: ...{key[-3:]}, {key[-6:]}, {key[:3]}***, "
                                            f"{key[1:6]}***"), response.text
        assert response.headers["www-authenticate"] == 'Bearer error="key ...[redacted]"'
        assert response.headers["x-error-key"] == "[redacted]***[redacted]"
        statuses.extend([401, 402, 401])
        assert (await client.post("/v1/messages", headers=headers, content=body)).status_code == 401
        assert R.API_KEY_SETS["claude-paid"].status()["rejected"] == key_names[:3]
        assert ("api_key_set_failing", "claude-paid") in R.webhook_alerts(time.time())
        statuses.extend([401, 200])
        assert (await client.post("/v1/messages", headers=headers, content=body)).status_code == 200
        assert R.API_KEY_SETS["claude-paid"].status()["rejected"] == ["primary"]
        alert = R.webhook_alerts(time.time()).get(("api_key_set_failing", "claude-paid"))
        assert alert and "Some keys" in alert["detail"], alert
        assert (await client.post("/v1/messages", headers=headers, content=body)).status_code == 200
        assert R.API_KEY_SETS["claude-paid"].status()["rejected"] == []
        assert ("api_key_set_failing", "claude-paid") not in R.webhook_alerts(time.time())
        before = len(seen)
        response = await client.post("/openai/v1/responses", content=body,
                                     headers={"authorization": "Bearer fake-unavailable-key"})
        assert response.status_code == 503 and "down-set" in response.text and len(seen) == before
        status = (await client.get("/rotate/status", headers=headers)).json()
        assert status["api_key_sets"]["down-set"]["state"] == "down"
        assert status["api_key_sets"]["gpt-paid"]["unavailable"] == ["missing-first"]
        stats = (await client.get("/rotate/stats", headers=headers)).json()
        assert any("down-set" in alert["text"] for alert in stats["alerts"])


def validate_startup():
    failures = []
    for section, name, value, message in (
        ("api_key_sets", "duplicate", {"provider": "openai", "keys": ["primary"]}, "unique across sets"),
        ("api_key_sets", "native", {"provider": "anthropic", "upstream": "https://fake.test", "keys": ["extra"]},
         "anthropic always uses https://api.anthropic.com"),
        ("api_key_sets", "bad", {"provider": "v1", "keys": ["extra"]}, "valid provider"),
        ("api_key_sets", "bad", {"provider": "test", "upstream": "https://u@fake.test", "keys": ["extra"]},
         "upstream"),
        ("api_key_sets", "bad", {"provider": "test", "upstream": "https://fake.test", "keys": ["../token"]},
         "distinct key names"),
        ("providers", "legacy", {"kind": "static-bearer", "upstream": "https://legacy.test",
                                  "token_file": "tokens/api-key.primary.token"}, "reserved for API key sets"),
        ("devices", "desk", {"key": "fake", "providers": ["anthropic"],
                              "api_key_pins": {"anthropic": "gpt-paid"}}, "same provider"),
        ("devices", "desk", {"key": "fake", "providers": ["anthropic"],
                              "api_key_pins": {"openai": "gpt-paid"}}, "granted providers"),
        ("devices", "desk", {"key": "fake", "account_pin": {"account": "sub", "mode": "strict"},
                              "api_key_pins": {"anthropic": "claude-paid"}}, "conflicts with account_pin"),
    ):
        candidate = deepcopy(cfg)
        candidate[section][name] = value
        failures.append((candidate, message))
    def startup(candidate, command="import rotator"):
        config.write_text(json.dumps(candidate))
        return subprocess.run([sys.executable, "-c", command], capture_output=True, text=True, timeout=15)
    for candidate, message in failures:
        child = startup(candidate)
        assert child.returncode != 0 and message in child.stderr, (message, child.stderr)
        assert "fake-secret" not in child.stderr
    path = BASE / "tokens" / "api-key.primary.token"
    check_unavailable = ('import rotator as R; assert "primary" in '
                         'R.API_KEY_SETS["claude-paid"].status()["unavailable"]')
    path.chmod(0o640)
    assert startup(cfg, check_unavailable).returncode == 0
    path.chmod(0o600)
    target = BASE / "tokens" / "api-key.other.token"
    path.rename(target)
    path.symlink_to(target)
    assert startup(cfg, check_unavailable).returncode == 0
    path.unlink()
    path.symlink_to(path.name)
    assert startup(cfg, check_unavailable).returncode == 0
    path.unlink()
    path.touch(mode=0o600)
    assert startup(cfg, check_unavailable).returncode == 0
    path.unlink()
    target.rename(path)
    candidate = deepcopy(cfg)
    candidate["providers"]["legacy"] = {"kind": "static-bearer", "upstream": "https://legacy.test",
                                        "token_file": "tokens/legacy.token"}
    alias = BASE / "tokens" / "legacy.token"
    shared = ('import rotator as R; status = R.API_KEY_SETS["claude-paid"].status(); '
              'assert status["unavailable"] == ["primary"] and status["state"] in ("degraded", "down"), status')
    check_config = f"""
import runpy, sys
import providers
seen, original = [], providers.APIKeySet.load_key
providers.APIKeySet.load_key = staticmethod(lambda directory, name: seen.append(name) or original(directory, name))
sys.argv = ["rotator.py", "--check-config"]
try:
    runpy.run_path({str(Path(__file__).resolve().parent.parent / "rotator.py")!r}, run_name="__main__")
except SystemExit as exc:
    print("read", sorted(set(seen)))
    sys.exit(exc.code)
"""
    for link in (alias.symlink_to, alias.hardlink_to):
        link(path)
        child = startup(candidate, shared)
        assert child.returncode == 0 and "API key 'primary' shares a credential file" in child.stderr, child.stderr
        assert "fake-secret" not in child.stderr
        child = startup(candidate, check_config)
        read = next(line for line in child.stdout.splitlines() if line.startswith("read "))
        assert child.returncode == 0 and "'backup'" in read and "'primary'" not in read, child
        alias.unlink()
    second = BASE / "tokens" / "api-key.secondary.token"
    candidate = deepcopy(cfg)
    candidate["api_key_sets"]["claude-paid"]["keys"].append("secondary")
    second.hardlink_to(path)
    child = startup(candidate, 'import rotator as R; '
                    'assert R.API_KEY_SETS["claude-paid"].status()["unavailable"] == ["primary", "secondary"]')
    assert child.returncode == 0, child.stderr
    second.unlink()


if __name__ == "__main__":
    asyncio.run(main())
    validate_startup()
    print("API key routing and cost checks passed")
