"""Where the model lives: NVIDIA's hosted Nemotron endpoint, configured by environment.

The model used to be reached through a per-boot tunnel that a GPU notebook published into D1;
that whole indirection is gone. NVIDIA serves an OpenAI-compatible API at a fixed base URL, so a
route is simply the base URL, the API key and the model id — there is nothing to poll, nothing to
publish, and no tunnel to die.

Kept deliberately small and dependency-free: the agent, the relay-free tool layer and the UI all
read the same ``Route`` object, and every caller already treats it as immutable.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import time
from dataclasses import dataclass, field, replace
from typing import List, Optional, Tuple

log = logging.getLogger("blackthorn.route")

DEFAULT_BASE_URL = "https://integrate.api.nvidia.com"
DEFAULT_MODEL = "nvidia/nemotron-3-ultra-550b-a55b"
INFERWAY_BASE_URL = "https://api.inferway.ai"
INFERWAY_MODEL = "inferway/qwen3.8-27b-uncensored"
# Nemotron 3 Ultra is documented at a 1M-token window; the agent's budget is deliberately far
# below it so a long tool-heavy run stays cheap, and overflow is still handled gracefully.
DEFAULT_CONTEXT_TOKENS = 131_072


def key_id(key: str) -> str:
    """Stable, non-secret identifier for one API key (safe to log or show in a run record)."""
    return "key-" + hashlib.sha256(str(key or "").encode()).hexdigest()[:10]


class ApiKeyRing:
    """Round-robin keys for one provider, consumed by each outbound model request.

    The counter is guarded by an asyncio lock, so two concurrent runs cannot both read the same
    index. The ring never exposes a key in its repr or in ``ids()``; callers get the secret only
    from ``next()`` and are expected to pass it straight to the Authorization header.
    """

    def __init__(self, keys: Tuple[str, ...] = ()) -> None:
        cleaned: List[str] = []
        for key in keys:
            key = str(key or "").strip()
            if key and key not in cleaned:
                cleaned.append(key)
        self._keys = tuple(cleaned)
        self._index = 0
        self._lock = asyncio.Lock()

    def __bool__(self) -> bool:
        return bool(self._keys)

    def __len__(self) -> int:
        return len(self._keys)

    def ids(self) -> List[str]:
        return [key_id(k) for k in self._keys]

    def next_index(self) -> int:
        return self._index

    async def next(self) -> Tuple[str, str]:
        """The next key and its public identifier; each call advances the ring once."""
        if not self._keys:
            return "", ""
        async with self._lock:
            key = self._keys[self._index % len(self._keys)]
            self._index += 1
            return key, key_id(key)


@dataclass(frozen=True)
class Route:
    url: str
    api_key: str
    model: str
    status: str = "ONLINE"
    provider: str = "nvidia"
    label: str = ""          # what the UI calls this model
    key: str = ""            # the catalogue id the user picked (defaults to the wire model id)
    key_id: str = ""         # non-secret identifier of the key used for this request
    api_keys: Tuple[str, ...] = ()
    key_ring: Optional[ApiKeyRing] = field(default=None, compare=False, repr=False)


class RouteError(RuntimeError):
    """The model endpoint is not usable; ``code`` tells the UI what to show."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


def context_tokens(default: int = DEFAULT_CONTEXT_TOKENS) -> int:
    """The context budget the agent plans with (the provider enforces its own limit)."""
    for name in ("BLACKTHORN_CONTEXT_TOKENS", "BLACKTHORN_MODEL_CONTEXT"):
        raw = _env(name)
        if raw:
            try:
                value = int(float(raw))
            except ValueError:
                continue
            if value > 1024:
                return value
    return default


# ==================================================================================================
# The models a conversation may use
# --------------------------------------------------------------------------------------------------
# One entry per model this deployment can actually serve. An entry whose credentials are absent is
# still listed — the picker then shows *why* it cannot be used instead of offering a button that
# fails. Nothing here is invented: each option maps to a real endpoint configured by environment.
# ==================================================================================================
NVIDIA_MODEL_ID = "nvidia/nemotron-3-ultra-550b-a55b"
QWEN_MODEL_ID = "orcarouter/Qwen3.8-27B-Uncensored"
QWEN_LABEL = "Qwen3.8 27B Uncensored"


@dataclass(frozen=True)
class ModelOption:
    key: str                 # what the session stores and the UI sends back
    label: str
    provider: str
    model: str               # wire model id
    base_url: str
    api_key: str
    detail: str = ""
    api_keys: Tuple[str, ...] = ()

    @property
    def available(self) -> bool:
        return bool(self.base_url and (self.api_key or self.api_keys))

    @property
    def reason(self) -> str:
        if not self.base_url:
            return "no endpoint URL is configured for this model on the server"
        if not (self.api_key or self.api_keys):
            return "no API key is configured for this provider on the server"
        return ""

    def as_dict(self, *, active: bool = False) -> dict:
        return {"id": self.key, "label": self.label, "provider": self.provider, "model": self.model,
                "available": self.available, "reason": self.reason, "detail": self.detail,
                "active": active, "key_rotation": len(self.api_keys) or (1 if self.api_key else 0)}


def _env_or(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


def _inferway_keys() -> Tuple[str, ...]:
    """Server-side Inferway keys, in rotation order.

    ``INFERWAY_API_KEYS`` is a comma/semicolon/newline list; ``INFERWAY_API_KEY_1..N`` supports the
    numbered spelling Render uses. The singular ``INFERWAY_API_KEY`` stays valid for one-key hosts.
    """
    keys: List[str] = []
    for name in ("INFERWAY_API_KEYS", "INFERWAY_API_KEY"):
        raw = os.environ.get(name) or ""
        for key in raw.replace(";", ",").replace("\n", ",").split(","):
            key = key.strip().strip('"').strip("'")
            if key and key not in keys:
                keys.append(key)
    for index in range(1, 17):
        key = (os.environ.get(f"INFERWAY_API_KEY_{index}") or "").strip().strip('"').strip("'")
        if key and key not in keys:
            keys.append(key)
    return tuple(keys)


def model_options(default_model: str = DEFAULT_MODEL) -> List[ModelOption]:
    """Every model this deployment knows about, in the order the picker shows them."""
    nvidia = ModelOption(
        key=_env_or("BLACKTHORN_MODEL", default_model) or default_model,
        label="Nemotron 3 Ultra",
        provider="nvidia",
        model=_env_or("BLACKTHORN_MODEL", default_model) or default_model,
        base_url=(_env_or("NVIDIA_BASE_URL", DEFAULT_BASE_URL) or DEFAULT_BASE_URL).rstrip("/"),
        api_key=_env_or("NVIDIA_API_KEY"),
        detail="NVIDIA hosted API · long context · tool calling",
    )
    inferway_keys = _inferway_keys()
    inferway = ModelOption(
        key=INFERWAY_MODEL,
        label="Qwen 3.8 27B Uncensored (Inferway)",
        provider="openai",
        model=INFERWAY_MODEL,
        base_url=(_env_or("INFERWAY_BASE_URL", INFERWAY_BASE_URL) or INFERWAY_BASE_URL).rstrip("/"),
        api_key=inferway_keys[0] if inferway_keys else "",
        api_keys=inferway_keys,
        detail=("Inferway hosted API · round-robin keys · tool calling"
                + (f" · {len(inferway_keys)} keys" if inferway_keys else "")),
    )
    # A self-hosted Qwen is served by llama.cpp over an OpenAI-compatible API; it needs a base URL
    # (typically the notebook's tunnel) and, for llamacpp, no API key is required but one is accepted.
    # The self-hosted Qwen is served by llama.cpp on the Kaggle GPU over an OpenAI-compatible API.
    # KAGGLE_MODEL_* is the deployment's own spelling; QWEN_* stays supported so an existing
    # environment keeps working.
    qwen_url = (_env_or("QWEN_BASE_URL") or _env_or("QWEN38_BASE_URL")
                or _env_or("KAGGLE_MODEL_URL") or "").rstrip("/")
    qwen_key = _env_or("QWEN_API_KEY") or _env_or("QWEN38_API_KEY") or _env_or("KAGGLE_MODEL_KEY") or "sk-local"
    qwen_model = _env_or("QWEN_MODEL") or _env_or("KAGGLE_MODEL_ID") or QWEN_MODEL_ID
    qwen = ModelOption(
        key=qwen_model,
        label=_env_or("KAGGLE_MODEL_LABEL") or QWEN_LABEL,
        provider="llamacpp" if qwen_url else "openai",
        model=qwen_model,
        base_url=qwen_url,
        api_key=qwen_key if qwen_url else "",
        detail="Q6_K · served by llama.cpp on the Kaggle GPU · tool calling",
    )
    return [nvidia, qwen, inferway]


class RouteResolver:
    """The NVIDIA route, or an honest error that says exactly what is missing."""

    def __init__(self, store: object = None, *, ttl: float = 8.0, default_model: str = DEFAULT_MODEL,
                 live: object = None):
        # ``store`` is accepted for backwards compatibility with the D1-backed resolver; the
        # NVIDIA route needs no database row.
        self._store = store
        self._ttl = ttl
        self._default_model = default_model
        self._cached: Optional[tuple[float, Route]] = None
        self._rings: Dict[str, ApiKeyRing] = {}
        # ``live`` is the Kaggle GPU. While its kernel is serving, the model it hosts has a real
        # endpoint even though no environment variable could have known it, so the catalogue is
        # resolved against that live address instead of the static configuration.
        self._live = live

    @staticmethod
    def _self_hosted(option: ModelOption) -> bool:
        """The local llama.cpp slot, not a hosted provider that happens to be non-NVIDIA."""
        return option.provider == "llamacpp" or option.key == QWEN_MODEL_ID

    def _ring(self, option: ModelOption) -> ApiKeyRing:
        """One stable ring per catalogue entry, so rotation survives across requests."""
        keys = option.api_keys or ((option.api_key,) if option.api_key else ())
        ring = self._rings.get(option.key)
        if ring is None or len(ring) != len(keys):
            ring = ApiKeyRing(tuple(keys))
            self._rings[option.key] = ring
        return ring

    # -- provider facts -------------------------------------------------------
    @property
    def provider(self) -> str:
        return "nvidia"

    def base_url(self) -> str:
        return (_env("NVIDIA_BASE_URL", DEFAULT_BASE_URL) or DEFAULT_BASE_URL).rstrip("/")

    def model_id(self) -> str:
        return _env("BLACKTHORN_MODEL", self._default_model) or self._default_model

    def api_key(self) -> str:
        return _env("NVIDIA_API_KEY")

    def invalidate(self) -> None:
        self._cached = None
        # Keys can be rotated in the environment between requests; rebuild rings on the next read.
        self._rings.clear()

    def describe(self) -> dict:
        """Non-secret description used by the health endpoint and the UI."""
        return {"provider": "nvidia", "model": self.model_id(), "base_url": self.base_url(),
                "configured": bool(self.api_key()), "context_tokens": context_tokens()}

    def options(self) -> List[ModelOption]:
        options = model_options(self._default_model)
        live = dict(getattr(self._live, "live_endpoints", {}) or {})
        if not live:
            return options
        out: List[ModelOption] = []
        live_key = str(getattr(self._live, "key", "") or "")
        live_url = str(getattr(self._live, "url", "") or "")
        served = str(getattr(self._live, "model", "") or "")
        colab_live = bool(getattr(self._live, "colab_live", False))
        for option in options:
            if colab_live and self._self_hosted(option):
                url = str(getattr(self._live, "url", "") or "")
                adopt = str(getattr(self._live, "model", "") or option.model)
            else:
                url = live.get(option.key) or live.get(option.model)
                # The kernel publishes the id it actually serves, which need not equal the id this
                # deployment was configured with; the self-hosted slot follows the GPU regardless.
                adopt = served if (url is None and not option.base_url and self._self_hosted(option)) else ""
                if url is None and adopt and live_url:
                    url = live_url
            if url and (not option.base_url or url != option.base_url or (adopt and adopt != option.model)):
                # The key that the kernel actually enforces wins over a configured one: a rotated
                # key must not leave the catalogue advertising a credential the endpoint rejects.
                if getattr(self._live, "colab_live", False) and self._self_hosted(option):
                    option = replace(option, base_url=url, api_key=live_key or "sk-local",
                                     model=(adopt or option.model),
                                     label="Qwen3.8 27B (Colab GPU)",
                                     detail="Q4_K_M · served by llama.cpp on Colab · tool calling")
                else:
                    option = replace(option, base_url=url, api_key=live_key or option.api_key or "sk-local",
                                     model=(adopt or option.model),
                                     detail=(option.detail + " · served by the Kaggle GPU").strip(" ·"))
            out.append(option)
        return out

    def find(self, key: str = "") -> Optional[ModelOption]:
        """The catalogue entry for ``key`` (falls back to the configured default model)."""
        wanted = (key or "").strip()
        options = self.options()
        if not wanted:
            if getattr(self._live, "colab_live", False):
                for option in options:
                    if self._self_hosted(option) and option.base_url:
                        return option
            return options[0]
        for option in options:
            if wanted in (option.key, option.model, option.label):
                return option
        return None

    def describe_all(self, *, active: str = "") -> dict:
        options = self.options()
        default = options[0]
        if getattr(self._live, "colab_live", False):
            default = next((o for o in options if o.provider != "nvidia" and o.base_url), default)
        chosen = (active or "").strip() or default.key
        # The Kaggle endpoint publishes its own probe result, so the picker can show a live
        # connection state and latency instead of a guess.
        health = dict(getattr(self._live, "health_snapshot", {}) or {})
        models = []
        for option in options:
            entry = option.as_dict(active=option.key == chosen or option.model == chosen)
            if health and option.model == health.get("model"):
                entry["status"] = health.get("status") or ("ONLINE" if health.get("ok") else "DOWN")
                entry["latency_ms"] = health.get("latency_ms")
                entry["checked_at"] = health.get("checked_at")
                if not health.get("ok"):
                    entry["reason"] = str(health.get("error") or entry.get("reason") or "")[:200]
            models.append(entry)
        return {"models": models, "active": chosen, "default": default.key}

    async def get(self, *, force: bool = False, model: str = "") -> Route:
        wanted = (model or "").strip()
        if wanted:
            option = self.find(wanted)
            if option is None:
                # An unknown id is a client error, not a reason to silently serve a different model.
                raise RouteError("model_unknown", f"The model “{wanted}” is not configured on this server.")
            if not option.available:
                raise RouteError("model_unconfigured",
                                 f"{option.label} is not available: {option.reason}.")
            # The hosted model publishes a live probe result. Retrying a kernel that is not running
            # for five minutes is not recovery, it is a hang: say so at once instead.
            health = dict(getattr(self._live, "health_snapshot", {}) or {})
            if health and option.model == health.get("model") and health.get("ok") is False:
                raise RouteError("model_offline",
                                 f"{option.label} is not answering right now: "
                                 f"{health.get('error') or 'the endpoint is down'}.")
            note = getattr(self._live, "note_activity", None)
            if note is not None and option.base_url and option.base_url == getattr(self._live, "url", ""):
                # A real inference request keeps the GPU's idle clock from expiring mid-task.
                await note(f"{option.label} inference")
            return Route(url=option.base_url, api_key=option.api_key, model=option.model,
                         status="ONLINE", provider=option.provider, label=option.label, key=option.key,
                         api_keys=option.api_keys or ((option.api_key,) if option.api_key else ()),
                         key_ring=self._ring(option))
        if getattr(self._live, "colab_live", False):
            option = self.find("")
            if option and option.base_url:
                return Route(url=option.base_url, api_key=option.api_key, model=option.model,
                             status="ONLINE", provider=option.provider, label=option.label, key=option.key,
                             api_keys=option.api_keys or ((option.api_key,) if option.api_key else ()),
                             key_ring=self._ring(option))
        now = time.monotonic()
        if not force and self._cached and (now - self._cached[0]) < self._ttl:
            return self._cached[1]
        key = self.api_key()
        if not key:
            raise RouteError("model_unconfigured",
                             "No NVIDIA API key is configured on the server, so the model cannot answer.")
        route = Route(url=self.base_url(), api_key=key, model=self.model_id(), status="ONLINE",
                      provider="nvidia", label="Nemotron 3 Ultra", key=self.model_id(),
                      api_keys=(key,), key_ring=ApiKeyRing((key,)))
        self._cached = (now, route)
        return route

    async def get_computer(self, *, force: bool = False) -> Route:
        """Deprecated: the computer is no longer served by the model host.

        Kept so an older caller gets a clear error instead of an attribute crash.
        """
        raise RouteError("computer_moved",
                         "The computer is a GitHub Codespace now; it is not reached through the model route.")


async def probe(client, route: Route, timeout: float = 15.0) -> dict:
    """One authenticated round-trip that proves the route works right now."""
    started = time.monotonic()
    try:
        resp = await client.get(f"{route.url}/v1/models",
                                headers={"Authorization": f"Bearer {route.api_key}"},
                                timeout=timeout)
    except Exception as exc:  # noqa: BLE001 - a probe reports, it does not raise
        return {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:160]}",
                "latency_ms": int((time.monotonic() - started) * 1000)}
    latency = int((time.monotonic() - started) * 1000)
    if resp.status_code != 200:
        return {"ok": False, "status": resp.status_code,
                "error": str(resp.text)[:200], "latency_ms": latency}
    try:
        ids = [m.get("id") for m in (resp.json().get("data") or [])]
    except ValueError:
        ids = []
    return {"ok": True, "status": 200, "latency_ms": latency, "models": len(ids),
            "model_available": (route.model in ids) if ids else None}
