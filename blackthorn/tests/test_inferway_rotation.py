"""Inferway catalogue and per-request key rotation, tested against a real HTTP transport."""

from __future__ import annotations

import json

import httpx
import pytest

from blackthorn.llm import stream_chat
from blackthorn.route import ApiKeyRing, INFERWAY_MODEL, Route, RouteResolver, key_id, model_options


def _sse(text: str = "ok") -> bytes:
    chunk = {"choices": [{"index": 0, "delta": {"content": text}, "finish_reason": None}]}
    done = {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}
    return (f"data: {json.dumps(chunk)}\n\n"
            f"data: {json.dumps(done)}\n\n"
            "data: [DONE]\n\n").encode()


def _route(keys: tuple[str, ...], url: str = "https://inferway.test") -> Route:
    ring = ApiKeyRing(keys)
    return Route(url=url, api_key=keys[0], model=INFERWAY_MODEL, provider="openai",
                 label="Qwen", key=INFERWAY_MODEL, api_keys=keys, key_ring=ring)


async def _collect(route: Route, transport: httpx.MockTransport, prompt: str = "hello") -> str:
    async with httpx.AsyncClient(transport=transport) as client:
        chunks = []
        async for event in stream_chat(route, [{"role": "user", "content": prompt}], client=client,
                                       max_tokens=8):
            if event["t"] == "content":
                chunks.append(event["v"])
    return "".join(chunks)


async def test_every_request_advances_the_round_robin_before_it_is_sent():
    keys = ("inferway_live_first", "inferway_live_second")
    seen: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers["authorization"].removeprefix("Bearer "))
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=_sse())

    transport = httpx.MockTransport(handler)
    route = _route(keys)
    for _ in range(4):
        assert await _collect(route, transport) == "ok"
    assert seen == [keys[0], keys[1], keys[0], keys[1]]
    assert all(key not in json.dumps(route.key_ring.ids()) for key in keys)


async def test_a_rejected_key_fails_over_to_the_next_key_before_any_output():
    keys = ("inferway_live_bad", "inferway_live_good")
    seen: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        key = request.headers["authorization"].removeprefix("Bearer ")
        seen.append(key)
        if key == keys[0]:
            return httpx.Response(401, json={"error": {"message": "invalid key"}})
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=_sse("good"))

    assert await _collect(_route(keys), httpx.MockTransport(handler)) == "good"
    assert seen == [keys[0], keys[1]]


async def test_a_throttled_key_fails_over_to_the_next_key():
    keys = ("inferway_live_busy", "inferway_live_free")
    seen: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        key = request.headers["authorization"].removeprefix("Bearer ")
        seen.append(key)
        if key == keys[0]:
            return httpx.Response(429, headers={"Retry-After": "0"}, json={"error": {"message": "slow down"}})
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=_sse("free"))

    assert await _collect(_route(keys), httpx.MockTransport(handler)) == "free"
    assert seen == [keys[0], keys[1]]


async def test_an_unfunded_key_fails_over_to_the_next_key():
    keys = ("inferway_live_empty", "inferway_live_funded")
    seen: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        key = request.headers["authorization"].removeprefix("Bearer ")
        seen.append(key)
        if key == keys[0]:
            return httpx.Response(402, json={"error": {"message": "Insufficient wallet balance"}})
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=_sse("funded"))

    assert await _collect(_route(keys), httpx.MockTransport(handler)) == "funded"
    assert seen == [keys[0], keys[1]]


async def test_the_resolver_keeps_one_ring_across_route_lookups(monkeypatch):
    monkeypatch.setenv("INFERWAY_API_KEY_1", "inferway_live_one")
    monkeypatch.setenv("INFERWAY_API_KEY_2", "inferway_live_two")
    resolver = RouteResolver()
    first = await resolver.get(model=INFERWAY_MODEL)
    second = await resolver.get(model=INFERWAY_MODEL)
    assert first.key_ring is second.key_ring
    assert first.key_ring.ids() == [key_id("inferway_live_one"), key_id("inferway_live_two")]


def test_the_catalogue_lists_the_exact_inferway_id_without_keys(monkeypatch):
    monkeypatch.setenv("INFERWAY_API_KEY_1", "inferway_live_one")
    monkeypatch.setenv("INFERWAY_API_KEY_2", "inferway_live_two")
    option = next(o for o in model_options() if o.key == INFERWAY_MODEL)
    payload = option.as_dict()
    assert payload["available"] is True
    assert payload["key_rotation"] == 2
    assert "inferway_live" not in json.dumps(payload)
