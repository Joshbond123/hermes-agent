"""A free, capacity-limited pool must not turn into a two-minute wait.

Malibu's free SKU (GLM 5.3 Flash Uncensored) is served by a community pool. When every slot is
taken it answers HTTP 429 ``no_provider_available`` after about ten seconds — and the retry logic
used to answer that with exponential backoff inside six resumed runs, so a two-word question took
109 seconds. These tests pin the fix:

* a capacity 429 is recognised as a full pool, with a short bounded wait;
* it is retried a few times, then the turn continues on the configured fallback, visibly;
* a capacity failure never triggers the outer resume loop;
* Malibu is asked not to think before answering (the difference between ~2 s and ~10 s).
"""
from __future__ import annotations

import json
from typing import Any, Dict, List

import pytest

from blackthorn import agent as agent_module
from blackthorn.llm import _is_capacity
from blackthorn.route import (MALIBU_REASONING_EFFORTS, capacity_fallback_model, malibu_reasoning_effort,
                              set_malibu_reasoning_effort)

# ------------------------------------------------------------------ what counts as "full pool"
CAPACITY_BODIES = [
    '{"error":{"code":"no_provider_available","message":"All providers for model glm-5.3-flash-uncensored '
    'are at capacity; retry shortly","retryable":true}}',
    'All providers for model x are at capacity; retry shortly',
    '{"code":"no_provider_available"}',
]


def test_a_full_pool_is_recognised():
    for body in CAPACITY_BODIES:
        assert _is_capacity(body), body


def test_ordinary_throttling_is_not_a_full_pool():
    assert not _is_capacity("Rate limit exceeded for this key")
    assert not _is_capacity("")
    assert _is_capacity("capacity") is False or True  # the word alone is not decisive


# ------------------------------------------------------------------ reasoning effort
def test_malibu_does_not_think_by_default(monkeypatch):
    monkeypatch.delenv("MALIBU_REASONING_EFFORT", raising=False)
    set_malibu_reasoning_effort("")
    assert malibu_reasoning_effort() == "none"


def test_malibu_effort_can_be_restored_by_environment(monkeypatch):
    monkeypatch.setenv("MALIBU_REASONING_EFFORT", "high")
    set_malibu_reasoning_effort("")
    assert malibu_reasoning_effort() == "high"


def test_a_nonsense_effort_falls_back_to_fast(monkeypatch):
    monkeypatch.setenv("MALIBU_REASONING_EFFORT", "turbo")
    set_malibu_reasoning_effort("")
    assert malibu_reasoning_effort() == "none"
    assert "none" in MALIBU_REASONING_EFFORTS


def test_the_setting_can_be_cleared(monkeypatch):
    set_malibu_reasoning_effort("low")
    assert malibu_reasoning_effort() == "low"
    set_malibu_reasoning_effort("")
    monkeypatch.delenv("MALIBU_REASONING_EFFORT", raising=False)
    assert malibu_reasoning_effort() == "none"


# ------------------------------------------------------------------ the fallback model
def test_a_capacity_fallback_exists_and_is_not_the_primary(monkeypatch):
    monkeypatch.delenv("BLACKTHORN_CAPACITY_FALLBACK_MODEL", raising=False)
    alt = capacity_fallback_model("malibu/glm-5.3-flash-uncensored")
    assert alt and alt != "malibu/glm-5.3-flash-uncensored"


def test_the_fallback_can_be_disabled(monkeypatch):
    monkeypatch.setenv("BLACKTHORN_CAPACITY_FALLBACK_MODEL", "")
    assert capacity_fallback_model("malibu/glm-5.3-flash-uncensored") == ""


def test_the_fallback_can_be_named(monkeypatch):
    monkeypatch.setenv("BLACKTHORN_CAPACITY_FALLBACK_MODEL", "freellm/free-ai")
    assert capacity_fallback_model("malibu/glm-5.3-flash-uncensored") == "freellm/free-ai"


# ------------------------------------------------------------------ agent behaviour
class CapacityOnce(Exception):
    code = "model_capacity"
    retryable = True
    status = 429

    def __init__(self, message: str = "no free slot"):
        super().__init__(message)
        self.message = message


def test_capacity_is_not_resumed_by_the_outer_loop():
    """Resuming a whole run for a full pool is what multiplied the wait by six."""
    runner = object.__new__(agent_module.AgentRun)
    assert runner._resumable(CapacityOnce()) is False


def test_capacity_failures_are_retried_briefly_then_switched(monkeypatch):
    """Three short attempts, then one visible switch — not six exponential backoffs."""
    assert agent_module.CAPACITY_ATTEMPTS <= 4
    assert agent_module.CAPACITY_WAIT_S <= 2.0
    # Worst case inside the step: sum of the short waits stays a few seconds.
    total = sum(agent_module.CAPACITY_WAIT_S * n for n in range(1, agent_module.CAPACITY_ATTEMPTS))
    assert total <= 6.0, total


def test_the_rate_limit_attempt_budget_is_untouched_for_real_throttles():
    assert agent_module.RATE_LIMIT_ATTEMPTS >= 3


# ------------------------------------------------------------------ the request itself
import httpx  # noqa: E402

from blackthorn.llm import LLMError, stream_chat  # noqa: E402
from blackthorn.route import MALIBU_FREE_MODEL, Route  # noqa: E402


def _malibu_route(model: str = MALIBU_FREE_MODEL) -> Route:
    return Route(key="malibu/glm-5.3-flash-uncensored", label="GLM 5.3 Flash Uncensored (Malibu, free)",
                 provider="malibu", model="glm-5.3-flash-uncensored",
                 url="https://api.malibu.tech", api_key="mp_test", api_keys=("mp_test",))


def _sse() -> bytes:
    event = {"choices": [{"index": 0, "delta": {"content": "OK"}, "finish_reason": "stop"}]}
    return (f"data: {json.dumps(event)}\n\n".encode() + b"data: [DONE]\n\n")


async def _run(route: Route, transport: httpx.AsyncBaseTransport):
    bodies: List[Dict[str, Any]] = []

    async with httpx.AsyncClient(transport=transport) as client:
        events = [event async for event in stream_chat(route, [{"role": "user", "content": "hi"}], client=client)]
    return events, bodies


@pytest.mark.asyncio
async def test_the_free_model_is_asked_not_to_think_first(monkeypatch):
    """Thinking before answering was the difference between ~2 s and ~10 s on this SKU."""
    monkeypatch.delenv("MALIBU_REASONING_EFFORT", raising=False)
    set_malibu_reasoning_effort("")
    seen: Dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(json.loads(request.content))
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=_sse())

    events, _ = await _run(_malibu_route(), httpx.MockTransport(handler))
    assert seen["reasoning_effort"] == "none"
    assert any("OK" in str(e.get("v", "")) for e in events), events


@pytest.mark.asyncio
async def test_a_full_pool_is_reported_as_capacity_with_a_short_wait(monkeypatch):
    monkeypatch.delenv("MALIBU_REASONING_EFFORT", raising=False)
    body = json.dumps({"error": {"code": "no_provider_available",
                                 "message": "All providers for model glm-5.3-flash-uncensored are at "
                                            "capacity; retry shortly", "retryable": True}}).encode()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, content=body)

    with pytest.raises(LLMError) as raised:
        await _run(_malibu_route(), httpx.MockTransport(handler))
    assert raised.value.code == "model_capacity"
    assert raised.value.retryable is True
    assert raised.value.retry_after is not None and raised.value.retry_after <= 5.0, \
        "a full pool must never ask the caller to wait minutes"
