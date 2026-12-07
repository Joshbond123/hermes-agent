"""Inferway catalogue and sticky key failover (rotate only when a key fails or is throttled),
tested against a real HTTP transport."""

from __future__ import annotations

import json

import httpx
import pytest

from blackthorn import route as route_module
from blackthorn.llm import LLMError, stream_chat
from blackthorn.route import (INFERWAY_KEYS_SETTING, INFERWAY_MODEL, ApiKeyRing, Route, RouteResolver, key_id,
                              model_options, parse_key_list)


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


async def test_requests_keep_using_the_same_key_until_it_fails():
    keys = ("inferway_live_first", "inferway_live_second")
    seen: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers["authorization"].removeprefix("Bearer "))
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=_sse())

    transport = httpx.MockTransport(handler)
    route = _route(keys)
    for _ in range(4):
        assert await _collect(route, transport) == "ok"
    # Not round-robin: a healthy key is reused. Rotating per request sent every other request
    # through a dead key and paused the run each time.
    assert seen == [keys[0]] * 4
    assert route.key_ring.current_id() == key_id(keys[0])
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

    transport = httpx.MockTransport(handler)
    route = _route(keys)
    assert await _collect(route, transport) == "good"
    assert await _collect(route, transport) == "good"
    # The rejected key is not tried again on the next request: the ring stays on the key that works.
    assert seen == [keys[0], keys[1], keys[1]]


async def test_a_throttled_key_fails_over_to_the_next_key():
    keys = ("inferway_live_busy", "inferway_live_free")
    seen: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        key = request.headers["authorization"].removeprefix("Bearer ")
        seen.append(key)
        if key == keys[0]:
            return httpx.Response(429, headers={"Retry-After": "0"}, json={"error": {"message": "slow down"}})
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=_sse("free"))

    transport = httpx.MockTransport(handler)
    route = _route(keys)
    assert await _collect(route, transport) == "free"
    assert await _collect(route, transport) == "free"
    # A throttled key is benched for the wait the provider asked for, so the next request skips it.
    assert seen == [keys[0], keys[1], keys[1]]


async def test_an_unfunded_key_fails_over_to_the_next_key():
    keys = ("inferway_live_empty", "inferway_live_funded")
    seen: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        key = request.headers["authorization"].removeprefix("Bearer ")
        seen.append(key)
        if key == keys[0]:
            return httpx.Response(402, json={"error": {"message": "Insufficient wallet balance"}})
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=_sse("funded"))

    transport = httpx.MockTransport(handler)
    route = _route(keys)
    assert await _collect(route, transport) == "funded"
    assert await _collect(route, transport) == "funded"
    assert seen == [keys[0], keys[1], keys[1]]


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


async def test_a_benched_key_is_used_again_once_its_throttle_window_has_passed(monkeypatch):
    keys = ("inferway_live_busy", "inferway_live_free")
    clock = {"now": 1000.0}
    monkeypatch.setattr(route_module, "_now", lambda: clock["now"])
    seen: list[str] = []
    busy_until = {"until": 0.0}

    async def handler(request: httpx.Request) -> httpx.Response:
        key = request.headers["authorization"].removeprefix("Bearer ")
        seen.append(key)
        if key == keys[0] and clock["now"] < busy_until["until"]:
            return httpx.Response(429, headers={"Retry-After": "30"}, json={"error": {"message": "slow down"}})
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=_sse())

    transport = httpx.MockTransport(handler)
    route = _route(keys)
    busy_until["until"] = clock["now"] + 30
    assert await _collect(route, transport) == "ok"          # key 0 throttled -> move to key 1
    assert await _collect(route, transport) == "ok"          # key 0 still benched -> key 1 again
    clock["now"] += 31                                       # the window closed: key 0 is eligible again
    assert await _collect(route, transport) == "ok"
    assert seen == [keys[0], keys[1], keys[1], keys[1]]      # the ring stays where it is; it does not swing back
    route.key_ring._index = 0                                # but a ring on key 0 uses it instead of skipping it
    assert await _collect(route, transport) == "ok"
    assert seen[-1] == keys[0]


async def test_when_every_key_is_unavailable_the_throttle_is_what_is_raised():
    keys = ("inferway_live_empty", "inferway_live_busy")

    async def handler(request: httpx.Request) -> httpx.Response:
        key = request.headers["authorization"].removeprefix("Bearer ")
        if key == keys[0]:
            return httpx.Response(402, json={"error": {"message": "Insufficient wallet balance"}})
        return httpx.Response(429, headers={"Retry-After": "12"}, json={"error": {"message": "slow down"}})

    with pytest.raises(LLMError) as raised:
        await _collect(_route(keys), httpx.MockTransport(handler))
    # Waiting clears a throttle; it does not clear a rejected key. The run must be told the former.
    assert raised.value.code == "model_rate_limited"
    assert raised.value.retry_after == 12


# --------------------------------------------------------------------------- keys added in Settings

class _Store:
    def __init__(self, raw: str = "") -> None:
        self.raw = raw

    async def get_setting(self, key: str) -> str:
        assert key == INFERWAY_KEYS_SETTING
        return self.raw


def test_key_lists_are_read_from_json_or_a_separated_string(monkeypatch):
    assert parse_key_list("") == ()
    assert parse_key_list('["a", "b", "a"]') == ("a", "b")
    assert parse_key_list("a, b;c\nd") == ("a", "b", "c", "d")
    assert parse_key_list("[not json") == ("[not json",)
    assert parse_key_list("[]") == (), "an empty JSON list is no keys, not a list holding the text []"
    assert parse_key_list('["", "  "]') == ()


async def test_removing_the_last_saved_key_falls_back_to_the_environment_keys(monkeypatch):
    monkeypatch.setenv("INFERWAY_API_KEY_1", "inferway_live_env_one")
    store = _Store()
    resolver = RouteResolver(store)
    store.raw = '["inferway_live_saved_one"]'
    route = await resolver.refresh_inferway_keys(force=True)
    assert route == ("inferway_live_saved_one",)
    assert (await resolver.get(model=INFERWAY_MODEL)).api_keys == ("inferway_live_saved_one", "inferway_live_env_one")
    store.raw = "[]"                                   # what Settings writes when the last key is removed
    assert await resolver.refresh_inferway_keys(force=True) == ()
    route = await resolver.get(model=INFERWAY_MODEL)
    assert route.api_keys == ("inferway_live_env_one",), "the stored empty list must not become a phantom key"
    assert route.key_ring.ids() == [key_id("inferway_live_env_one")]
    assert route.api_key == "inferway_live_env_one"


async def test_keys_added_in_settings_are_used_ahead_of_the_environment(monkeypatch):
    monkeypatch.setenv("INFERWAY_API_KEY_1", "inferway_live_env_one")
    store = _Store('["inferway_live_saved_one", "inferway_live_env_one"]')
    resolver = RouteResolver(store)
    option = resolver.find(INFERWAY_MODEL)
    assert option.api_keys == ("inferway_live_env_one",)          # nothing loaded yet: the environment only
    first = await resolver.get(model=INFERWAY_MODEL)
    assert first.api_keys == ("inferway_live_saved_one", "inferway_live_env_one")
    assert first.api_key == "inferway_live_saved_one"              # the saved key is the one in use
    assert first.key_ring.ids() == [key_id("inferway_live_saved_one"), key_id("inferway_live_env_one")]
    catalogue = resolver.describe_all(active=INFERWAY_MODEL)
    entry = next(m for m in catalogue["models"] if m["id"] == INFERWAY_MODEL)
    assert entry["key_rotation"] == 2
    assert "inferway_live" not in json.dumps(catalogue)
    # Adding a key in Settings replaces the ring (the key set changed); removing it keeps the sticky
    # choice when the set did not.
    resolver.set_inferway_keys(("inferway_live_saved_two", "inferway_live_saved_one", "inferway_live_env_one"))
    second = await resolver.get(model=INFERWAY_MODEL)
    assert second.key_ring is not first.key_ring
    assert second.api_keys[0] == "inferway_live_saved_two"
    same = await resolver.get(model=INFERWAY_MODEL)
    assert same.key_ring is second.key_ring


async def test_a_storage_fault_keeps_the_last_known_keys(monkeypatch):
    class Broken:
        async def get_setting(self, key: str) -> str:
            raise RuntimeError("d1 is down")

    monkeypatch.setenv("INFERWAY_API_KEY_1", "inferway_live_env_one")
    resolver = RouteResolver(Broken())
    resolver.set_inferway_keys(("inferway_live_saved_one",))
    route = await resolver.get(model=INFERWAY_MODEL)
    assert route.api_keys == ("inferway_live_saved_one", "inferway_live_env_one")


async def test_requests_through_the_resolver_stay_on_the_saved_key(monkeypatch):
    monkeypatch.setenv("INFERWAY_API_KEY_1", "inferway_live_env_one")
    resolver = RouteResolver(_Store('["inferway_live_saved_one"]'))
    seen: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers["authorization"].removeprefix("Bearer "))
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=_sse())

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        for _ in range(3):
            route = await resolver.get(model=INFERWAY_MODEL)
            async for _event in stream_chat(route, [{"role": "user", "content": "hi"}], client=client, max_tokens=4):
                pass
    assert seen == ["inferway_live_saved_one"] * 3
