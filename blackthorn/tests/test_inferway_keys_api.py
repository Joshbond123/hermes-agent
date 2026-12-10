"""The Settings endpoints for Inferway keys: unlimited keys, stored in the database, never echoed."""

from __future__ import annotations

import json

import httpx
import pytest

from blackthorn.llm import stream_chat
from blackthorn.route import INFERWAY_KEYS_SETTING, INFERWAY_MODEL, key_id

pytestmark = pytest.mark.asyncio


async def test_keys_added_in_settings_drive_the_inferway_route_and_are_never_returned_in_plain(stack, monkeypatch):
    monkeypatch.setenv("INFERWAY_API_KEY_1", "inferway_live_envkey_00000001")
    saved = "inferway_live_savedkey_00000002"
    async with httpx.AsyncClient() as c:
        before = (await c.get(f"{stack.url}/api/inferway/keys")).json()
        assert [k["source"] for k in before["keys"]] == ["environment"]
        assert before["rotation"] == "on-failure"

        added = await c.post(f"{stack.url}/api/inferway/keys", json={"key": f"  {saved}  "})
        assert added.status_code == 200, added.text
        body = added.json()
        assert body["added"] is True and body["total"] == 1 and body["id"] == key_id(saved)
        assert saved not in added.text, "the key is never echoed back"

        after = (await c.get(f"{stack.url}/api/inferway/keys")).json()
        assert [(k["source"], k["label"]) for k in after["keys"]] == [
            # Only the provider's constant format prefix and the last four characters are shown
            # ("Key labels show the format prefix and four characters, not fifteen").
            ("settings", "infe…0002"), ("environment", "infe…0001")]
        assert after["active"] == after["keys"][0]["id"], "a saved key is the one in use"
        assert "savedkey" not in json.dumps(after) and "envkey" not in json.dumps(after)

        route = await stack.services.resolver.get(model=INFERWAY_MODEL)
        assert route.api_keys == (saved, "inferway_live_envkey_00000001")
        assert route.api_key == saved
        assert json.loads(await stack.services.store.get_setting(INFERWAY_KEYS_SETTING)) == [saved]

        models = (await c.get(f"{stack.url}/api/models")).json()
        entry = next(m for m in models["models"] if m["id"] == INFERWAY_MODEL)
        assert entry["key_rotation"] == 2 and saved not in json.dumps(models)

        again = (await c.post(f"{stack.url}/api/inferway/keys", json={"key": saved})).json()
        assert again["added"] is False and again["total"] == 1, "adding a saved key again changes nothing"

        third = (await c.post(f"{stack.url}/api/inferway/keys",
                              json={"key": "inferway_live_thirdkey_00000003"})).json()
        assert third["total"] == 2, "there is no limit on how many keys can be added"
        listing = (await c.get(f"{stack.url}/api/inferway/keys")).json()
        assert [k["label"] for k in listing["keys"]] == ["infe…0003", "infe…0002", "infe…0001"]

        bad = await c.post(f"{stack.url}/api/inferway/keys", json={"key": "inferway_live_a inferway_live_b"})
        assert bad.status_code == 400 and bad.json()["detail"]["code"] == "invalid_key"
        short = await c.post(f"{stack.url}/api/inferway/keys", json={"key": "too-short"})
        assert short.status_code == 422

        for ident in (third["id"], body["id"]):
            removed = await c.delete(f"{stack.url}/api/inferway/keys/{ident}")
            assert removed.status_code == 200
        assert (await c.delete(f"{stack.url}/api/inferway/keys/{body['id']}")).status_code == 404
        route = await stack.services.resolver.get(model=INFERWAY_MODEL)
        assert route.api_keys == ("inferway_live_envkey_00000001",), "the environment key is untouched"
        assert json.loads(await stack.services.store.get_setting(INFERWAY_KEYS_SETTING)) == []
        # The list endpoint re-reads the stored value: an empty list must stay empty, not turn into
        # a phantom key made of the text "[]".
        emptied = (await c.get(f"{stack.url}/api/inferway/keys")).json()
        assert [k["source"] for k in emptied["keys"]] == ["environment"]
        assert emptied["active"] == key_id("inferway_live_envkey_00000001")
        assert (await stack.services.resolver.get(model=INFERWAY_MODEL)).api_keys == ("inferway_live_envkey_00000001",)


async def test_a_key_added_in_settings_is_the_one_requests_are_sent_with(stack, monkeypatch):
    monkeypatch.setenv("INFERWAY_API_KEY_1", "inferway_live_envkey_00000001")
    saved = "inferway_live_savedkey_00000002"
    seen: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers["authorization"].removeprefix("Bearer "))
        chunk = {"choices": [{"index": 0, "delta": {"content": "ok"}, "finish_reason": None}]}
        done = {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}
        body = (f"data: {json.dumps(chunk)}\n\ndata: {json.dumps(done)}\n\ndata: [DONE]\n\n").encode()
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body)

    async with httpx.AsyncClient() as c:
        assert (await c.post(f"{stack.url}/api/inferway/keys", json={"key": saved})).status_code == 200
    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        for _ in range(3):
            route = await stack.services.resolver.get(model=INFERWAY_MODEL)
            async for _event in stream_chat(route, [{"role": "user", "content": "hi"}], client=client, max_tokens=4):
                pass
    assert seen == [saved] * 3, "every request uses the saved key; nothing rotates between healthy requests"
