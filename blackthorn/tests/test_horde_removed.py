"""Stable Horde (stablehorde.net) is removed from Blackthorn.

The removal must be complete (no provider, model, request handler, setting or key) and must not
take shared provider code with it: Abliterator and APIsFreeLLM keep working through the same
endpoints.
"""

import pathlib
import socket

import httpx

from blackthorn import api, llm, route

ROOT = pathlib.Path(__file__).resolve().parents[1]
SOURCES = [ROOT / "route.py", ROOT / "llm.py", ROOT / "api.py", ROOT / "agent.py", ROOT / "config.py",
           *sorted((ROOT / "ui" / "src").rglob("*.ts")), *sorted((ROOT / "ui" / "src").rglob("*.tsx"))]


def test_no_source_file_refers_to_the_horde():
    offenders = [str(p.relative_to(ROOT)) for p in SOURCES
                 if p.exists() and any(word in p.read_text().lower() for word in ("horde", "stablehorde"))]
    assert offenders == [], f"Stable Horde is still referenced in {offenders}"


def test_no_horde_environment_variable_is_read():
    names = set()
    for p in SOURCES:
        if p.exists() and p.suffix == ".py":
            names |= {part.strip('"\'') for part in __import__("re").findall(r"[A-Z_]{6,}", p.read_text())}
    assert not [n for n in names if "HORDE" in n]


async def test_an_old_horde_key_in_the_environment_changes_nothing(monkeypatch):
    monkeypatch.setenv("AI_HORDE_API_KEY", "000000000007")
    monkeypatch.setenv("AI_HORDE_API_KEYS", "000000000008")
    monkeypatch.setenv("AI_HORDE_MODEL", "koboldcpp/anything")
    providers = {o.provider for o in route.model_options()}
    assert "horde" not in providers and not [o for o in route.model_options() if "horde" in o.key.lower()]
    assert {"nvidia", "abliterator", "freellm", "groq", "malibu"} <= providers
    assert "horde" not in api.PROVIDERS and "horde" not in api._PROVIDER_ENV


async def test_the_horde_is_not_listed_and_not_routable_and_never_contacted(stack, monkeypatch):
    asked: list[str] = []
    real = socket.getaddrinfo

    def spy(host, *a, **k):
        asked.append(str(host))
        return real(host, *a, **k)

    monkeypatch.setattr(socket, "getaddrinfo", spy)
    async with httpx.AsyncClient(timeout=30) as c:
        providers = (await c.get(f"{stack.url}/api/providers")).json()["providers"]
        assert {p["id"] for p in providers} == {"abliterator", "freellm", "malibu"}
        models = (await c.get(f"{stack.url}/api/models")).json()["models"]
        assert not [m for m in models if "horde" in str(m).lower()]
        # A Horde model id from an old saved session is a clear client error, never a request to the Horde.
        out = await stack.stream({"message": "hello", "model": "horde/koboldcpp/Gemma-4-E4B-it-Ultra-Uncensored-Heretic"})
        assert out.status == 409, "refused before any request is made"
        assert out.error_body["detail"]["code"] == "model_unknown"
        assert not [h for h in asked if "horde" in h], "nothing resolved a Horde host name"


def test_the_horde_request_code_is_gone_from_the_stream_layer():
    gone = [name for name in ("_horde_need", "_horde_fit", "_horde_capacity_error", "_HORDE_ALLOWANCE",
                              "HORDE_FIT_MIN") if hasattr(llm, name)]
    assert gone == []
    assert "kudos" not in pathlib.Path(llm.__file__).read_text().lower()
    assert not [n for n in dir(route) if "HORDE" in n]
