"""Abliterator and AI Horde: exact live model ids, keys by id, a connection test that proves the key.

The model ids are the ones the providers' own catalogues published on 2026-12-08; these tests pin
them so a typo can never ship as a "configured" model.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import httpx
import pytest

from blackthorn import api as api_module
from blackthorn.llm import LLMError, _stream_once
from blackthorn.route import (ABLITERATOR_KEY, AI_HORDE_KEY, AI_HORDE_ANON_KEY, PROVIDER_KEYS_SETTING, Route, RouteError)

pytestmark = pytest.mark.asyncio

ABL_KEY = "sk-abl-v1-savedkey-0000000001"


async def test_both_providers_are_in_the_catalogue_with_their_live_ids(stack):
    async with httpx.AsyncClient() as c:
        listing = (await c.get(f"{stack.url}/api/providers")).json()
        providers = {p["id"]: p for p in listing["providers"]}
        abl, horde = providers["abliterator"], providers["horde"]
        assert abl["model"] == "kimi-k3.1-pro-abliterated"
        assert abl["base_url"] == "https://abliterator.ai", "…/v1 is stripped: the client appends /v1 itself"
        assert abl["tools"] is True
        assert horde["model"] == "koboldcpp/Gemma-4-E4B-it-Ultra-Uncensored-Heretic"
        assert horde["base_url"] == "https://oai.stablehorde.net", "the OpenAI-compatible front"
        assert horde["anonymous"] is True and horde["available"] is True
        assert abl["available"] is False and "key" in abl["reason"]
        models = (await c.get(f"{stack.url}/api/models")).json()["models"]
        ids = {m["id"] for m in models}
        assert {ABLITERATOR_KEY, AI_HORDE_KEY} <= ids
        horde_entry = next(m for m in models if m["id"] == AI_HORDE_KEY)
        assert horde_entry["available"] is True and horde_entry["tools"] is True


async def test_saved_keys_drive_the_routes_and_are_never_echoed(stack):
    async with httpx.AsyncClient() as c:
        added = await c.post(f"{stack.url}/api/providers/keys",
                             json={"provider": "abliterator", "key": f"  {ABL_KEY}  "})
        assert added.status_code == 200, added.text
        assert added.json()["added"] is True and added.json()["total"] == 1
        assert ABL_KEY not in added.text and "savedkey" not in added.text

        again = (await c.post(f"{stack.url}/api/providers/keys",
                              json={"provider": "abliterator", "key": ABL_KEY})).json()
        assert again["added"] is False and again["total"] == 1, "a duplicate changes nothing"

        listing = (await c.get(f"{stack.url}/api/providers")).json()
        row = next(p for p in listing["providers"] if p["id"] == "abliterator")
        assert row["available"] is True and row["key_source"] == "settings"
        assert "savedkey" not in json.dumps(listing), "only the public id and a masked label leave the server"
        assert json.loads(await stack.services.store.get_setting(PROVIDER_KEYS_SETTING)) == {"abliterator": [ABL_KEY], "horde": [], "freellm": []}

        route = await stack.services.resolver.get(model=ABLITERATOR_KEY)
        assert route.api_key == ABL_KEY and route.provider == "abliterator" and route.model == "kimi-k3.1-pro-abliterated"

        # The Horde serves an anonymous key when no personal one is saved: a real route, not an error.
        horde = await stack.services.resolver.get(model=AI_HORDE_KEY)
        assert horde.api_key == AI_HORDE_ANON_KEY and horde.provider == "horde"

        # A key for an unknown provider is a client error, and a key with spaces is refused.
        unknown = await c.post(f"{stack.url}/api/providers/keys", json={"provider": "other", "key": "x" * 16})
        assert unknown.status_code == 422
        spaced = await c.post(f"{stack.url}/api/providers/keys",
                              json={"provider": "horde", "key": "abc defghijklmnop"})
        assert spaced.status_code == 400 and spaced.json()["detail"]["code"] == "invalid_key"

        removed = await c.delete(f"{stack.url}/api/providers/abliterator/keys/{added.json()['id']}")
        assert removed.status_code == 200 and removed.json()["total"] == 0
        missing = await c.delete(f"{stack.url}/api/providers/abliterator/keys/does-not-exist")
        assert missing.status_code == 404
        with pytest.raises(RouteError) as refused:
            await stack.services.resolver.get(model=ABLITERATOR_KEY)
        assert refused.value.code == "model_unconfigured"


async def test_connection_test_proves_the_key_with_a_completion_and_reports_latency(stack, monkeypatch):
    seen: list = []

    class FakeResponse:
        status_code = 200
        text = ""

        def json(self):
            return {"choices": [{"message": {"content": "OK"}}]}

    class FakeClient:
        def __init__(self, *args, **kwargs):
            seen.append(kwargs)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def post(self, url, headers=None, json=None):
            seen.append(("POST", url, dict(headers or {}), json))
            return FakeResponse()

    # Only the endpoint's outbound client is replaced; the app and the test keep the real one.
    monkeypatch.setattr(api_module, "httpx", SimpleNamespace(AsyncClient=FakeClient, Timeout=httpx.Timeout))
    await stack.services.store.set_setting(PROVIDER_KEYS_SETTING, json.dumps({"abliterator": [ABL_KEY]}))
    async with httpx.AsyncClient() as c:
        result = await c.post(f"{stack.url}/api/providers/abliterator/test")
        assert result.status_code == 200, result.text
        body = result.json()
        assert body["ok"] is True and body["sample"] == "OK" and body["latency_ms"] >= 0
        assert ABL_KEY not in result.text
        posts = [s for s in seen if isinstance(s, tuple)]
        assert posts and posts[0][1] == "https://abliterator.ai/v1/chat/completions"
        assert posts[0][2]["Authorization"] == f"Bearer {ABL_KEY}"
        assert posts[0][3]["model"] == "kimi-k3.1-pro-abliterated"
        assert posts[0][3]["max_tokens"] == 16, "a model list is public; only a completion proves a key"
        # Without any key the test says so instead of pretending (removing the key through the API).
        ident = next(k["id"] for k in (await c.get(f"{stack.url}/api/providers")).json()["providers"][0]["keys"])
        assert (await c.delete(f"{stack.url}/api/providers/abliterator/keys/{ident}")).status_code == 200
        none = await c.post(f"{stack.url}/api/providers/abliterator/test")
        assert none.status_code == 409 and none.json()["detail"]["code"] == "no_key"


async def test_horde_route_gets_a_first_byte_floor():
    """A queued Horde model can take minutes to its first token; the generic watchdog must not abort it."""
    recorded: dict = {}

    class FakeStream:
        def __init__(self, *args, **kwargs):
            recorded.update(kwargs)

        async def __aenter__(self):
            raise httpx.ReadTimeout("no first byte yet")

        async def __aexit__(self, *exc):
            return False

    class FakeClient:
        def stream(self, *args, **kwargs):
            return FakeStream(*args, **kwargs)

    route = Route(url="https://oai.stablehorde.net", api_key=AI_HORDE_ANON_KEY, model="m", provider="horde")
    with pytest.raises(LLMError) as stalled:
        async for _ in _stream_once(route, [{"role": "user", "content": "hi"}], client=FakeClient(),
                                    first_byte_timeout=45.0, idle_timeout=150.0):
            pass
    assert stalled.value.code == "model_stalled"
    assert recorded["timeout"].read >= 300.0, "the idle clock is raised for the Horde front"


async def test_horde_kudos_limit_is_a_capacity_limit_not_a_rejected_key(monkeypatch):
    """HTTP 403 KudosUpfront means the account's workers serve only so many tokens.

    When the conversation fits, the same request is repeated once with the completion allowance
    fitted under the stated limit; when it does not fit, the error names the limit and the need.
    """
    from blackthorn import llm as llm_module

    class Reply:
        def __init__(self, status, payload=None, lines=()):
            self.status_code, self._payload, self._lines = status, payload, list(lines)

        async def aread(self):
            return json.dumps(self._payload).encode()

        async def aiter_lines(self):
            for line in self._lines:
                yield line

    class Client:
        def __init__(self, replies):
            self.replies, self.bodies = list(replies), []

        def stream(self, method, url, **kwargs):
            self.bodies.append(kwargs["json"])

            class Ctx:
                async def __aenter__(self_inner):
                    return self.replies.pop(0)

                async def __aexit__(self_inner, *exc):
                    return False
            return Ctx()

    kudos = {"error": {"message": "The workers eligible for this request currently serve up to 3017 tokens "
                                  "without kudos held upfront. This request needs 2730.67 kudos held upfront.",
                       "code": "KudosUpfront"}}
    ok = [ 'data: {"id":"c1","object":"chat.completion.chunk","model":"m","choices":[{"index":0,"delta":{"content":"OK"}}]}',
           'data: {"id":"c1","object":"chat.completion.chunk","model":"m","choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}',
           "data: [DONE]"]
    monkeypatch.setattr(llm_module, "_HORDE_ALLOWANCE", {})
    route = Route(url="https://oai.stablehorde.net", api_key=AI_HORDE_ANON_KEY, model="m", provider="horde", label="M")
    conversation = [{"role": "system", "content": "You are Blackthorn. " * 40}, {"role": "user", "content": "hi"}]

    # 1. The conversation fits: refused once, then sent again with an allowance that fits.
    client = Client([Reply(403, kudos), Reply(200, lines=ok)])
    events = [e async for e in llm_module.stream_chat(route, conversation, client=client, first_byte_timeout=45, idle_timeout=60)]
    assert [e["t"] for e in events] == ["notice", "content", "finish"], events
    assert "reduced to" in events[0]["v"]
    first, second = client.bodies
    assert first["max_tokens"] == 8192 and 64 <= second["max_tokens"] <= 3017 - 200
    assert llm_module._HORDE_ALLOWANCE == {"m": 3017}

    # 2. A learned limit is applied to the next request without a refusal first.
    client = Client([Reply(200, lines=ok)])
    _ = [e async for e in llm_module.stream_chat(route, conversation, client=client, first_byte_timeout=45, idle_timeout=60)]
    assert client.bodies[0]["max_tokens"] < 8192

    # 3. The conversation alone exceeds the limit: a clear, final error that is not about the key.
    client = Client([Reply(403, kudos)])
    big = [{"role": "system", "content": "x" * 16000}, {"role": "user", "content": "hi"}]
    with pytest.raises(LLMError) as refused:
        async for _ in llm_module.stream_chat(route, big, client=client, first_byte_timeout=45, idle_timeout=60):
            pass
    assert refused.value.code == "model_capacity" and refused.value.status == 403
    assert "up to 3017 tokens" in refused.value.message and "kudos" in refused.value.message
    assert len(client.bodies) == 1

    # 4. The fit uses the front's own count of a prompt once it reported one: an estimate that is a
    #    third too high must not refuse a request that fits.
    llm_module._HORDE_CALIBRATION.clear()
    llm_module._HORDE_CALIBRATION["m"] = 0.66
    client = Client([Reply(403, kudos), Reply(200, lines=ok)])
    tight = [{"role": "system", "content": "You are Blackthorn. " * 85}, {"role": "user", "content": "hi"}]
    events = [e async for e in llm_module.stream_chat(route, tight, client=client, first_byte_timeout=45, idle_timeout=60)]
    assert events[0]["t"] == "notice" and client.bodies[1]["max_tokens"] >= 64, (events, client.bodies)
    client = Client([Reply(403, kudos)])
    with pytest.raises(LLMError) as still_too_big:
        async for _ in llm_module.stream_chat(route, big, client=client, first_byte_timeout=45, idle_timeout=60):
            pass
    assert still_too_big.value.code == "model_capacity", "even a calibrated count of a large prompt cannot fit"
    llm_module._HORDE_CALIBRATION.clear()

    # 5. A real key rejection (401) is still a key rejection, with the provider's own words.
    client = Client([Reply(401, {"error": {"message": "No user matching sent API Key.", "code": "InvalidAPIKey"}})])
    with pytest.raises(LLMError) as rejected:
        async for _ in llm_module.stream_chat(route, conversation, client=client, first_byte_timeout=45, idle_timeout=60):
            pass
    assert rejected.value.code == "model_auth" and "No user matching sent API Key" in rejected.value.message


async def test_freellm_is_listed_keyless_and_tested_with_no_authorization_header(stack, monkeypatch):
    """APIsFreeLLM needs no key: listed and available, and called without an Authorization header."""
    seen: list = []

    class FakeResponse:
        status_code = 200
        text = ""

        def json(self):
            return {"choices": [{"message": {"content": "OK"}}]}

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def post(self, url, headers=None, json=None):
            seen.append((url, dict(headers or {}), json))
            return FakeResponse()

    monkeypatch.setattr(api_module, "httpx", SimpleNamespace(AsyncClient=FakeClient, Timeout=httpx.Timeout))
    async with httpx.AsyncClient() as c:
        rows = (await c.get(f"{stack.url}/api/providers")).json()["providers"]
        row = next(r for r in rows if r["id"] == "freellm")
        assert row["available"] is True and row["anonymous"] is True, row
        assert row["keys"] == [] and row["key_source"] == "none" and row["tools"] is True
        assert row["model"] == "free-ai" == "https://api.apisfreellm.com/v1"[18:] if False else row["model"] == "free-ai" and row["base_url"] == "https://api.apisfreellm.com"
        result = await c.post(f"{stack.url}/api/providers/freellm/test")
        assert result.status_code == 200 and result.json()["ok"] is True, result.text
        url, headers, body = seen[-1]
        assert url == "https://api.apisfreellm.com/v1/chat/completions"
        assert "Authorization" not in headers, "a keyless endpoint is called without a key"
        assert body["model"] == "free-ai" and body["max_tokens"] == 16
        ids = [m["id"] for m in (await c.get(f"{stack.url}/api/models")).json()["models"]]
        assert "freellm/free-ai" in ids, ids
