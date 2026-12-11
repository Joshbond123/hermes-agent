"""Runtime settings. Every secret comes from the environment (Render) or from the store — never from source."""

from __future__ import annotations

import os
from dataclasses import dataclass, field


def _int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, "") or default)
    except ValueError:
        return default


def _float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, "") or default)
    except ValueError:
        return default


@dataclass(frozen=True)
class Settings:
    # ---- storage -------------------------------------------------------------------------
    store: str = field(default_factory=lambda: os.environ.get("BLACKTHORN_STORE", "").strip().lower())
    sqlite_path: str = field(default_factory=lambda: os.environ.get("BLACKTHORN_SQLITE_PATH", "blackthorn-dev.sqlite3"))
    # Turso database (BLACKTHORN_STORE=turso): its address (libsql:// or https://) and an access token.
    database_url: str = field(default_factory=lambda: os.environ.get("BLACKTHORN_DATABASE_URL", "").strip())
    database_token: str = field(default_factory=lambda: os.environ.get("BLACKTHORN_DATABASE_TOKEN", "").strip())
    session_source: str = "blackthorn-studio"  # value of sessions.source for chats created here

    # ---- model context budget (the agent's planning budget; Nemotron itself allows far more) ----
    # When these disagree the engine rejects long steps (ContextOverflow) and the run
    # thrashes on trimming — one of the real causes of mid-task interruptions.
    # completion_reserve is what is kept free for the answer *inside* that same window
    # (llama.cpp budgets n_ctx = prompt + prediction). 4096 (the old default) left only ~2k tokens
    # for tool schemas + system + history, which silently truncated the conversation after a couple
    # of turns; 2048 doubles the usable history and a hit-the-limit answer is continued seamlessly.
    # The agent budget follows the engine's window (BLACKTHORN_CONTEXT_TOKENS, falling back to
    # QWEN38_NUM_CTX), and the run additionally clamps it to whatever the server reports on
    # /props. The default therefore tracks the engine rather than a hardcoded guess.
    context_tokens: int = field(default_factory=lambda: _int(
        "BLACKTHORN_CONTEXT_TOKENS", _int("QWEN38_NUM_CTX", 16384)))
    completion_reserve_tokens: int = field(default_factory=lambda: _int("BLACKTHORN_COMPLETION_RESERVE", 2048))
    chars_per_token: float = 3.2  # conservative for English + code

    # ---- agent loop limits ----------------------------------------------------------------
    # Defaults are sized for multi-hour autonomous work, not a short chat turn.
    # Env vars still override. Per-step cap exists only as a safety valve against
    # a single model response exploding into dozens of calls.
    max_steps: int = field(default_factory=lambda: _int("BLACKTHORN_MAX_STEPS", 160))
    max_tool_calls: int = field(default_factory=lambda: _int("BLACKTHORN_MAX_TOOL_CALLS", 400))
    max_calls_per_step: int = field(default_factory=lambda: _int("BLACKTHORN_MAX_CALLS_PER_STEP", 16))  # concurrency
    max_repeat_calls: int = 2          # identical (tool, args) executions allowed per run
    tool_progress_s: float = 10.0      # heartbeat cadence while a tool is still running (never look idle)
    max_malformed_calls: int = 8
    # Bounded continuation nudges when the model stops while its own task list is still open.
    max_completion_nudges: int = field(default_factory=lambda: _int("BLACKTHORN_COMPLETION_NUDGES", 3))
    run_timeout_s: float = field(default_factory=lambda: _float("BLACKTHORN_RUN_TIMEOUT", 14400.0))

    # ---- network timeouts -----------------------------------------------------------------
    llm_connect_timeout_s: float = 12.0
    # Chain-of-thought is off by default: a trivial reply took ~9 s to first token, ~8.7 s of which was hidden
    # reasoning. Set BLACKTHORN_THINKING=1 to restore it for hard reasoning tasks.
    thinking: bool = field(default_factory=lambda: os.environ.get("BLACKTHORN_THINKING", "0").strip() == "1")
    llm_idle_timeout_s: float = field(default_factory=lambda: _float("BLACKTHORN_LLM_IDLE_TIMEOUT", 120.0))
    # Max wait for the model's first response bytes (prefill included). A stream that never starts is
    # closed and retried after this, instead of sitting for the whole idle window.
    llm_first_byte_timeout_s: float = field(default_factory=lambda: _float("BLACKTHORN_LLM_FIRST_BYTE_TIMEOUT", 45.0))
    tool_timeout_s: float = 180.0
    heartbeat_s: float = 12.0

    # ---- tool output budgets (characters handed back to the model) ---------------------------
    tool_result_chars: int = 3200
    ui_result_chars: int = 1200

    # ---- attachments ----------------------------------------------------------------------
    max_attachments: int = 5
    max_attachment_chars: int = 200_000
    attachment_preview_chars: int = 1500

    # ---- history --------------------------------------------------------------------------
    history_messages: int = 48
    run_ttl_s: float = 900.0           # finished runs stay resumable this long
    max_active_runs: int = 4

    def resolved_store(self) -> str:
        """``d1``, ``turso`` or ``sqlite``: the explicit setting, else what the environment configures."""
        if self.store in ("d1", "sqlite", "turso"):
            return self.store
        if self.database_url:
            return "turso"
        has_d1 = all(os.environ.get(k) for k in ("CLOUDFLARE_API_TOKEN", "CLOUDFLARE_ACCOUNT_ID", "CLOUDFLARE_D1_DATABASE_ID"))
        return "d1" if has_d1 else "sqlite"


def get_settings() -> Settings:
    return Settings()
