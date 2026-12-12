"""Malibu (uncensored router) as a Blackthorn provider.

The model ids are the ones `GET https://api.malibu.tech/v1/models` publishes; the two routes are
listed separately because Malibu bills them differently — the free SKU answers on an unfunded
account, the routed models need a funded one.
"""

from __future__ import annotations

from .fakes import call, finish, say


def _options(**env):
    import os
    from blackthorn import route

    saved = {k: os.environ.get(k) for k in env}
    os.environ.update({k: v for k, v in env.items() if v is not None})
    for k, v in env.items():
        if v is None:
            os.environ.pop(k, None)
    try:
        return {o.key: o for o in route.model_options()}
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def test_the_requested_model_is_in_the_catalogue():
    from blackthorn import route

    options = _options(MALibu_unused=None, MALIBU_API_KEY="test-key", MALIBU_API_KEYS=None)
    assert route.MALIBU_MODEL in options
    opt = options[route.MALIBU_MODEL]
    assert opt.provider == "malibu"
    assert opt.model == "deepseek-v4.1-flash-uncensored"
    assert opt.base_url == "https://api.malibu.tech", "the client appends /v1/chat/completions"
    assert opt.context_window == 1_048_576
    assert opt.tools and opt.available
    assert "Malibu" in opt.label


def test_the_free_sku_is_listed_as_its_own_route():
    from blackthorn import route

    options = _options(MALIBU_API_KEY="test-key")
    opt = options[route.MALIBU_FREE_MODEL]
    assert opt.model == "glm-5.3-flash-uncensored"
    assert opt.context_window == 200_000
    assert "free" in opt.label.lower()


def test_without_a_key_the_model_is_listed_but_not_offered():
    from blackthorn import route

    options = _options(MALIBU_API_KEY=None, MALIBU_API_KEYS=None)
    opt = options[route.MALIBU_MODEL]
    assert not opt.available
    assert "key" in opt.reason


def test_several_keys_are_kept_for_rotation():
    from blackthorn import route

    options = _options(MALIBU_API_KEY="key-a", MALIBU_API_KEYS="key-a, key-b")
    assert options[route.MALIBU_MODEL].api_keys == ("key-a", "key-b")


def test_malibu_is_managed_like_any_other_provider():
    from blackthorn import api

    assert "malibu" in api.PROVIDERS
    assert api._PROVIDER_ENV["malibu"] == ("MALIBU_API_KEYS", "MALIBU_API_KEY")
    # 25+ published models would flood the picker, so its catalogue is not auto-discovered.
    assert "malibu" not in api.DISCOVERY_PROVIDERS


async def test_the_picker_offers_both_malibu_routes(stack, monkeypatch):
    monkeypatch.setenv("MALIBU_API_KEY", "test-key")
    stack.services.resolver.invalidate()
    import httpx

    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.get(f"{stack.url}/api/models")
        # the endpoint is authenticated like the rest of the app
        if resp.status_code in (401, 403):
            login = await client.post(f"{stack.url}/api/auth/login", json={"password": stack.password})
            assert login.status_code == 200
            resp = await client.get(f"{stack.url}/api/models")
    assert resp.status_code == 200, resp.text
    models = {m["id"]: m for m in resp.json()["models"]}
    assert "malibu/deepseek-v4.1-flash-uncensored" in models
    assert "malibu/glm-5.3-flash-uncensored" in models
    assert models["malibu/deepseek-v4.1-flash-uncensored"]["available"] is True


async def test_a_chat_can_run_on_the_malibu_route(stack, monkeypatch):
    """End to end: the picker's key selects the Malibu upstream and the agent answers from it."""
    monkeypatch.setenv("MALIBU_API_KEY", "test-key")
    monkeypatch.setenv("MALIBU_BASE_URL", stack.backend_srv.url)
    stack.services.resolver.invalidate()
    stack.backend.queue([*say("Answered by the Malibu route."), finish("stop")])

    out = await stack.stream({"message": "Say which route answered.",
                              "model": "malibu/deepseek-v4.1-flash-uncensored"})

    assert out.end["status"] == "stop", (out.end, out.of("error"))
    assert out.of("run.start")[0]["model"] == "deepseek-v4.1-flash-uncensored"
    assert "Answered by the Malibu route." in out.text
    # the request really went to the base URL the environment named, with Malibu's wire model id
    assert stack.backend.requests, "no request reached the Malibu upstream"
    assert stack.backend.requests[-1]["model"] == "deepseek-v4.1-flash-uncensored"


async def test_a_routed_model_without_balance_says_so(stack, monkeypatch):
    """Malibu answers 403 routed_model_billing_unsupported on an unfunded account.

    The run must surface that as a provider error instead of pretending the model answered.
    """
    monkeypatch.setenv("MALIBU_API_KEY", "test-key")
    monkeypatch.setenv("MALIBU_BASE_URL", stack.backend_srv.url)
    stack.services.resolver.invalidate()
    stack.backend.queue({"http_error": 403,
                         "message": "Account billing mode is unsupported on routed models"})

    out = await stack.stream({"message": "Say hello.",
                              "model": "malibu/deepseek-v4.1-flash-uncensored"})

    end = out.end
    errors = [e for e in out.of("error") if e.get("message")]
    assert errors, out.events[-5:]
    message = errors[-1]["message"]
    detail = str(out.end.get("detail") or errors[-1].get("detail") or "")
    # It must name the account, not the key: rotating a working credential is not the fix.
    assert errors[-1]["code"] == "model_billing", errors[-1]
    assert "billing" in (message + detail).lower()
    assert "account" in message.lower()
    assert "task is saved" in message.lower()
    assert end.get("status") != "stop" or errors
