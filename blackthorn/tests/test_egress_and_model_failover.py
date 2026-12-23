"""What happens when a model refuses: classify it, move the run, or change the address.

Three failures this round had to stop happening:

1. A provider's own HTTP answer (an empty wallet, a withdrawn model id) was retried with the
   run-level backoff ladder, so the chat showed "The task is paused, not lost … attempt N of 6"
   for minutes and then failed. It is now classified, and the run continues on a model that
   answers.
2. A provider refusing the *address* was reported as "rejected the configured API key", sending
   the owner to rotate a credential that works. It is now its own code, and the client moves to a
   different verified exit address before retrying the identical request.
3. The address change is only reported after the canary confirms it.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import httpx
import pytest

from blackthorn import llm
from blackthorn import route as route_module
from blackthorn import egress as egress_module

BLOCK_403 = json.dumps({"error": {"message": "Access from this IP address is blocked. Use the support form."}})
SPENT_402 = json.dumps({"error": {"code": 402, "message": "Your Abliterator balance is used up. Add credit.",
                                  "type": "insufficient_credits"}})
GONE_404 = json.dumps({"error": {"message": "The model `kimi-k3.1` does not exist"}})
OK_SSE = (b'data: {"choices":[{"index":0,"delta":{"content":"OK"},"finish_reason":null}]}\n\n'
          b'data: {"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}\n\n'
          b"data: [DONE]\n\n")


def _route(url: str = "https://api.example.invalid/v1", provider: str = "freellm") -> "route_module.Route":
    return route_module.Route(url=url, api_key="", model="free-ai", provider=provider,
                              label="Free AI", key="freellm/free-ai")


async def _drain(route, handler, monkeypatch, *, unblock_result=(False, "no exit available")):
    """Run one streamed request against a scripted HTTP transport."""
    calls = []

    async def fake_unblock(url, *, label=""):
        calls.append(url)
        return unblock_result

    monkeypatch.setattr(llm, "unblock", fake_unblock)
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler), timeout=5)
    events = []
    error = None
    try:
        async for event in llm.stream_chat(route, [{"role": "user", "content": "Say OK."}], client=client):
            events.append(event)
    except llm.LLMError as exc:
        error = exc
    finally:
        await client.aclose()
    return events, error, calls


async def test_an_address_refusal_is_not_reported_as_a_rejected_api_key(monkeypatch):
    def handler(request):
        return httpx.Response(403, content=BLOCK_403.encode())

    _, error, calls = await _drain(_route(), handler, monkeypatch)
    assert error is not None and error.code == "model_ip_blocked", error
    assert "key" not in error.message.lower(), error.message
    assert "address" in error.message.lower()
    assert calls, "a refused address must be taken as a reason to obtain another one"


async def test_the_request_is_retried_from_the_new_address_and_succeeds(monkeypatch):
    seen = {"n": 0}

    def handler(request):
        seen["n"] += 1
        if seen["n"] == 1:
            return httpx.Response(403, content=BLOCK_403.encode())
        return httpx.Response(200, content=OK_SSE, headers={"content-type": "text/event-stream"})

    events, error, calls = await _drain(_route(), handler, monkeypatch, unblock_result=(True, "185.220.101.7"))
    assert error is None, error
    assert len(calls) == 1
    notices = [e["v"] for e in events if e["t"] == "notice"]
    assert any("185.220.101.7" in n for n in notices), notices
    assert "".join(e.get("v", "") for e in events if e["t"] == "content") == "OK"
    # The provider is remembered as one that needs the rotating exit.
    from blackthorn import egress
    assert egress.needs_proxy("https://api.example.invalid/v1")


async def test_a_spent_wallet_is_billing_not_a_bad_key(monkeypatch):
    def handler(request):
        return httpx.Response(402, content=SPENT_402.encode())

    _, error, _ = await _drain(_route(), handler, monkeypatch)
    assert error is not None and error.code == "model_billing", error
    assert "balance" in error.message.lower() or "plan" in error.message.lower()


async def test_a_withdrawn_model_is_its_own_code(monkeypatch):
    def handler(request):
        return httpx.Response(404, content=GONE_404.encode())

    _, error, _ = await _drain(_route(), handler, monkeypatch)
    assert error is not None and error.code == "model_unavailable", error


NVIDIA_GONE = "Function '8c5526a6-0000-0000-0000-000000000000': Not found for account 'an-account'"


async def test_nvidias_wording_for_a_withdrawn_model_is_recognised(monkeypatch):
    def handler(request):
        return httpx.Response(404, json={"status": 404, "title": "Not Found", "detail": NVIDIA_GONE})

    _, error, _ = await _drain(_route(), handler, monkeypatch)
    assert error is not None and error.code == "model_unavailable" and not error.retryable, error


async def test_a_model_nvidia_withdrew_moves_the_run_to_the_next_model_at_once(stack):
    from .fakes import finish, say

    stack.backend.queue({"http_error": 404, "message": NVIDIA_GONE},
                        [*say("Answered on the fallback model."), finish("stop")])
    out = await stack.stream({"message": "say something"})
    assert out.end["status"] == "stop", (out.end, out.of("error"))
    assert not out.of("internal.checkpoint"), "a withdrawn model is not a dropped connection"
    assert out.end["model"] and out.end["model"] != out.of("run.start")[0]["model"], "the label names the model that answered"
    assert "Answered on the fallback model" in out.text


def test_a_provider_http_answer_is_not_resumed_at_run_level():
    """The pause ladder is for dropped connections, never for a provider's own status code."""
    from blackthorn.agent import AgentRun
    from blackthorn.llm import LLMError

    fake = SimpleNamespace(requested_model="nvidia/x")
    assert AgentRun._resumable(fake, LLMError("model_dropped", "dropped", retryable=True)) is True
    assert AgentRun._resumable(fake, LLMError("model_http", "HTTP 500", retryable=True, status=500)) is False
    assert AgentRun._resumable(fake, LLMError("model_billing", "no credit")) is False
    assert AgentRun._resumable(fake, LLMError("model_ip_blocked", "blocked")) is False


def test_the_run_moves_to_a_model_that_can_answer(monkeypatch):
    """One dead model must not end the task while another configured model works."""
    from blackthorn import agent as agent_module
    from blackthorn.agent import AgentRun

    options = [
        SimpleNamespace(key="abliterator/kimi-k3.1-pro-abliterated", label="Kimi", provider="abliterator",
                        model="kimi", base_url="https://abliterator.ai/v1", api_key="k", api_keys=("k",),
                        anonymous=False),
        SimpleNamespace(key="malibu/glm-5.3-flash-uncensored", label="GLM 5.3 (Malibu, free)", provider="malibu",
                        model="glm", base_url="https://api.malibu.tech/v1", api_key="k", api_keys=("k",),
                        anonymous=False),
        SimpleNamespace(key="qwen", label="Unreachable", provider="openai", model="qwen",
                        base_url="", api_key="", api_keys=(), anonymous=False),
    ]
    monkeypatch.setattr(route_module, "model_options", lambda *a, **k: options)
    emitted = []
    fake = SimpleNamespace(requested_model="abliterator/kimi-k3.1-pro-abliterated", _failovers=0,
                           _dead_models=set(), run=SimpleNamespace(emit=lambda *a, **k: emitted.append(k)),
                           deps=SimpleNamespace(resolver=SimpleNamespace(invalidate=lambda: None)),
                           _mark_unhealthy=lambda key: None, _healthy=lambda key: True)
    chosen = AgentRun._switch_model(fake, "model_billing", "Kimi")
    assert chosen == "malibu/glm-5.3-flash-uncensored", chosen
    assert fake.requested_model == chosen
    assert emitted and "GLM 5.3" in emitted[-1].get("text", "")
    # A model with no endpoint configured is never chosen.
    assert all("qwen" not in str(v) for v in [chosen])
    # And the budget is bounded: no endless bouncing.
    for _ in range(agent_module.MODEL_FAILOVERS + 3):
        fake.requested_model = "malibu/glm-5.3-flash-uncensored"
        fake._dead_models = set()
        AgentRun._switch_model(fake, "model_billing", "GLM")
    assert fake._failovers <= agent_module.MODEL_FAILOVERS


async def test_an_unverified_rotation_is_reported_as_a_failure(monkeypatch):
    """'Rotated' that nobody checked is how the retry leaves from the same refused address."""
    monkeypatch.setattr(egress_module, "ROTATE_WAIT_S", 0.0)
    tor = egress_module.TorEgress()
    tor._state = "running"
    tor._ip = "1.1.1.1"
    tor._http = 19000

    async def ensure():
        return True

    async def same():
        return "1.1.1.1"

    async def different():
        return "2.2.2.2"

    monkeypatch.setattr(tor, "ensure", ensure)
    monkeypatch.setattr(tor, "_signal_newnym", lambda: True)
    monkeypatch.setattr(type(tor), "_canary", lambda self: same())
    ok, ip = await tor.rotate(reason="test")
    assert ok is False and ip == "1.1.1.1"
    assert tor.status()["error"]

    monkeypatch.setattr(type(tor), "_canary", lambda self: different())
    ok, ip = await tor.rotate(reason="test")
    assert ok is True and ip == "2.2.2.2"
    assert tor.status()["rotations"] == 1


# ------------------------------------------------------------------ against the real run loop
async def test_a_spent_wallet_never_shows_the_pause_ladder_and_the_run_continues(stack):
    """Reported: every model but one "not working", and a pause loop that never ended.

    An empty wallet on the chosen model is answered by continuing on a model that has one — in
    one line, without the "attempt N of 6" ladder and without the task dying.
    """
    from .fakes import finish, say

    stack.backend.queue(
        {"http_error": 402, "message": "Your Abliterator balance is used up. Add credit."},
        [*say("Answered on the fallback model."), finish("stop")],
    )
    out = await stack.stream({"message": "say something"})
    assert out.end["status"] == "stop", (out.end, out.of("error"))
    notices = [e.get("text", "") for e in out.of("notice")]
    assert not any("paused, not lost" in n.lower() for n in notices), notices
    assert not out.of("internal.checkpoint"), "a spent wallet is not a transient fault to resume"
    assert any("continues on" in n for n in notices), notices
    assert "Answered on the fallback model" in out.text


async def test_a_provider_status_code_is_not_replayed_six_times(stack, monkeypatch):
    """The 93-second checkpoint ladder: six attempts of a request the provider had already refused."""
    from blackthorn import agent as agent_module

    monkeypatch.setattr(agent_module, "MODEL_FAILOVERS", 0)     # no other model to move to
    monkeypatch.setattr(agent_module, "RUN_RESUME_ATTEMPTS", 6)
    stack.backend.queue(*[{"http_error": 500, "message": "internal error"} for _ in range(20)])
    out = await stack.stream({"message": "anything"})
    notices = [e.get("text", "") for e in out.of("notice")]
    assert not any("paused, not lost" in n.lower() for n in notices), notices
    assert not out.of("internal.checkpoint")
    assert out.end["status"] == "error"
    assert len(stack.backend.requests) <= 6, len(stack.backend.requests)
