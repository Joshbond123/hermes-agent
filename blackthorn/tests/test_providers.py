"""Abliterator and APIsFreeLLM: exact live model ids, keys by id, a connection test that proves the key.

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
from blackthorn.route import (ABLITERATOR_KEY, FREELLM_KEY, PROVIDER_KEYS_SETTING, Route, RouteError)

pytestmark = pytest.mark.asyncio

ABL_KEY = "sk-abl-v1-savedkey-0000000001"


async def test_both_providers_are_in_the_catalogue_with_their_live_ids(stack):
    async with httpx.AsyncClient() as c:
        listing = (await c.get(f"{stack.url}/api/providers")).json()
        providers = {p["id"]: p for p in listing["providers"]}
        # Stable Horde is gone; these are the providers that replaced it and Malibu.
        assert set(providers) == {"abliterator", "freellm", "malibu"}
        abl = providers["abliterator"]
        assert abl["model"] == "kimi-k3.1-pro-abliterated"
        assert abl["base_url"] == "https://abliterator.ai", "…/v1 is stripped: the client appends /v1 itself"
        assert abl["tools"] is True
        assert abl["available"] is False and "key" in abl["reason"]
        models = (await c.get(f"{stack.url}/api/models")).json()["models"]
        ids = {m["id"] for m in models}
        assert ABLITERATOR_KEY in ids and FREELLM_KEY in ids
        assert not any("horde" in str(m).lower() for m in models), "no Horde model is offered"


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
        assert json.loads(await stack.services.store.get_setting(PROVIDER_KEYS_SETTING)) == {
            "abliterator": [ABL_KEY], "freellm": [], "malibu": []}

        route = await stack.services.resolver.get(model=ABLITERATOR_KEY)
        assert route.api_key == ABL_KEY and route.provider == "abliterator" and route.model == "kimi-k3.1-pro-abliterated"

        # A key for an unknown provider is a client error, and a key with spaces is refused.
        unknown = await c.post(f"{stack.url}/api/providers/keys", json={"provider": "other", "key": "x" * 16})
        assert unknown.status_code == 422
        spaced = await c.post(f"{stack.url}/api/providers/keys",
                              json={"provider": "freellm", "key": "abc defghijklmnop"})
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
