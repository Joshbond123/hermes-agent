"""GroqCloud: GPT-OSS 120B with streaming, tool calling and unlimited keys that rotate on failure.

The transport tests use an httpx mock that answers the way GroqCloud does (OpenAI-compatible SSE,
401 for a bad key, 429 with Retry-After for a throttled key). The application tests run the real
Blackthorn server, and the end-to-end run talks to a small fake GroqCloud endpoint on a real socket.
"""

from __future__ import annotations

import json
import time

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

from blackthorn import route as route_module
from blackthorn.llm import LLMError, stream_chat
from blackthorn.route import (GROQ_MODEL, GROQ_MODEL_ID, ApiKeyRing, Route, model_options, key_id)
from .fakes import ServerThread

KEYS = ("gsk_" + "a" * 40 + "BAD1", "gsk_" + "b" * 40 + "RATE", "gsk_" + "c" * 40 + "GOOD")
REASONING = "The user wants the line count; I should run wc on the file first."


def _sse(*deltas: dict, finish: str = "stop") -> bytes:
    events = [{"choices": [{"index": 0, "delta": d, "finish_reason": None}]} for d in deltas]
    events.append({"choices": [{"index": 0, "delta": {}, "finish_reason": finish}]})
    events.append({"choices": [], "usage": {"prompt_tokens": 120, "completion_tokens": 42}})
    return "".join(f"data: {json.dumps(e)}\n\n" for e in events).encode() + b"data: [DONE]\n\n"


def _reasoning_delta() -> dict:
    return {"reasoning": REASONING}


def _tool_delta() -> dict:
    return {"tool_calls": [{"index": 0, "id": "call_1", "type": "function",
                            "function": {"name": "run_command", "arguments": "{\"command\": \"wc -l notes.txt\"}"}}]}


def _groq_route(keys=KEYS, url: str = "https://api.groq.com/openai") -> Route:
    return Route(url=url, api_key=keys[0], model=GROQ_MODEL_ID, provider="groq",
                 label="GPT-OSS 120B (GroqCloud)", key=GROQ_MODEL, api_keys=keys,
                 key_ring=ApiKeyRing(keys), context_window=131_072)


async def _run(route: Route, transport) -> tuple[list[dict], list[httpx.Request]]:
    """Stream one request through ``transport`` (a mock, or a plain handler) and record every request."""
    handler = transport.handler if isinstance(transport, httpx.MockTransport) else transport
    seen: list[httpx.Request] = []

    async def recording(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        result = handler(request)
        return await result if hasattr(result, "__await__") else result

    events = []
    async with httpx.AsyncClient(transport=httpx.MockTransport(recording)) as client:
        async for event in stream_chat(route, [{"role": "user", "content": "count the lines"}], client=client,
                                       tools=[{"type": "function", "function": {"name": "run_command",
                                                                                 "parameters": {"type": "object"}}}],
                                       max_tokens=512):
            events.append(event)
    return events, seen


def _rejected(request: httpx.Request) -> httpx.Response:
    key = request.headers["authorization"].removeprefix("Bearer ")
    return httpx.Response(401, json={"error": {"message": f"Invalid API key provided: {key[:8]}****{key[-4:]}",
                                                "type": "invalid_request_error", "code": "invalid_api_key"}})


def _throttled(request: httpx.Request) -> httpx.Response:
    return httpx.Response(429, headers={"retry-after": "30"},
                          json={"error": {"message": "Rate limit reached for model", "type": "rate_limit_error",
                                          "code": "rate_limit_exceeded"}})


def _unfunded(request: httpx.Request) -> httpx.Response:
    """The provider refuses this key for billing: its quota or credit is used up (HTTP 402)."""
    return httpx.Response(402, json={"error": {"message": "Insufficient credits for this organization",
                                                "type": "insufficient_quota", "code": "insufficient_quota"}})


def _ok(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, headers={"content-type": "text/event-stream"},
                          content=_sse(_reasoning_delta(), _tool_delta(), finish="tool_calls"))


# ------------------------------------------------------------------------- the request GroqCloud receives
async def test_the_request_is_openai_compatible_with_parsed_reasoning_and_an_effort(monkeypatch):
    bodies = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return _ok(request)

    route = _groq_route()
    _, requests = await _run(route, httpx.MockTransport(handler))
    assert str(requests[0].url) == "https://api.groq.com/openai/v1/chat/completions"
    assert requests[0].headers["authorization"] == f"Bearer {KEYS[0]}"
    body = bodies[0]
    assert body["model"] == GROQ_MODEL_ID and body["stream"] is True
    assert body["reasoning_format"] == "parsed", "raw would put the reasoning inside the visible text"
    assert body["reasoning_effort"] == "medium"
    assert body["max_completion_tokens"] == 512 and "max_tokens" not in body
    assert body["tools"] and body["tool_choice"] == "auto"
    monkeypatch.setenv("GROQ_REASONING_EFFORT", "high")
    await _run(route, httpx.MockTransport(handler))
    assert bodies[1]["reasoning_effort"] == "high"
    monkeypatch.setenv("GROQ_REASONING_EFFORT", "bogus")           # Groq refuses unknown values with 400
    await _run(route, httpx.MockTransport(handler))
    assert bodies[2]["reasoning_effort"] == "medium"


async def test_streamed_reasoning_and_tool_calls_are_parsed_and_reasoning_never_becomes_text():
    events, _ = await _run(_groq_route(), httpx.MockTransport(_ok))
    kinds = [e["t"] for e in events]
    assert "reasoning" in kinds and "tool" in kinds and "finish" in kinds and "usage" in kinds
    assert "".join(e["v"] for e in events if e["t"] == "reasoning") == REASONING
    assert [e["v"] for e in events if e["t"] == "finish"] == ["tool_calls"]
    assert not [e for e in events if e["t"] == "content"], "nothing was said as text before the tool call"
    tool = next(e for e in events if e["t"] == "tool")
    assert tool["name"] == "run_command" and json.loads(tool["args"]) == {"command": "wc -l notes.txt"}
    usage = next(e for e in events if e["t"] == "usage")
    assert (usage["prompt"], usage["completion"]) == (120, 42)


# ------------------------------------------------------------------------- key rotation
async def test_a_rejected_key_and_a_throttled_key_move_the_request_to_a_working_key():
    route = _groq_route()
    events, requests = await _run(route, lambda r: _rejected(r) if r.headers["authorization"].endswith("BAD1")
                                  else _throttled(r) if r.headers["authorization"].endswith("RATE") else _ok(r))
    assert [r.headers["authorization"] for r in requests] == [f"Bearer {k}" for k in KEYS]
    assert any(e["t"] == "tool" for e in events), "the request completed on the third key"
    for _ in range(2):
        _, again = await _run(route, _ok)
        assert [r.headers["authorization"] for r in again] == [f"Bearer {KEYS[2]}"], "the working key stays in use"
    # Sticky: the working key stays in use; the two that failed are rested, by public id only.
    states = {row["id"]: row for row in route.key_ring.states()}
    assert states[key_id(KEYS[2])]["state"] == "in_use"
    assert states[key_id(KEYS[0])]["state"] == "benched" and states[key_id(KEYS[1])]["state"] == "benched"
    assert 0 < states[key_id(KEYS[1])]["retry_in_s"] <= 31
    assert all(key not in json.dumps(states) for key in KEYS)


async def test_a_rested_key_is_used_again_once_its_rest_has_expired(monkeypatch):
    route = _groq_route()
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        key = request.headers["authorization"].removeprefix("Bearer ")
        calls.append(key)
        if len(calls) == 1:
            return _throttled(request)            # the key in use is throttled …
        if len(calls) <= 2:
            return _ok(request)                   # … so the request moves on to the next key
        return _ok(request) if key == KEYS[0] else _rejected(request)

    await _run(route, handler)
    assert calls == [KEYS[0], KEYS[1]]
    # Later, with the other two keys rejected, the first key is eligible again once its rest has passed.
    monkeypatch.setattr(route_module, "_now", lambda: time.time() + 3600)
    events, _ = await _run(route, handler)
    assert calls[2:] == [KEYS[1], KEYS[2], KEYS[0]] and any(e["t"] == "tool" for e in events)
    # Before the rest has passed it is skipped.
    monkeypatch.setattr(route_module, "_now", time.time)
    calls.clear()
    await _run(_groq_route(), handler)
    assert calls == [KEYS[0], KEYS[1]]


async def test_a_key_that_is_out_of_quota_moves_the_request_to_a_working_key():
    route = _groq_route()
    events, requests = await _run(route, lambda r: _unfunded(r) if r.headers["authorization"].endswith("BAD1") else _ok(r))
    assert [r.headers["authorization"] for r in requests] == [f"Bearer {k}" for k in KEYS[:2]]
    assert any(e["t"] == "tool" for e in events), "the request completed on the second key"
    _, again = await _run(route, _ok)
    assert [r.headers["authorization"] for r in again] == [f"Bearer {KEYS[1]}"], "the working key stays in use"
    states = {row["id"]: row for row in route.key_ring.states()}
    assert states[key_id(KEYS[0])]["state"] == "benched", "the unfunded key is rested, not retried on every request"
    assert states[key_id(KEYS[0])]["retry_in_s"] > 0, "...and is tried again later"
    assert all(key not in json.dumps(states) for key in KEYS)


async def test_when_every_key_is_out_of_quota_the_error_is_raised_after_one_try_each():
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.headers["authorization"])
        return _unfunded(request)

    with pytest.raises(LLMError) as raised:
        await _run(_groq_route(), httpx.MockTransport(handler))
    assert raised.value.status == 402 and raised.value.retryable is False
    assert calls == [f"Bearer {k}" for k in KEYS], "no key is tried twice: there is no endless retry"
    assert all(key not in str(raised.value) for key in KEYS)


async def test_when_every_key_is_rejected_the_error_is_raised_after_one_try_each():
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.headers["authorization"])
        return _rejected(request)

    with pytest.raises(LLMError) as raised:
        await _run(_groq_route(), httpx.MockTransport(handler))
    assert raised.value.code == "model_auth"
    assert calls == [f"Bearer {k}" for k in KEYS], "no key is tried twice: there is no endless retry"


async def test_when_every_key_is_throttled_the_throttle_and_its_wait_are_raised():
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.headers["authorization"])
        return _throttled(request)

    with pytest.raises(LLMError) as raised:
        await _run(_groq_route(), httpx.MockTransport(handler))
    assert raised.value.code == "model_rate_limited" and raised.value.retry_after == 30
    assert len(calls) == len(KEYS)
    assert all(key not in str(raised.value) for key in KEYS)


async def test_output_already_streamed_is_never_replayed_on_another_key():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.headers["authorization"].endswith("BAD1"):
            return httpx.Response(200, headers={"content-type": "text/event-stream"},
                                  content=_sse({"content": "partial answer"}))
        return _ok(request)

    seen: list[str] = []

    def recording(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers["authorization"])
        return handler(request)

    try:
        await _run(_groq_route(), httpx.MockTransport(recording))
    except LLMError:
        pass                                   # a stream cut before its finish reason is reported as dropped
    # The first stream had already produced text: that is a dropped connection, not a key failure,
    # so nothing is replayed through another key (the user would see the text twice).
    assert seen == [f"Bearer {KEYS[0]}"]


# ------------------------------------------------------------------------- the catalogue
def test_the_model_is_listed_with_its_provider_and_becomes_available_only_with_a_key(monkeypatch):
    for name in ("GROQ_API_KEYS", "GROQ_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    (option,) = [o for o in model_options() if o.provider == "groq"]
    assert option.key == GROQ_MODEL and option.model == GROQ_MODEL_ID
    assert option.label == "GPT-OSS 120B (GroqCloud)" and option.base_url == "https://api.groq.com/openai"
    assert option.context_window == 131_072 and option.tools is True
    assert not option.available and "no API key" in option.reason
    monkeypatch.setenv("GROQ_API_KEY", KEYS[2])
    (option,) = [o for o in model_options() if o.provider == "groq"]
    assert option.available and option.api_keys == (KEYS[2],)
    assert option.as_dict()["provider"] == "groq" and option.as_dict()["context_window"] == 131_072


# ------------------------------------------------------------------------- key management through the real app
async def _keys(client: httpx.AsyncClient, stack) -> dict:
    r = await client.get(f"{stack.url}/api/groq/keys")
    assert r.status_code == 200, r.text
    return r.json()


async def test_keys_are_added_listed_masked_and_removed_without_a_restart(stack, monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", KEYS[2])                      # one key from the environment
    stack.services.resolver.invalidate()
    async with httpx.AsyncClient(timeout=30) as c:
        before = await _keys(c, stack)
        assert [(k["source"], k["label"], k["state"]) for k in before["keys"]] == [("environment", "gsk_…GOOD", "in_use")]
        assert before["provider"] == "GroqCloud" and before["model"] == GROQ_MODEL_ID
        assert before["reasoning_effort"] == "medium" and before["rotation"] == "on-failure"
        assert "aaaa" not in json.dumps(before) and "cccc" not in json.dumps(before)

        added = await c.post(f"{stack.url}/api/groq/keys", json={"key": f"  {KEYS[0]}  "})
        assert added.status_code == 200, added.text
        assert added.json()["added"] is True and added.json()["total"] == 1
        assert added.json()["label"] == "gsk_…BAD1" and KEYS[0] not in added.text

        after = await _keys(c, stack)
        assert [(k["source"], k["label"]) for k in after["keys"]] == [
            ("settings", "gsk_…BAD1"), ("environment", "gsk_…GOOD")]
        assert after["keys"][0]["id"] == key_id(KEYS[0]) and after["active"] == after["keys"][0]["id"]

        # The catalogue reflects the new key at once, in the same process.
        catalogue = (await c.get(f"{stack.url}/api/models")).json()
        entry = next(m for m in catalogue["models"] if m["id"] == GROQ_MODEL)
        assert entry["available"] is True and entry["key_rotation"] == 2 and entry["provider"] == "groq"
        route = await stack.services.resolver.get(model=GROQ_MODEL)
        assert route.key_ring.keys() == (KEYS[0], KEYS[2]) and route.provider == "groq"

        removed = await c.delete(f"{stack.url}/api/groq/keys/{key_id(KEYS[0])}")
        assert removed.status_code == 200 and removed.json()["total"] == 0
        assert [(k["source"],) for k in (await _keys(c, stack))["keys"]] == [("environment",)]
        missing = await c.delete(f"{stack.url}/api/groq/keys/{key_id('gsk_' + 'z' * 40)}")
        assert missing.status_code == 404


async def test_there_is_no_limit_on_the_number_of_keys(stack):
    async with httpx.AsyncClient(timeout=30) as c:
        for n in range(40):
            r = await c.post(f"{stack.url}/api/groq/keys", json={"key": f"gsk_{n:04d}" + "x" * 40})
            assert r.status_code == 200, r.text
        listing = await _keys(c, stack)
        assert len(listing["keys"]) == 40 and len({k["id"] for k in listing["keys"]}) == 40
        route = await stack.services.resolver.get(model=GROQ_MODEL)
        assert len(route.key_ring) == 40
        stored = await stack.services.store.get_setting("groq_api_keys")
        assert len(json.loads(stored)) == 40, "stored in the existing settings store, not in a fixed-size list"


async def test_a_paste_of_several_keys_or_a_key_with_spaces_is_refused(stack):
    async with httpx.AsyncClient(timeout=30) as c:
        two = await c.post(f"{stack.url}/api/groq/keys", json={"key": f"{KEYS[0]},{KEYS[1]}"})
        assert two.status_code == 400 and two.json()["detail"]["code"] == "invalid_key"
        spaced = await c.post(f"{stack.url}/api/groq/keys", json={"key": "gsk_" + "a" * 10 + " " + "b" * 10})
        assert spaced.status_code == 400
        short = await c.post(f"{stack.url}/api/groq/keys", json={"key": "gsk_short"})
        assert short.status_code == 422


async def test_reasoning_effort_is_saved_validated_and_sent_to_groq(stack):
    async with httpx.AsyncClient(timeout=30) as c:
        saved = await c.put(f"{stack.url}/api/groq/reasoning", json={"effort": "high"})
        assert saved.status_code == 200 and saved.json()["reasoning_effort"] == "high"
        assert (await _keys(c, stack))["reasoning_effort"] == "high"
        assert await stack.services.store.get_setting("groq_reasoning_effort") == "high"
        refused = await c.put(f"{stack.url}/api/groq/reasoning", json={"effort": "maximum"})
        assert refused.status_code == 422, "Groq refuses any other value with HTTP 400"
        assert route_module.groq_reasoning_effort() == "high"


# ------------------------------------------------------------------------- the key check, and a real agent run
def _fake_groq(log: list[str], answers: dict[str, str] | None = None) -> tuple[FastAPI, dict]:
    """A small OpenAI-compatible endpoint that answers the way GroqCloud does for each key."""
    seen: list[httpx.Request] = []
    app = FastAPI()

    @app.post("/v1/chat/completions")
    async def completions(request: Request):
        key = request.headers.get("authorization", "").removeprefix("Bearer ")
        seen.append(key)
        if key.endswith("BAD1"):
            return JSONResponse({"error": {"message": f"Invalid API key provided: {key}", "type": "invalid_request_error",
                                           "code": "invalid_api_key"}}, status_code=401)
        if key.endswith("RATE"):
            return JSONResponse({"error": {"message": "Rate limit reached", "type": "rate_limit_error"}},
                                status_code=429, headers={"retry-after": "30"})
        if not request.headers.get("accept", "").startswith("text/event-stream"):
            return JSONResponse({"choices": [{"message": {"role": "assistant", "content": "ok"}}],
                                 "model": GROQ_MODEL_ID}, status_code=200)
        body = await request.json()
        answered = any(m.get("role") == "tool" for m in body["messages"])
        deltas = [_reasoning_delta(), _tool_delta()] if not answered else [{"content": "The file holds three lines."}]
        return StreamingResponse(iter([_sse(*deltas, finish="tool_calls" if not answered else "stop")]),
                                 media_type="text/event-stream")

    return app, {"seen": seen}


async def test_the_key_check_reports_groqclouds_own_verdict_without_echoing_the_key(stack, monkeypatch):
    app, state = _fake_groq([])
    server = ServerThread(app).start()
    monkeypatch.setenv("GROQ_BASE_URL", server.url)
    monkeypatch.setenv("GROQ_API_KEYS", ",".join(KEYS))
    stack.services.resolver.invalidate()
    try:
        async with httpx.AsyncClient(timeout=60) as c:
            listing = await _keys(c, stack)
            ids = {k["label"]: k["id"] for k in listing["keys"]}
            bad = (await c.post(f"{stack.url}/api/groq/keys/{ids['gsk_…BAD1']}/test")).json()
            assert bad["ok"] is False and bad["code"] == "invalid_key" and bad["status"] == 401
            assert "aaaa" not in json.dumps(bad), "GroqCloud's refusal quotes the key; it must not be passed on"
            throttled = (await c.post(f"{stack.url}/api/groq/keys/{ids['gsk_…RATE']}/test")).json()
            assert throttled["ok"] is False and throttled["code"] == "rate_limited"
            good = (await c.post(f"{stack.url}/api/groq/keys/{ids['gsk_…GOOD']}/test")).json()
            assert good["ok"] is True and good["provider"] == "GroqCloud" and good["model"] == GROQ_MODEL_ID
            assert state["seen"] == [KEYS[0], KEYS[1], KEYS[2]], "each check used exactly its own key"
    finally:
        server.stop()


async def test_an_agent_run_on_groq_streams_reasoning_privately_calls_a_tool_and_rotates_keys(stack, monkeypatch):
    app, state = _fake_groq([])
    server = ServerThread(app).start()
    monkeypatch.setenv("GROQ_BASE_URL", server.url)
    monkeypatch.setenv("GROQ_API_KEYS", ",".join(KEYS))
    stack.services.resolver.invalidate()
    try:
        out = await stack.stream({"message": "Count the lines in notes.txt and tell me.", "model": GROQ_MODEL})
    finally:
        server.stop()
    assert out.end["status"] == "stop", out.end
    assert out.end["tool_calls"] == 1 and [t["name"] for t in out.of("tool.start")] == ["run_command"]
    assert out.text == "The file holds three lines."
    assert REASONING not in "".join(json.dumps(e) for e in out.events), "reasoning is never sent to the browser"
    assert state["seen"] == [KEYS[0], KEYS[1], KEYS[2], KEYS[2]], "rejected, throttled, working; then it stays on it"
    async with httpx.AsyncClient(timeout=30) as c:
        listing = await _keys(c, stack)
        health = {k["label"]: k["state"] for k in listing["keys"]}
        assert health == {"gsk_…BAD1": "benched", "gsk_…RATE": "benched", "gsk_…GOOD": "in_use"}
        session = (await c.get(f"{stack.url}/api/chat/sessions/{out.session_id}")).json()
    stored = json.dumps(session)
    assert all(key not in stored for key in KEYS) and REASONING not in stored
    assert session["messages"][-1]["content"] == "The file holds three lines."
    assert session["messages"][-1]["meta"]["model"] == GROQ_MODEL_ID, "the provider's model name is kept with the answer"


# ------------------------------------------------------------------------- against the real GroqCloud (opt-in)
@pytest.mark.skipif(not __import__("os").environ.get("BLACKTHORN_LIVE_GROQ_KEYS"),
                    reason="set BLACKTHORN_LIVE_GROQ_KEYS (comma separated) to run against the real GroqCloud")
async def test_live_groqcloud_streaming_tool_calling_and_key_rotation():
    """Real requests to api.groq.com: streaming, a tool call, and rotation from a bad key to a good one."""
    import os
    good = tuple(k.strip() for k in os.environ["BLACKTHORN_LIVE_GROQ_KEYS"].split(",") if k.strip())
    keys = ("gsk_" + "0" * 40 + "BAD1",) + good
    route = _groq_route(keys)
    tools = [{"type": "function", "function": {"name": "get_line_count", "description": "Lines in a file",
                                                "parameters": {"type": "object", "properties": {"path": {"type": "string"}},
                                                               "required": ["path"]}}}]
    events = []
    async with httpx.AsyncClient(timeout=120) as client:
        async for event in stream_chat(route, [{"role": "user", "content": "How many lines does notes.txt have? Use the tool."}],
                                       client=client, tools=tools, max_tokens=1024):
            events.append(event)
    assert any(e["t"] == "tool" for e in events), "GroqCloud returned a real tool call"
    assert route.key_ring.current_id() == key_id(good[0]), "the invalid key was left for a working one"
    assert all(k not in json.dumps(events) for k in keys)
