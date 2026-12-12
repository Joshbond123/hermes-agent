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
import json
import logging
import os
import time
from dataclasses import dataclass, field, replace
from typing import Dict, List, Optional, Tuple

log = logging.getLogger("blackthorn.route")

DEFAULT_BASE_URL = "https://integrate.api.nvidia.com"
DEFAULT_MODEL = "nvidia/nemotron-3-ultra-550b-a55b"
PROVIDER_KEYS_SETTING = "provider_keys"
INFERWAY_BASE_URL = "https://api.inferway.ai"
INFERWAY_MODEL = "inferway/qwen3.8-27b-uncensored"
# Abliterator: an OpenAI-compatible endpoint. The model id below is the one its live catalogue
# publishes (GET /v1/models on 2026-12-08), never a guessed spelling.
ABLITERATOR_BASE_URL = "https://abliterator.ai/v1"
ABLITERATOR_MODEL = "kimi-k3.1-pro-abliterated"
ABLITERATOR_KEY = "abliterator/" + ABLITERATOR_MODEL
# APIsFreeLLM: a keyless OpenAI-compatible endpoint. The model id below is the one its live
# catalogue publishes (GET /v1/models on 2026-12-09), never a guessed spelling. There is no key,
# signup or payment; the service limits each address to about 1 request/s and 2 in parallel with a
# 32k context, and answers HTTP 429 with Retry-After past the limit.
FREELLM_BASE_URL = "https://api.apisfreellm.com/v1"
FREELLM_MODEL = "free-ai"
FREELLM_KEY = "freellm/" + FREELLM_MODEL
# Malibu: an OpenAI- and Anthropic-compatible uncensored router at api.malibu.tech/v1. The model ids
# below are the ones its live catalogue publishes (GET /v1/models on 2026-12-11), never guessed ones.
# Two routes are listed because Malibu bills them differently: the free SKU (1M tokens/day, served by
# the community Apple Silicon pool) and the paid routed models, which need a funded account.
MALIBU_BASE_URL = "https://api.malibu.tech/v1"
MALIBU_MODEL_ID = "deepseek-v4.1-flash-uncensored"
MALIBU_MODEL = "malibu/" + MALIBU_MODEL_ID
MALIBU_FREE_MODEL_ID = "glm-5.3-flash-uncensored"
MALIBU_FREE_MODEL = "malibu/" + MALIBU_FREE_MODEL_ID
MALIBU_CONTEXT_TOKENS = 1_048_576          # deepseek-v4.1-flash-uncensored: 1M context, 131k output
MALIBU_FREE_CONTEXT_TOKENS = 200_000       # glm-5.3-flash-uncensored: 200k context, 65k output
PROVIDER_LABELS = {"groq": "GroqCloud", "abliterator": "Abliterator", "freellm": "APIsFreeLLM",
                   "malibu": "Malibu"}
# Nemotron 3 Ultra is documented at a 1M-token window; the agent's budget is deliberately far
# below it so a long tool-heavy run stays cheap, and overflow is still handled gracefully.
# Context windows the providers document for these models. Used for planning only: a request is
# still limited by the provider. A model whose window is not documented keeps the configured budget.
NVIDIA_ULTRA_CONTEXT_TOKENS = 262_144   # nvidia/nemotron-3-ultra-550b-a55b, native context
FREELLM_CONTEXT_TOKENS = 32_768         # APIsFreeLLM: 32k context

# ---- GroqCloud: OpenAI-compatible API, real streaming and tool calling.
# The client appends /v1/chat/completions, so the base has no /v1.
GROQ_BASE_URL = "https://api.groq.com/openai"
GROQ_MODEL_ID = "openai/gpt-oss-120b"
GROQ_MODEL = "groq/" + GROQ_MODEL_ID     # the catalogue id the picker shows
GROQ_KEYS_SETTING = "groq_api_keys"      # state_meta: keys added in Settings, newest first, no limit
GROQ_REASONING_SETTING = "groq_reasoning_effort"
GROQ_REASONING_EFFORTS = ("low", "medium", "high")   # what openai/gpt-oss-120b accepts
GROQ_CONTEXT_TOKENS = 131_072            # documented context window; max output 65,536

DEFAULT_CONTEXT_TOKENS = 131_072


def key_id(key: str) -> str:
    """Stable, non-secret identifier for one API key (safe to log or show in a run record)."""
    return "key-" + hashlib.sha256(str(key or "").encode()).hexdigest()[:10]


_now = time.monotonic


class ApiKeyRing:
    """One key in use per provider, moved to the next key only when that key fails or is throttled.

    The index is *sticky*: every request is sent with the key currently in use (``current()``), and
    only ``advance()`` - called after the provider rejected the key (401/402/403) or throttled it
    (429) - moves to the next one, where the ring then stays. Rotating on every request (the old
    round-robin) sent every other request through a dead key and paused the run each time.

    A key that was throttled is benched for the wait the provider asked for (60s when it said
    nothing); one that was rejected is benched for longer, since a wallet can be topped up. A
    benched key is skipped until its bench expires. The ring never exposes a key in its repr or in
    ``ids()``; callers get the secret only from ``current()``/``advance()`` and pass it straight to
    the Authorization header. Both are guarded by one asyncio lock, so two concurrent runs cannot
    race the index.
    """

    THROTTLE_BENCH_S = 60.0
    REJECT_BENCH_S = 600.0

    def __init__(self, keys: Tuple[str, ...] = ()) -> None:
        cleaned: List[str] = []
        for key in keys:
            key = str(key or "").strip()
            if key and key not in cleaned:
                cleaned.append(key)
        self._keys = tuple(cleaned)
        self._index = 0
        self._benched_until: Dict[int, float] = {}
        self._lock = asyncio.Lock()

    def __bool__(self) -> bool:
        return bool(self._keys)

    def __len__(self) -> int:
        return len(self._keys)

    def keys(self) -> Tuple[str, ...]:
        return self._keys

    def ids(self) -> List[str]:
        return [key_id(k) for k in self._keys]

    def states(self) -> List[Dict[str, object]]:
        """Health of every key, by public id only: ``in_use``, ``ready`` or ``benched``.

        A benched key is one that was rejected or throttled recently; it is skipped until its bench
        expires, and it returns to ``ready`` on its own. The key itself is never included.
        """
        now = _now()
        rows: List[Dict[str, object]] = []
        for index, key in enumerate(self._keys):
            until = self._benched_until.get(index)
            benched = until is not None and until > now
            state = "benched" if benched else ("in_use" if index == self._index else "ready")
            row: Dict[str, object] = {"id": key_id(key), "state": state}
            if benched:
                row["retry_in_s"] = int(until - now) + 1
            rows.append(row)
        return rows

    def current_id(self) -> str:
        """Public id of the key in use ('' for an empty ring); never the key itself."""
        return key_id(self._keys[self._index]) if self._keys else ""

    def _eligible(self, start: int) -> int:
        """The first key from ``start`` on (wrapping) whose bench has expired.

        When every key is benched, the one that recovers first is used: the request goes out with
        it and the provider's answer decides, instead of the ring refusing to pick.
        """
        now = _now()
        for offset in range(len(self._keys)):
            index = (start + offset) % len(self._keys)
            until = self._benched_until.get(index)
            if until is None or until <= now:
                self._benched_until.pop(index, None)
                return index
        return min(self._benched_until, key=self._benched_until.get) % len(self._keys)

    async def current(self) -> Tuple[str, str]:
        """The key in use and its public identifier. Does not advance the ring."""
        if not self._keys:
            return "", ""
        async with self._lock:
            self._index = self._eligible(self._index)
            return self._keys[self._index], key_id(self._keys[self._index])

    async def advance(self, *, status: Optional[int] = None, retry_after: Optional[float] = None) -> Tuple[str, str]:
        """The key in use failed or was throttled: bench it, move to the next key and return it."""
        if not self._keys:
            return "", ""
        async with self._lock:
            if status == 429:
                bench = max(1.0, float(retry_after or self.THROTTLE_BENCH_S))
            elif status is not None:
                bench = self.REJECT_BENCH_S
            else:
                bench = 0.0
            if bench > 0:
                self._benched_until[self._index] = _now() + bench
            self._index = self._eligible(self._index + 1)
            return self._keys[self._index], key_id(self._keys[self._index])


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
    wire: str = "openai"      # request format: "openai" (chat/completions, server-sent events)
    tools: bool = True        # does the model support native function calling?
    context_window: int = 0   # the model's real context window in tokens (0: not known; the configured value is used)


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
NVIDIA_FALLBACK_MODEL_ID = "nvidia/nemotron-3.5-super-vl-120b-a12b"
NVIDIA_FALLBACK_LABEL = "Nemotron 3.5 Super 120B"
QWEN_MODEL_ID = "orcarouter/Qwen3.8-27B-Uncensored"
QWEN_LABEL = "Qwen3.8 27B Uncensored"


INFERWAY_KEYS_SETTING = "inferway_api_keys"   # state_meta: keys added in Settings, newest first


def parse_key_list(raw: str) -> Tuple[str, ...]:
    """Keys as stored in the settings: a JSON list, or a comma/semicolon/newline separated string.

    Both spellings are accepted so a value written by hand (or by an older deployment) still loads;
    blanks and duplicates are dropped, order is kept.
    """
    text = str(raw or "").strip()
    if not text:
        return ()
    items: List[str] = []
    parsed_as_list = False
    if text.startswith("["):
        try:
            loaded = json.loads(text)
        except ValueError:
            loaded = None
        if isinstance(loaded, list):
            items = [str(x) for x in loaded]
            parsed_as_list = True
    if not parsed_as_list:  # "[]" is a JSON list with no keys in it, not a list containing "[]"
        items = text.replace(";", ",").replace("\n", ",").split(",")
    keys: List[str] = []
    for key in items:
        key = key.strip().strip('"').strip("'")
        if key and key not in keys:
            keys.append(key)
    return tuple(keys)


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
    wire: str = "openai"
    tools: bool = True
    anonymous: bool = False   # the provider serves an anonymous key when no personal one is set
    context_window: int = 0   # the model's real context window in tokens (0: not known; the configured value is used)

    @property
    def available(self) -> bool:
        return bool(self.base_url and (self.api_key or self.api_keys or self.anonymous))

    @property
    def reason(self) -> str:
        if not self.base_url:
            return "no endpoint URL is configured for this model on the server"
        if not (self.api_key or self.api_keys or self.anonymous):
            return "no API key is configured for this provider on the server"
        return ""

    def as_dict(self, *, active: bool = False) -> dict:
        return {"id": self.key, "label": self.label, "provider": self.provider, "model": self.model,
                "available": self.available, "reason": self.reason, "detail": self.detail,
                "active": active, "key_rotation": len(self.api_keys) or (1 if self.api_key else 0),
                "wire": self.wire, "tools": self.tools, "context_window": self.context_window}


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


def fallback_model(primary: str = "") -> str:
    """The fast NVIDIA model used when the configured primary never starts.

    NVIDIA's 550B Ultra endpoint can accept a connection and then never send a token. The fallback
    is a different hosted model, so the task continues instead of burning six first-byte timeouts.
    ``BLACKTHORN_FALLBACK_MODEL=""`` disables it.
    """
    primary = (primary or _env_or("BLACKTHORN_MODEL", DEFAULT_MODEL) or DEFAULT_MODEL).strip()
    raw = os.environ.get("BLACKTHORN_FALLBACK_MODEL")
    configured = NVIDIA_FALLBACK_MODEL_ID if raw is None else raw.strip()
    if configured and configured != primary:
        return configured
    return ""


def model_options(default_model: str = DEFAULT_MODEL) -> List[ModelOption]:
    """Every model this deployment knows about, in the order the picker shows them."""
    primary = _env_or("BLACKTHORN_MODEL", default_model) or default_model
    nvidia = ModelOption(
        key=primary,
        label=_env_or("BLACKTHORN_MODEL_LABEL") or ("Nemotron 3 Ultra" if primary == DEFAULT_MODEL else primary),
        provider="nvidia",
        model=primary,
        base_url=(_env_or("NVIDIA_BASE_URL", DEFAULT_BASE_URL) or DEFAULT_BASE_URL).rstrip("/"),
        api_key=_env_or("NVIDIA_API_KEY"),
        detail="NVIDIA hosted API · long context · tool calling",
        # NVIDIA documents a 262,144-token context for this model. Other model ids keep the
        # configured value: their window is not known here and must not be assumed.
        context_window=NVIDIA_ULTRA_CONTEXT_TOKENS if primary == DEFAULT_MODEL else 0,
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
    abliterator_keys = _provider_keys("abliterator", ("ABLITERATOR_API_KEYS", "ABLITERATOR_API_KEY"))
    abliterator = ModelOption(
        key=ABLITERATOR_KEY,
        label="Kimi K3.1 Pro Abliterated (Abliterator)",
        provider="abliterator",
        model=_env_or("ABLITERATOR_MODEL", ABLITERATOR_MODEL) or ABLITERATOR_MODEL,
        base_url=_openai_base(_env_or("ABLITERATOR_BASE_URL", ABLITERATOR_BASE_URL)),
        api_key=abliterator_keys[0] if abliterator_keys else "",
        api_keys=abliterator_keys,
        detail="Abliterator hosted API · OpenAI-compatible · tool calling"
               + (f" · {len(abliterator_keys)} key(s)" if abliterator_keys else ""),
    )
    # Keyless: ``anonymous`` means the endpoint serves requests with no key at all, so no
    # Authorization header is sent for it.
    freellm = ModelOption(
        key=FREELLM_KEY,
        label="Free AI (APIsFreeLLM)",
        provider="freellm",
        model=_env_or("FREELLM_MODEL", FREELLM_MODEL) or FREELLM_MODEL,
        base_url=_openai_base(_env_or("FREELLM_BASE_URL", FREELLM_BASE_URL)),
        api_key="",
        detail="APIsFreeLLM hosted endpoint · no key needed · OpenAI-compatible · tool calling"
               " · about 1 request/s and 2 in parallel per address",
        anonymous=True,
        context_window=FREELLM_CONTEXT_TOKENS,
    )
    options = [nvidia]
    alt = fallback_model(primary)
    if alt:
        options.append(ModelOption(
            key=alt,
            label=NVIDIA_FALLBACK_LABEL,
            provider="nvidia",
            model=alt,
            base_url=nvidia.base_url,
            api_key=nvidia.api_key,
            detail="NVIDIA hosted API · automatic fallback when the primary model stalls",
        ))
    groq_keys = _provider_keys("groq", ("GROQ_API_KEYS", "GROQ_API_KEY"))
    groq = ModelOption(
        key=GROQ_MODEL,
        label="GPT-OSS 120B (GroqCloud)",
        provider="groq",
        model=_env_or("GROQ_MODEL", GROQ_MODEL_ID) or GROQ_MODEL_ID,
        base_url=_openai_base(_env_or("GROQ_BASE_URL", GROQ_BASE_URL)),
        api_key=groq_keys[0] if groq_keys else "",
        api_keys=groq_keys,
        detail="GroqCloud · OpenAI-compatible · streaming · tool calling · reasoning effort "
               + groq_reasoning_effort(),
        context_window=GROQ_CONTEXT_TOKENS,
    )
    malibu_keys = _provider_keys("malibu", ("MALIBU_API_KEYS", "MALIBU_API_KEY"))
    malibu = ModelOption(
        key=MALIBU_MODEL,
        label="DeepSeek V4.1 Flash Uncensored (Malibu)",
        provider="malibu",
        model=_env_or("MALIBU_MODEL", MALIBU_MODEL_ID) or MALIBU_MODEL_ID,
        base_url=_openai_base(_env_or("MALIBU_BASE_URL", MALIBU_BASE_URL)),
        api_key=malibu_keys[0] if malibu_keys else "",
        api_keys=malibu_keys,
        detail="Malibu routed model · uncensored · OpenAI-compatible · tool calling · 1M context"
               + (f" · {len(malibu_keys)} key(s)" if malibu_keys else ""),
        context_window=MALIBU_CONTEXT_TOKENS,
    )
    # The free SKU: 1M tokens/day, served by Malibu's community Apple Silicon pool. It is listed
    # separately because on an unfunded account this is the route that actually answers.
    malibu_free = ModelOption(
        key=MALIBU_FREE_MODEL,
        label="GLM 5.3 Flash Uncensored (Malibu, free)",
        provider="malibu",
        model=_env_or("MALIBU_FREE_MODEL", MALIBU_FREE_MODEL_ID) or MALIBU_FREE_MODEL_ID,
        base_url=_openai_base(_env_or("MALIBU_BASE_URL", MALIBU_BASE_URL)),
        api_key=malibu_keys[0] if malibu_keys else "",
        api_keys=malibu_keys,
        detail="Malibu free SKU (1M tokens/day) · Apple Silicon pool · tool calling · 200k context",
        context_window=MALIBU_FREE_CONTEXT_TOKENS,
    )
    options.extend([qwen, inferway, abliterator, freellm, groq, malibu, malibu_free])
    return options


_GROQ_REASONING_EFFORT = ""   # the effort saved in Settings ("" = the environment's, or medium)


def groq_reasoning_effort() -> str:
    """The reasoning effort asked of Groq: the Settings value, else the environment's, else medium.

    Only low, medium and high are valid for ``openai/gpt-oss-120b``; anything else is refused by
    Groq with HTTP 400, so an unknown value falls back instead of being sent.
    """
    for value in (_GROQ_REASONING_EFFORT, _env_or("GROQ_REASONING_EFFORT")):
        value = (value or "").strip().lower()
        if value in GROQ_REASONING_EFFORTS:
            return value
    return "medium"


_MALIBU_REASONING_EFFORT = ""   # "" = the environment's, else "none"

# The free SKU reasons before it answers unless told otherwise: measured first-token times on
# glm-5.3-flash-uncensored were 5.1 s and 14.5 s with thinking on, 2.3 s and 3.1 s with it off.
MALIBU_REASONING_EFFORTS = ("", "none", "low", "medium", "high", "max")


def malibu_reasoning_effort() -> str:
    """The reasoning effort sent to Malibu. Defaults to "none": fast, and the model still answers."""
    if _MALIBU_REASONING_EFFORT:
        return _MALIBU_REASONING_EFFORT
    configured = (_env_or("MALIBU_REASONING_EFFORT") or "").strip().lower()
    if configured in MALIBU_REASONING_EFFORTS and configured:
        return configured
    return "none"


def set_malibu_reasoning_effort(value: str) -> None:
    global _MALIBU_REASONING_EFFORT
    value = (value or "").strip().lower()
    _MALIBU_REASONING_EFFORT = value if value in MALIBU_REASONING_EFFORTS else ""


def capacity_fallback_model(primary: str = "") -> str:
    """The model to answer with when a capacity-limited free pool will not serve the request.

    Malibu's free SKU is a community pool: it answers 429 "no provider available" after ~10 s
    when every slot is taken, and no amount of client patience creates a slot. Rather than make
    the user wait through retries that cannot succeed, one attempt is made on this model instead,
    visibly. ``BLACKTHORN_CAPACITY_FALLBACK_MODEL=""`` disables the switch; a non-empty value
    names the model to use.
    """
    primary = (primary or "").strip()
    raw = os.environ.get("BLACKTHORN_CAPACITY_FALLBACK_MODEL")
    if raw is not None and not raw.strip():
        return ""
    configured = (raw or "").strip() or fallback_model(primary)
    if configured and configured != primary:
        return configured
    return ""


def set_groq_reasoning_effort(value: str) -> None:
    global _GROQ_REASONING_EFFORT
    _GROQ_REASONING_EFFORT = value.strip().lower() if value and value.strip().lower() in GROQ_REASONING_EFFORTS else ""


def _provider_keys(provider: str, env_names: Tuple[str, ...]) -> Tuple[str, ...]:
    """Keys for a provider from the environment and from Settings (newest first, no duplicates)."""
    keys: List[str] = []
    for name in env_names:
        for key in (os.environ.get(name) or "").replace(";", ",").replace("\n", ",").split(","):
            key = key.strip().strip('"').strip("'")
            if key and key not in keys:
                keys.append(key)
    stored = _stored_provider_keys().get(provider) or []
    for key in stored:
        if key and key not in keys:
            keys.append(key)
    return tuple(keys)


_STORED_PROVIDER_KEYS: Dict[str, Tuple[str, ...]] = {}
_STORED_PROVIDER_KEYS_AT = 0.0


def set_stored_provider_keys(stored: Dict[str, Tuple[str, ...]]) -> None:
    """Remember the keys the owner saved in Settings (read asynchronously by the resolver)."""
    global _STORED_PROVIDER_KEYS, _STORED_PROVIDER_KEYS_AT
    _STORED_PROVIDER_KEYS = {k: tuple(v) for k, v in (stored or {}).items()}
    _STORED_PROVIDER_KEYS_AT = time.time()


def _stored_provider_keys() -> Dict[str, Tuple[str, ...]]:
    if time.time() - _STORED_PROVIDER_KEYS_AT > 15:
        return {}
    return dict(_STORED_PROVIDER_KEYS)


def _openai_base(url: str) -> str:
    """The client appends /v1/chat/completions, so a base given as …/v1 keeps one /v1."""
    url = (url or "").strip().rstrip("/")
    return url[:-3] if url.endswith("/v1") else url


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
        # Inferway keys the owner added in Settings (stored in the database, newest first). They
        # are read through the store asynchronously; the cache keeps the synchronous catalogue
        # honest between reads.
        self._stored_inferway: Tuple[str, ...] = ()
        self._stored_inferway_at = 0.0
        self._stored_groq: Tuple[str, ...] = ()      # GroqCloud keys added in Settings, newest first
        # Live model catalogues of the extra providers (Abliterator), refreshed from
        # their own /models endpoints at most every ten minutes and never on the request path.
        self._catalogues: Dict[str, Dict[str, Any]] = {}
        self._catalogue_at = 0.0
        # ``live`` is the Kaggle GPU. While its kernel is serving, the model it hosts has a real
        # endpoint even though no environment variable could have known it, so the catalogue is
        # resolved against that live address instead of the static configuration.
        self._live = live

    @staticmethod
    def _self_hosted(option: ModelOption) -> bool:
        """The local llama.cpp slot, not a hosted provider that happens to be non-NVIDIA."""
        return option.provider == "llamacpp" or option.key == QWEN_MODEL_ID

    def _ring(self, option: ModelOption) -> ApiKeyRing:
        """One stable ring per catalogue entry, so the key in use survives across requests.

        The ring is rebuilt only when the key set itself changes (a key added or removed in
        Settings, or the environment edited), never on length alone: the key *in use* must not
        reset just because a request came in.
        """
        keys = tuple(option.api_keys or ((option.api_key,) if option.api_key else ()))
        ring = self._rings.get(option.key)
        if ring is None or ring.keys() != keys:
            ring = ApiKeyRing(keys)
            self._rings[option.key] = ring
        return ring

    def active_key_id(self, key: str) -> str:
        """Public id of the key a catalogue entry is currently using ('' when it has none)."""
        option = self.find(key)
        return self._ring(option).current_id() if option is not None else ""

    # -- Inferway keys from Settings -----------------------------------------------------
    async def refresh_inferway_keys(self, *, force: bool = False, max_age: float = 15.0) -> Tuple[str, ...]:
        """The Inferway keys saved in Settings, read through the store (briefly cached, never raises)."""
        now = time.monotonic()
        if not force and (self._store is None or now - self._stored_inferway_at < max_age):
            return self._stored_inferway
        self._stored_inferway_at = now
        try:
            raw = await self._store.get_setting(INFERWAY_KEYS_SETTING)
        except Exception:  # noqa: BLE001 - a storage fault must not break model routing
            return self._stored_inferway
        self.set_inferway_keys(parse_key_list(raw))
        try:
            self.set_groq_keys(parse_key_list(await self._store.get_setting(GROQ_KEYS_SETTING)))
        except Exception:  # noqa: BLE001 - a storage fault must not break model routing
            pass
        try:
            self.set_groq_reasoning_effort(await self._store.get_setting(GROQ_REASONING_SETTING) or "")
        except Exception:  # noqa: BLE001
            pass
        try:
            providers_raw = await self._store.get_setting(PROVIDER_KEYS_SETTING)
            set_stored_provider_keys({k: tuple(v) for k, v in (json.loads(providers_raw) if providers_raw else {}).items()
                                     if isinstance(v, list)})
        except Exception:  # noqa: BLE001 - a storage fault must not break model routing
            pass
        return self._stored_inferway

    def set_inferway_keys(self, keys: Tuple[str, ...]) -> None:
        """Adopt the stored keys now; the Settings endpoints call this right after a save."""
        keys = tuple(keys)
        if keys != self._stored_inferway:
            self._stored_inferway = keys
            self._rings.pop(INFERWAY_MODEL, None)    # a different key set means a different ring

    def inferway_keys(self) -> Tuple[str, ...]:
        """Every Inferway key the deployment has: the ones added in Settings first, then the environment's."""
        option = next((o for o in model_options(self._default_model) if o.key == INFERWAY_MODEL), None)
        env = tuple(option.api_keys or ((option.api_key,) if option.api_key else ())) if option else ()
        merged = list(self._stored_inferway)
        merged += [k for k in env if k not in merged]
        return tuple(merged)

    # -- GroqCloud keys from Settings ----------------------------------------------------
    def set_groq_keys(self, keys: Tuple[str, ...]) -> None:
        """Adopt the stored Groq keys now; the Settings endpoints call this right after a save."""
        keys = tuple(keys)
        if keys != self._stored_groq:
            self._stored_groq = keys
            self._rings.pop(GROQ_MODEL, None)      # a different key set means a different ring

    def groq_keys(self) -> Tuple[str, ...]:
        """Every Groq key the deployment has: the ones added in Settings first, then the environment's."""
        option = next((o for o in model_options(self._default_model) if o.key == GROQ_MODEL), None)
        env = tuple(option.api_keys or ((option.api_key,) if option.api_key else ())) if option else ()
        merged = list(self._stored_groq)
        merged += [k for k in env if k not in merged]
        return tuple(merged)

    def _with_groq_keys(self, option: ModelOption) -> ModelOption:
        merged = self.groq_keys()
        if not merged or (option.api_keys or (option.api_key,)) == merged:
            return option
        return replace(option, api_keys=merged, api_key=merged[0])

    def groq_ring(self) -> ApiKeyRing:
        """The ring the Groq model's requests go through (rebuilt when the key set changes)."""
        option = self.find(GROQ_MODEL)
        return self._ring(option) if option is not None else ApiKeyRing(())

    def _with_inferway_keys(self, option: ModelOption) -> ModelOption:
        merged = self.inferway_keys()
        if not merged or (option.api_keys or (option.api_key,)) == merged:
            return option
        return replace(option, api_keys=merged, api_key=merged[0])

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
        # Rings are not cleared here: the key in use is sticky by design, and ``_ring`` rebuilds a
        # ring on its own whenever the key set really changes (environment or Settings edit).
        self._stored_inferway_at = 0.0

    def describe(self) -> dict:
        """Non-secret description used by the health endpoint and the UI."""
        return {"provider": "nvidia", "model": self.model_id(), "base_url": self.base_url(),
                "configured": bool(self.api_key()), "context_tokens": context_tokens()}

    def options(self) -> List[ModelOption]:
        options = model_options(self._default_model) + self._discovered_options()
        if self._stored_inferway:
            options = [self._with_inferway_keys(o) if o.key == INFERWAY_MODEL else o for o in options]
        if self._stored_groq:
            options = [self._with_groq_keys(o) if o.key == GROQ_MODEL else o for o in options]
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

    CATALOGUE_TTL = 600.0

    async def discover(self, provider: str, *, force: bool = False) -> Dict[str, Any]:
        """Ask a provider for the models it serves right now. Cached; never raises.

        A provider that publishes an OpenAI-style ``/v1/models`` list is asked for it.
        """
        now = time.monotonic()
        if not force and provider in self._catalogues and now - self._catalogue_at < self.CATALOGUE_TTL:
            return self._catalogues[provider]
        import httpx
        option = next((o for o in self.options() if o.provider == provider), None)
        if option is None or not option.base_url:
            return {"ok": False, "error": f"{provider} is not configured on this server", "models": []}
        headers = {"Authorization": f"Bearer {option.api_key}"} if option.api_key else {}
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(15.0, read=30.0)) as client:
                resp = await client.get(f"{option.base_url}/v1/models", headers=headers)
                data = resp.json().get("data", []) if resp.status_code == 200 else []
                models = [{"id": str(m.get("id") or "")} for m in data if m.get("id")]
                result = {"ok": resp.status_code == 200, "status": resp.status_code,
                          "models": models, "checked_at": int(time.time()),
                          "error": None if resp.status_code == 200 else f"HTTP {resp.status_code}"}
        except Exception as exc:  # noqa: BLE001 - discovery reports, it never raises
            result = {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:160]}", "models": []}
        self._catalogues[provider] = result
        self._catalogue_at = now
        return result

    def _discovered_options(self) -> List[ModelOption]:
        """Extra picker entries for models the live catalogues publish beyond the configured ones."""
        out: List[ModelOption] = []
        for provider, result in (self._catalogues or {}).items():
            base = next((o for o in model_options(self._default_model) if o.provider == provider), None)
            if base is None:
                continue
            known = {o.model for o in model_options(self._default_model) if o.provider == provider}
            for m in result.get("models") or []:
                # The id sent upstream must be the trimmed one, and a model must not appear twice.
                mid = str(m.get("id") or "").strip()
                if not mid or mid in known:
                    continue
                known.add(mid)
                out.append(replace(base, key=f"{provider}/{mid}", model=mid,
                                   label=f"{m.get('label') or mid} ({PROVIDER_LABELS.get(provider, provider)})"))
        return out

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
        await self.refresh_inferway_keys()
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
            return Route(url=option.base_url,
                         api_key=option.api_key,
                         model=option.model,
                         status="ONLINE", provider=option.provider, label=option.label, key=option.key,
                         api_keys=option.api_keys or ((option.api_key,) if option.api_key else ()),
                         key_ring=self._ring(option), wire=option.wire, tools=option.tools,
                         context_window=option.context_window)
        if getattr(self._live, "colab_live", False):
            option = self.find("")
            if option and option.base_url:
                return Route(url=option.base_url, api_key=option.api_key, model=option.model,
                             status="ONLINE", provider=option.provider, label=option.label, key=option.key,
                             api_keys=option.api_keys or ((option.api_key,) if option.api_key else ()),
                             key_ring=self._ring(option), context_window=option.context_window)
        now = time.monotonic()
        if not force and self._cached and (now - self._cached[0]) < self._ttl:
            return self._cached[1]
        key = self.api_key()
        if not key:
            raise RouteError("model_unconfigured",
                             "No NVIDIA API key is configured on the server, so the model cannot answer.")
        model_id = self.model_id()
        label = _env("BLACKTHORN_MODEL_LABEL") or ("Nemotron 3 Ultra" if model_id == DEFAULT_MODEL else model_id)
        route = Route(url=self.base_url(), api_key=key, model=model_id, status="ONLINE",
                      provider="nvidia", label=label, key=model_id,
                      api_keys=(key,), key_ring=ApiKeyRing((key,)),
                      context_window=NVIDIA_ULTRA_CONTEXT_TOKENS if model_id == DEFAULT_MODEL else 0)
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
