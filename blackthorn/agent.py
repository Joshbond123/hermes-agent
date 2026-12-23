"""The agent loop.

One streamed OpenAI-compatible chat completion per step, with the model choosing tools itself through
native ``tool_calls`` (no keyword gate, no text protocol). Each step's text is streamed to the client
immediately; tool results go back as proper ``role: "tool"`` messages. The loop is bounded (steps, tool calls,
duplicate calls, malformed arguments, wall-clock) and always ends with a real answer or an honest error.
Private reasoning (``reasoning`` deltas and ``<think>`` blocks) is never forwarded or stored.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

import httpx

from . import prompts, recovery
from .llm import ContextOverflow, LLMError, backoff_delay, server_context, stream_chat
from .route import capacity_fallback_model, DEFAULT_MODEL, RouteError, RouteResolver, fallback_model
from .runs import Run
from .tools import ToolContext, ToolRegistry, ToolResult, loads_args, redact

log = logging.getLogger("blackthorn.agent")

FINALIZE_NOTE = ("Tool use is finished for this turn. Using only the information gathered above, write the final answer "
                 "now. If something could not be done or found, say so plainly.")

LENGTH_CONTINUE_NOTE = ("Your reply was cut off by the model's output token limit. Continue from exactly "
                        "where it stopped, without repeating anything already said. If you were about to call "
                        "tools, call them now and keep working until every item is complete. Keep updates brief.")

NARRATION_NOTE = ("[server] Your last message only described the next step (\"Let me …\") and no tool was "
                  "called, so nothing ran. Call the tool now, through the tool-call mechanism. Do not "
                  "describe the step again: execute it. If the task is already finished, give the final answer "
                  "with what was actually done.")
# How many times a reply that only narrates the next step may be answered with NARRATION_NOTE before the
# run stops. One correction catches a model that forgot the tool call; a second narration is the loop the
# operator reported ("Let me run the listing." again and again), so the run ends with a plain notice.
MAX_NARRATION_ROUNDS = int(__import__("os").environ.get("BLACKTHORN_MAX_NARRATION_ROUNDS", "2") or 2)

CONTINUE_NOTE = ("Your previous reply was cut off by a network error before it finished. Continue exactly from the "
                 "end of that reply: do not repeat any text that was already written, just finish the thought.")

# Server-generated notes. They are appended as user messages because that is what the wire protocol
# needs, but they are NOT user intent: the last *real* user message always outranks them for history
# protection and for the model's sense of what was asked (upstream issue #14665).
GATE_NOTE = ("[server] Some items on your task list are still open. Continue with the next one now, using tools. "
             "Do not repeat a step already marked completed. If you really cannot continue, say exactly what is "
             "blocking you instead of reporting success.")
STRATEGY_NOTE = ("[server] You have now sent the same call with identical arguments more than once and it "
                 "returned the same result. That approach is not working: change it. Use different arguments, a "
                 "different tool, break the step into smaller pieces, or verify the environment first. Do not "
                 "repeat the identical call; if it is genuinely impossible, say exactly what blocks you.")

PLAN_ONLY_NOTE = ("[server] Your reply described what you intend to do but you ran no tool in this turn, so "
                  "nothing was actually done. Execute the work now with tools, one step at a time, and only "
                  "then report the result. Do not present a plan as if it were the outcome.")

EVIDENCE_NOTE = ("[server] Before this answer is sent, check every specific value in it - sizes, counts, versions, "
                 "paths, exit codes - against the tool results below. They are the authoritative record. If a value "
                 "in your answer does not appear in one of them, either re-run the command and quote the new result, "
                 "or say plainly that it is unverified. Do not fill gaps from memory.")

CLAIM_NOTE = ("[server] This turn executed NO tool successfully, yet the reply states that work was done. "
              "The record shows nothing ran. Either perform the work with tools now and report only what the "
              "tool results show, or state plainly that it was not done and why. Never describe an action you "
              "did not perform.")

PLAN_NOTE = ("[server] This is a multi-step task. Before executing it, call todo_list with a short plan of "
             "2-8 concrete, verifiable steps in the order you will do them. Then work the plan one item at a "
             "time and mark an item completed only after its tool result succeeds.")

COMPLETION_EVIDENCE_NOTE = ("[server] The task list says the work is complete, but no successful action tool "
                            "result in this session supports that claim. Mark the unsupported items pending, run "
                            "the missing verification step now, or state plainly which items are unverified. Do "
                            "not report completion from memory or from the plan alone.")

FAILURE_NOTE = ("[server] That step failed. Reassess the plan before trying again: read the error above, update "
                "the affected todo_list item, and use different arguments, a different tool, or a smaller "
                "sub-step. Do not repeat the identical call unchanged; if it cannot work, say exactly why.")

RESUME_NOTE = ("[server] The earliest part of this turn was compacted to fit the model's context window. "
               "Keep working from the tool results above until the user's request is genuinely complete, then "
               "report only what the recorded results show.")
NOTE_PREFIXES = (FINALIZE_NOTE[:40], LENGTH_CONTINUE_NOTE[:40], CONTINUE_NOTE[:40], GATE_NOTE[:40], RESUME_NOTE[:40],
                 NARRATION_NOTE[:40],
                 STRATEGY_NOTE[:40], PLAN_ONLY_NOTE[:40], CLAIM_NOTE[:40], EVIDENCE_NOTE[:40], PLAN_NOTE[:40],
                 COMPLETION_EVIDENCE_NOTE[:40], FAILURE_NOTE[:40],
                 prompts.COMPACT_HEADER[:40])
GATE_STEPS = 6                      # extra steps a run may spend on the completion gate
# Strikes: an identical *completed* call repeated this many times is a genuine stall. Infrastructure
# failures never produce a strike (they are retried), so this can be higher than the old value of 3
# without letting a real loop run longer.
MAX_STRIKES = int(__import__("os").environ.get("BLACKTHORN_MAX_STRIKES", "3") or 3)
# How many times one model step may wait out a provider throttle before the run-level supervisor
# takes over (which persists and resumes instead of failing the task).
RATE_LIMIT_ATTEMPTS = int(__import__("os").environ.get("BLACKTHORN_RATE_LIMIT_ATTEMPTS", "6") or 6)
# A 429 "no provider available" is a full pool, not our rate being exceeded. It is worth two
# quick retries (it can clear in a second) and then one visible switch, not six exponential
# backoffs inside six resumed runs — that path turned a two-word answer into 109 seconds.
CAPACITY_ATTEMPTS = int(__import__("os").environ.get("BLACKTHORN_CAPACITY_ATTEMPTS", "3") or 3)
CAPACITY_WAIT_S = float(__import__("os").environ.get("BLACKTHORN_CAPACITY_WAIT_S", "1.0") or 1.0)
# How many times a *run* may be resumed after a transient fault (throttle, dropped stream, provider
# blip) instead of ending the task. Each resume continues from the exact message state.
# 0 disables run-level resumption (the in-step retries remain); the default keeps a task alive
# across provider throttles and dropped connections.
RUN_RESUME_ATTEMPTS = int(__import__("os").environ.get("BLACKTHORN_RESUME_ATTEMPTS", "3") or 3)
# A resume waits at most this long. The run-level supervisor exists to survive a blip, not to sit
# in a two-minute backoff ladder: after a few seconds the healthier move is a different model.
RUN_RESUME_MAX_WAIT_S = float(__import__("os").environ.get("BLACKTHORN_RESUME_MAX_WAIT_S", "10") or 10)
# How many times one run may move to a different model rather than end. A provider that refuses
# this deployment - an empty wallet, a refused address, a withdrawn model id - is not the task's
# fault, and this deployment lists several models that do work.
MODEL_FAILOVERS = int(__import__("os").environ.get("BLACKTHORN_MODEL_FAILOVERS", "2") or 2)
# A model that just refused a request is skipped by later failovers for this long, so a run does
# not bounce back onto the model that cannot answer.
UNHEALTHY_TTL_S = float(__import__("os").environ.get("BLACKTHORN_MODEL_UNHEALTHY_TTL_S", "600") or 600)
_UNHEALTHY: Dict[str, float] = {}
# Codes that mean "this model will not serve this deployment", as opposed to "the network blipped".
FAILOVER_CODES = {"model_billing", "model_auth", "model_unavailable", "model_ip_blocked"}
MAX_RECOVERY_ROUNDS = int(__import__("os").environ.get("BLACKTHORN_MAX_RECOVERY_ROUNDS", "3") or 3)
# How many times a stalled loop may be answered with "change your approach" before the run falls
# back to a final answer. One round was not enough: a model that was mid-task when it hit the nudge
# answered with its half-finished summary, which the owner read as "the agent cut out and stopped".
# Three rounds keep the task going through a bad patch, while an unchanged call sequence still ends
# - the limit exists so a loop cannot run for ever, not to end work that is merely difficult.
MAX_STRATEGY_ROUNDS = int(__import__("os").environ.get("BLACKTHORN_MAX_STRATEGY_ROUNDS", "3") or 3)
# How many times the *same result* may come back before the run treats it as a stall. Counted
# across differently-worded calls, because the duplicate guard only sees identical arguments
# (``go build ... | head -40`` and ``... | head -60`` are the same failed build).
SAME_RESULT_LIMIT = int(__import__("os").environ.get("BLACKTHORN_SAME_RESULT_LIMIT", "3") or 3)
# Total attempts (including the first) for a tool call that fails for infrastructure reasons.
COMPUTER_MAX_ATTEMPTS = int(__import__("os").environ.get("BLACKTHORN_TOOL_ATTEMPTS", "3") or 3)


class ThinkFilter:
    """Split streamed content into visible text and ``<think>…</think>`` text without ever swallowing normal text.

    Only a trailing fragment that could still become a tag is held back, and only until the next chunk decides it.
    """

    OPEN, CLOSE = "<think>", "</think>"

    def __init__(self) -> None:
        self.buf = ""
        self.inside = False

    @staticmethod
    def _partial(buf: str, tag: str) -> int:
        for n in range(min(len(tag) - 1, len(buf)), 0, -1):
            if tag.startswith(buf[-n:]):
                return n
        return 0

    def feed(self, chunk: str) -> Tuple[str, str]:
        self.buf += chunk
        visible: List[str] = []
        hidden: List[str] = []
        while True:
            tag = self.CLOSE if self.inside else self.OPEN
            i = self.buf.find(tag)
            if i >= 0:
                (hidden if self.inside else visible).append(self.buf[:i])
                self.buf = self.buf[i + len(tag):]
                self.inside = not self.inside
                continue
            keep = self._partial(self.buf, tag)
            cut = len(self.buf) - keep
            (hidden if self.inside else visible).append(self.buf[:cut])
            self.buf = self.buf[cut:]
            break
        return "".join(visible), "".join(hidden)

    def flush(self) -> Tuple[str, str]:
        rest, self.buf = self.buf, ""
        return ("", rest) if self.inside else (rest, "")


@dataclass
class Deps:
    settings: Any
    store: Any
    resolver: RouteResolver
    registry: ToolRegistry
    http: httpx.AsyncClient
    tavily: Any
    computer: Any
    activity: Any = None   # run_started() / run_touched() / run_finished(): keeps the computer's idle clock honest
    lab: Any = None        # on-demand malware execution lab (separate microVM)


@dataclass
class StepResult:
    text: str = ""
    calls: List[Dict[str, str]] = field(default_factory=list)
    finish: Optional[str] = None


class RunFailure(Exception):
    def __init__(self, code: str, message: str, retryable: bool = False):
        super().__init__(message)
        self.code, self.message, self.retryable = code, message, retryable


class AgentRun:
    def __init__(self, run: Run, deps: Deps, *, system: str, history: List[Dict[str, str]], user_message: str,
                 model: str = "", flush_interval: float = 1.5, turns: Optional[List[Dict[str, Any]]] = None,
                 board: Any = None, previous_attempt: Optional[Dict[str, Any]] = None, resume_hint: str = ""):
        self.run, self.deps = run, deps
        self.system, self.history, self.user_message = system, history, user_message
        # Rich history: every stored turn with its finish status and the ledger of what its tools really
        # did. Falls back to the plain role/content history for callers that do not pass it.
        self.turns: List[Dict[str, Any]] = list(turns) if turns is not None else [
            {"role": m.get("role"), "content": m.get("content") or "", "status": "", "ledger": []} for m in (history or [])]
        self.board = board                                  # persistent task list (TaskBoard)
        self.previous_attempt = previous_attempt            # ledger of a discarded regenerate attempt
        self.resume_hint = resume_hint
        self.model = model
        # The model this conversation asked for. Switching the session's model mid-run must never
        # silently swap the model; the one exception is the explicit stalled-primary fallback below,
        # which emits a visible notice before it changes this field.
        self.requested_model = model
        self._fallback_used = False
        self._capacity_fallback_used = False
        self._failovers = 0
        self._dead_models: set = set()
        self.parts: List[Dict[str, Any]] = []
        self.ledger: List[Dict[str, Any]] = []              # what ran in THIS turn, in completion order
        self._epoch = 0                                     # bumped by a successful write
        # A re-run after a real change is legitimate (edit, then re-run the tests), but the same call
        # must not be repeatable for ever: the lifetime cap stops a loop that keeps re-running one
        # command and calling each attempt "new work".
        self._repeat_total_cap = max(4, int(deps.settings.max_repeat_calls) * 4)
        self._nudges = 0
        self._exec_nudges = 0            # plan-only / unevidenced-claim corrections (bounded)
        self._plan_nudged = False        # one request for a structured plan on a complex first step
        self._completion_nudges = 0      # completion claims that no successful action supports
        self._failure_notes = 0          # failed tool batches that asked for a changed plan
        self._evidence_rounds = 0        # one figure-check pass before a numeric answer is sent
        self._evidence_parts: List[str] = []   # every successful tool output of this run
        self.strategy_rounds = 0         # times the loop was broken by forcing a strategy change
        self._stalled_signature = ""     # the call that keeps returning the same result
        self._stalled_key: tuple = ()
        self._repeat_announced: set = set()   # stalled steps already reported to the user
        self._last_output: Dict[str, str] = {}   # signature -> last successful output (progress detector)
        # Stall detection that does not depend on the arguments being identical: a reworded call
        # is still a loop when the world keeps answering the same thing.
        self._output_repeats: Dict[str, int] = {}   # (tool, output hash) -> times seen this epoch
        self._output_epoch: Dict[str, int] = {}     # (tool, output hash) -> epoch it was last seen in
        self._stall_announced: set = set()          # output stalls already reported
        self._same_result_hits = 0                  # times a repeated result ended a stalled approach
        self._same_result_rounds = 0                # nudges spent on an unchanging result
        # The transcript that prompted this: five different curl/grep calls, all successful, all
        # answering exactly as they had one round earlier, in the same order, five times over.
        # No single call repeated *identically* (each URL differed by a path segment), so the
        # duplicate guard never fired, and the same-result guard ignored successes on purpose.
        # The machine did nothing for minutes while the model narrated "Good!" at each 404.
        # A repeating *cycle* of calls with no write between them is the shape that was missed.
        self._recent_sigs: List[Tuple[int, str]] = []   # (epoch, signature) of completed calls
        self._cycle_announced: set = set()              # cycles already reported
        self._cycle_rounds = 0                          # times a detected cycle was given another go
        self._ctx_retries = 0            # bounded retries when a request will not fit the window
        self._server_ctx = 0             # context window the runtime actually reports, not what we assume
        self._ctx_probed = False
        self._resume_messages: Optional[List[Dict[str, Any]]] = None
        self._elapsed_before_resume = 0.0
        self._state_cache = ""
        self._messages: List[Dict[str, Any]] = []
        self.tool_calls_total = 0
        self.strikes = 0
        self.malformed = 0
        self.seen: Dict[Tuple[str, str, int], int] = {}
        self.seen_total: Dict[Tuple[str, str], int] = {}   # lifetime cap per (tool, args), all epochs
        # The last completed result of each (tool, args): what an identical repeat is answered with.
        # Re-running a call whose result is already known executes nothing new, so the repeat is
        # answered from this record instead of being reported to the model as a failed step.
        self._recorded: Dict[Tuple[str, str], Dict[str, Any]] = {}
        # Infrastructure recovery bookkeeping (see blackthorn/recovery.py). Calls that failed because
        # the provider VM expired are retried with backoff and never count as model repetition.
        self.infra_failures = 0
        self.recovery_rounds = 0
        self.last_infra_error = ""
        self.seen_infra: Dict[str, int] = {}
        self._last_infra_signature: str = ""
        self._infra_healed = False
        self.steps = 0
        self.usage = {"prompt": 0, "completion": 0}
        self.finish_reason: Optional[str] = None
        self.first_token_ms: Optional[int] = None
        self.timings_ms = {"lease": 0, "route": 0, "model": 0, "tools": 0, "final_save": 0}
        self._t0 = time.monotonic()
        self._flush_interval = flush_interval
        self._last_flush = 0.0
        self._flush_task: Optional[asyncio.Task] = None
        self._produced = False
        self._history_len = 0
        self._last_step_text = ""
        self._narration_rounds = 0        # replies this run that only announced the next step
        self._last_bare_text = ""         # the previous reply that called no tool (loop detection)
        self._recoveries = 0
        s = deps.settings
        self._budget = prompts.prompt_budget(s.context_tokens, s.completion_reserve_tokens)
        self._schemas = deps.registry.schemas()
        # Remote malware tools are optional, not 2 extra schemas on every normal
        # conversation. Keeping them off unrelated turns saves prefill and prevents
        # history compaction from evicting the user's original task instruction.
        import re
        context = self.user_message + " " + (board.goal if board is not None and board.is_open() else "")
        if self.user_message.strip().lower() in ("continue", "yes", "go on", "do it"):
            context += " " + " ".join(str(t.get("content") or "")[:500] for t in self.turns[-4:] if t.get("role") == "user")
        self._remote_analysis = bool(re.search(r"malware|ransomware|sample|detonat|sandbox|virus|malicious", context, re.I))
        # An explicitly requested public upload/report has a known short workflow:
        # omit unrelated catalog, browser and shell schemas for this turn. That
        # saves ~1k prefill tokens of prefill per step, while
        # keeping the general research/computer toolbox on broader tasks.
        specific_remote = self._remote_analysis and bool(re.search(
            r"(submit|upload|report|lookup|public remote analysis).{0,120}(malware|analyzer)|"
            r"(malware|analyzer).{0,120}(submit|upload|report|lookup)", context, re.I))
        if specific_remote:
            allowed = {"malware_analyzer_submit", "malware_analyzer_report", "sample_triage",
                       "list_files", "read_file", "write_file", "share_file", "web_search", "todo_list",
                       "skill_search", "skill_load", "skill_read", "tool_search", "cyber_run",
                       "cyber_preflight", "lab_open", "lab_status", "lab_detonate", "lab_exec",
                       "lab_os", "lab_close", "lab_file"}
            self._active_schemas = [schema for schema in self._schemas if schema["function"]["name"] in allowed]
        elif self._remote_analysis:
            self._active_schemas = self._schemas
        else:
            # Qwen's template expands every function description into the prompt on EVERY
            # model step. Keep the nine core research/computer/task tools available, and load
            # specialised schemas only when the current task (or its recent context) needs them.
            # Full schemas remain in the registry: no tool or capability is uninstalled.
            # On the live dual-T4 Qwen, model prefill dominates a computer turn.
            # Offer the five computer primitives first; disclose unrelated schemas
            # only when the task calls for them (or a prior ledger used them).
            # Core tools are always offered: the computer primitives, web research and the
            # task list. Losing web_search/todo_list on a plain computer turn made the agent
            # unable to plan multi-step work or look anything up without a lucky keyword.
            # Capability discovery and the lab are ALWAYS offered. Keyword gating here was
            # the reason the agent could not decide for itself that a task needed a skill or
            # a tool: when the words "skill"/"catalog"/"malware" were absent it never saw the
            # discovery tools at all. Disclosure stays on-demand (search -> load -> run), so
            # the schemas are small while the capability itself is always reachable.
            core = {"run_command", "list_files", "read_file", "write_file", "share_file", "job_status",
                    "web_search", "todo_list", "skill_search", "skill_load", "skill_read",
                    "tool_search", "cyber_run", "cyber_preflight", "sample_triage",
                    "lab_open", "lab_status", "lab_detonate", "lab_exec", "lab_os", "lab_close",
                    "lab_file"}
            context_lower = (context + " " + " ".join(str(t.get("content") or "")[:300]
                            for t in self.turns[-4:] if t.get("role") == "user")).lower()
            def mentions(*words: str) -> bool:
                return any(word in context_lower for word in words)
            if mentions("search", "research", "latest", "current", "news", "source", "web", "internet"):
                core.add("web_search")
            if mentions("url", "http", "fetch", "page"):
                core.add("fetch_url")
            if mentions("computer info", "computer status", "system specs", "hardware"):
                core.add("computer_info")
            if mentions("plan", "multi-step", "long task", "todo", "project"):
                core.add("todo_list")
            if mentions("optional tool", "catalog", "skill", "browser", "browse", "sample"):
                core.add("optional_tool")
            if mentions("remember", "memory", "recall", "previous", "earlier", "history", "session", "past chat"):
                core.update(("remember", "session_search"))
            if mentions("skill", "playbook", "workflow", "training"):
                core.update(("skill_search", "skill_load", "skill_read"))
            if mentions("catalog", "security tool", "pentest", "nmap", "install", "scan", "tool search",
                        "security", "vulnerability", "recon", "exploit", "osint", "forensic", "malware"):
                core.update(("tool_search", "cyber_preflight"))
            if mentions("pentest", "scan", "security", "nmap", "nuclei", "sqlmap", "exploit", "recon",
                        "vulnerability", "osint", "forensic"):
                core.add("cyber_run")
            if mentions("browse", "browser", "web page", "website", "javascript", "screenshot", "login", "web app"):
                core.add("browse")
            if mentions("triage", "suspicious file", "sample"):
                core.add("sample_triage")
            # A continued task can still call any specialised tool that actually ran earlier.
            core.update(entry.get("n") for turn in self.turns[-8:]
                        for entry in (turn.get("ledger") or []) if isinstance(entry, dict))
            self._active_schemas = [schema for schema in self._schemas
                                    if schema["function"]["name"] in core]
        self._schema_cost = prompts.schema_tokens(self._active_schemas)

    # ------------------------------------------------------------------ helpers
    def text(self) -> str:
        texts = [p for p in self.parts if p["type"] == "text" and p["text"]]
        # Execution updates ("Let me list the files.") are the model's narration of a step, not its
        # answer: they are left out of the stored answer whenever a real answer was written.
        answers = [p for p in texts if p.get("role") != "update"]
        return "\n\n".join(p["text"] for p in (answers or texts))

    def _elapsed_ms(self) -> int:
        return int((time.monotonic() - self._t0) * 1000)

    def _check(self) -> None:
        if self.run.cancel_event.is_set():
            raise asyncio.CancelledError()
        if time.monotonic() - self._t0 > self.deps.settings.run_timeout_s:
            raise RunFailure("run_timeout", f"The run exceeded its {int(self.deps.settings.run_timeout_s)}s limit and was stopped.")

    def _emit_text(self, text: str) -> None:
        if not text:
            return
        if self.first_token_ms is None:
            self.first_token_ms = self._elapsed_ms()
        if self.parts and self.parts[-1]["type"] == "text" and self.parts[-1].get("role") != "update":
            self.parts[-1]["text"] += text
        else:
            self.parts.append({"type": "text", "text": text})
        self._produced = True
        self.run.emit("text.delta", text=text)
        self._maybe_flush()

    def _mark_text_update(self) -> None:
        """Classify the text just streamed as an execution update, not as the answer.

        The model writes "Let me list the files." and then calls the tool. The words were already
        displayed as they arrived, so the step is labelled once it is known to have continued with a
        tool call: the UI shows it as a progress note apart from the answer, and it is left out of
        the stored answer text. Reasoning is never streamed at all; only this narration is.
        """
        for part in reversed(self.parts):
            if part["type"] == "text":
                part["role"] = "update"
                break
        self.run.emit("text.role", role="update")

    def _meta(self, status: str, error: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        meta: Dict[str, Any] = {"model": self.model, "duration_ms": self._elapsed_ms(), "first_token_ms": self.first_token_ms,
                                "steps": self.steps, "tool_calls": self.tool_calls_total, "finish_reason": self.finish_reason,
                                "usage": dict(self.usage), "status": status, "timings_ms": dict(self.timings_ms)}
        if error:
            meta["error"] = error
        return meta

    async def _persist(self, status: str, error: Optional[Dict[str, Any]] = None) -> None:
        await self.deps.store.update_assistant(
            self.run.assistant_uid, text=self.text(), parts=self.parts, status=status, meta=self._meta(status, error),
            tokens=self.usage["completion"] or None, ledger=list(self.ledger))

    async def _flush_now(self) -> None:
        """Force a save (used after each tool batch so a restart resumes from real results)."""
        try:
            if self._flush_task and not self._flush_task.done():
                await asyncio.shield(self._flush_task)
            else:
                await self._safe_flush()
        except Exception as exc:  # noqa: BLE001
            log.warning("tool-batch save failed: %s", exc)

    # ------------------------------------------------------------------ memory / task state
    def _prior_steps(self, limit: int = 8) -> List[Dict[str, Any]]:
        """The most recent ledger entries from earlier turns of this session.

        Kept in the state layer so "what is already done" survives even when the turn that did it has
        been compacted out of the history tail.
        """
        out: List[Dict[str, Any]] = []
        for turn in reversed(self.turns):
            for entry in reversed(turn.get("ledger") or []):
                if not isinstance(entry, dict):
                    continue
                out.append(entry)
                if len(out) >= limit:
                    return list(reversed(out))
        return list(reversed(out))

    def _state_block(self) -> str:
        """Ephemeral machine-generated state layer, injected per API call (Hermes does the same)."""
        todos = self.board.read() if self.board is not None else []
        return prompts.task_state_block(goal=self.user_message,
                                        task_goal=self.board.goal if self.board is not None and self.board.is_open() else "",
                                        todos=todos, ledger=self.ledger,
                                        prior_steps=self._prior_steps(),
                                        previous_attempt=self.previous_attempt, resume_hint=self.resume_hint)

    def _system_content(self) -> str:
        block = self._state_block()
        return f"{self.system}\n\n{block}" if block else self.system

    def _sync_state(self) -> None:
        """Refresh the injected state in place; unchanged state leaves the prompt prefix untouched."""
        if not self._messages:
            return
        content = self._system_content()
        if content != self._state_cache:
            self._state_cache = content
            self._messages[0] = {"role": "system", "content": content}

    def _force_compact(self) -> None:
        """The server rejected a prompt our estimator thought fitted: shrink it for real.

        Two passes — whole tool groups / whole turns at half the current estimate, then (because the
        estimator is the thing that was wrong) literally drop the oldest half of the unprotected
        messages. The system prompt and the user's real request always survive.
        """
        cpt = self.deps.settings.chars_per_token
        msgs = self._messages
        if len(msgs) < 3:
            return
        protect = sorted(self._protected_indices())
        prompts.shrink_tool_messages(msgs, int(prompts.estimate_messages(msgs, cpt) * 0.5), cpt, protect=protect)
        removable = [i for i in range(1, len(msgs)) if i not in set(self._protected_indices())]
        if removable:
            for i in sorted(removable[:max(1, len(removable) // 2)], reverse=True):
                msgs.pop(i)
        prompts._sanitize_pairs(msgs)

    def _protected_indices(self) -> List[int]:
        """Indices compaction must never drop: the system prompt and the user's real request(s)."""
        out = {0}
        # Preserve the session-opening request, not just the newest turn. Hermes keeps a
        # protected head; otherwise a long-running follow-up can forget the original goal.
        opening = next((prompts.one_line(t.get("content") or "", 500)
                        for t in self.turns if t.get("role") == "user" and str(t.get("content") or "").strip()), "")
        if opening:
            out.update(i for i, msg in enumerate(self._messages[1:], 1)
                       if msg.get("role") == "user" and msg.get("content") == opening)
        for i in range(len(self._messages) - 1, 0, -1):
            msg = self._messages[i]
            if msg.get("role") != "user":
                continue
            content = (msg.get("content") or "").strip()
            if any(content.startswith(p) for p in NOTE_PREFIXES if p):
                continue                                    # a server note is expendable
            out.add(i)
            break
        return sorted(out)

    def _emit_unfinished(self, status: str) -> None:
        """Tell the user (and the next turn) when the plan did not finish. Never silent."""
        if self.board is None or status not in ("stop", "length"):
            return
        pending = self.board.pending()
        if not pending:
            return
        listing = "; ".join(f"{i['id']}: {prompts.one_line(i.get('content') or '', 60)}" for i in pending[:4])
        self.run.emit("notice", level="warn",
                      text=f"This response ended with {len(pending)} unfinished task(s): {listing}. "
                           "Ask me to continue and I will resume from here.")

    def _continuation_note(self) -> Optional[str]:
        """Ask the model to keep going while its own task list still has open items."""
        s = self.deps.settings
        if self.board is None or self._nudges >= int(getattr(s, "max_completion_nudges", 3)):
            return None
        if self.tool_calls_total >= s.max_tool_calls or self.strikes >= MAX_STRIKES:
            return None
        pending = self.board.pending()
        if not pending:
            return None
        self._nudges += 1
        listing = "\n".join(f"- {i['id']}: {prompts.one_line(i.get('content') or '', 90)} [{i.get('status')}]"
                            for i in pending[:8])
        return f"{GATE_NOTE}\nStill open:\n{listing}\nUpdate the list with todo_list as each one finishes."

    # ------------------------------------------------------------------ execution gates
    PLAN_LANGUAGE = re.compile(
        r"(\bi will (?:now )?(?:start|begin|create|write|install|run|set up|build|check|open|download)\b"
        r"|\blet me (?:start|begin|first|now)\b"
        r"|\bhere(?:'s| is) (?:the|my) plan\b"
        r"|^\s*(?:step\s*1|1\.)\s+\w+.*\n\s*(?:step\s*2|2\.))", re.I | re.M)
    CLAIM_LANGUAGE = re.compile(
        r"\b(i (?:have )?(?:successfully )?(?:installed|created|written|built|deployed|ran|executed|tested|"
        r"cloned|downloaded|configured|set up|completed|finished the|verified))\b", re.I)

    ACTION_LANGUAGE = re.compile(
        r"\b(?:create|build|write|edit|install|deploy|run|execute|test|fix|debug|investigate|configure|"
        r"set up|download|clone|scan|analy[sz]e|research|compare|migrate|implement|add|remove|delete|"
        r"check|verify|find|list|read|open|upload|publish|commit|push|merge|restart|start|stop)\b", re.I)

    def _is_action_request(self) -> bool:
        """Whether the request asks for work, rather than a question or ordinary conversation."""
        text = (self.user_message or "").strip()
        if len(text) < 24:
            return False
        actions = self.ACTION_LANGUAGE.findall(text)
        if not actions:
            return False
        # "What is X?" / "Why does X..." are questions even if they contain an action word.
        question_only = text.endswith("?") and len(actions) == 1 and not re.search(
            r"\b(?:please|then|and|after|before|using|with)\b", text, re.I)
        return not question_only

    NARRATION_RE = re.compile(
        r"^(?:ok(?:ay)?|alright|now|next|then|first|second|finally|let me|let's|i'll|i will|i am going to|i'm going to|"
        r"going to)\b", re.I)

    def _is_narration(self, text: str) -> bool:
        """A short reply that announces a step ("Let me run the listing.") while work is still open.

        It is narration, not an answer: nothing ran in this step, and the task has open items or no
        action result yet. A reply written after the work is done is a final answer, whatever it starts with.
        """
        text = (text or "").strip()
        if not text or len(text) > 400 or not self.NARRATION_RE.match(text):
            return False
        if self.board is not None and self.board.pending():
            return True
        return self._action_evidence() == 0 and self._is_action_request()

    def _normalized(self, text: str) -> str:
        return " ".join((text or "").lower().split())

    def _needs_plan(self) -> bool:
        """A long request with several actions benefits from an explicit, verifiable plan."""
        if self.board is not None and self.board.items:
            return False
        text = (self.user_message or "").strip()
        actions = self.ACTION_LANGUAGE.findall(text)
        multi = (len(text) >= 120 and len(set(a.lower() for a in actions)) >= 2) or bool(
            re.search(r"\b(?:plan|step[- ]by[- ]step|multi[- ]step|roadmap|then|after that)\b", text, re.I))
        return multi and len(actions) >= 2

    def _action_evidence(self) -> int:
        """Successful calls that actually produced observable output, excluding plan bookkeeping."""
        state_only = {"todo_list", "skill_load", "skill_read", "skill_search", "tool_search"}
        entries = list(self.ledger) + list(self._prior_steps())
        return sum(1 for entry in entries if isinstance(entry, dict) and entry.get("ok")
                   and str(entry.get("n") or "") not in state_only
                   and bool(str(entry.get("o") or "").strip()))

    def _completion_note(self) -> Optional[str]:
        """Do not let a plan marked complete stand without an action result behind it.

        This is deliberately narrower than the plan gate: a task with no tools at all (a pure
        question) is never forced to run one, and an item can still be completed after a real
        read/exec result. It catches the specific failure where the model marks its own plan done
        and writes a completion message without ever executing the steps.
        """
        if self._completion_nudges >= 2 or not self._is_action_request():
            return None
        if self._action_evidence() > 0:
            return None
        if self.board is not None and self.board.pending():
            return None                    # the continuation gate already handles open items
        if self.board is not None and self.board.items and not self.board.pending():
            pass                           # a declared plan marked complete still needs evidence
        elif self.board is None or not self.board.items:
            # No plan was declared. A short "Done." after an action request is exactly the
            # fabricated-completion case this gate exists to catch.
            if self.tool_calls_total > 0:
                return None
        self._completion_nudges += 1
        self.run.emit("notice", level="warn",
                      text="The plan was marked complete without a successful action result; asking for the "
                           "missing verification instead of accepting the claim.")
        return COMPLETION_EVIDENCE_NOTE

    def _execution_note(self, result: StepResult) -> Optional[str]:
        """Catch a reply that describes work instead of doing it, or claims work that never ran.

        Two failures the operator reported directly: the agent "lists what it intends to do without
        executing anything", and it "claims to have completed actions it has not performed". Both are
        detectable from this turn's own record - zero successful tool calls - so the correction costs
        nothing on a normal answer and one extra model call only when the failure already happened.
        """
        if self._exec_nudges >= 1:
            return None
        text = (result.text or "").strip()
        if len(text) < 40 or len(self.user_message.strip()) < 24:
            return None                      # a short conversational answer is not a task turn
        executed = sum(1 for entry in self.ledger if entry.get("ok"))
        if executed:
            return None                      # real work happened: trust the ledger, not prose
        if self.PLAN_LANGUAGE.search(text):
            self._exec_nudges += 1
            self.run.emit("notice", level="info",
                          text="The reply was a plan with no execution; asking the agent to do the work now.")
            return PLAN_ONLY_NOTE
        if self.CLAIM_LANGUAGE.search(text):
            self._exec_nudges += 1
            self.run.emit("notice", level="warn",
                          text="The reply claimed work that no tool actually performed; asking for the real result.")
            return CLAIM_NOTE
        return None

    NUMBER = re.compile(r"\b\d[\d,.]{1,}\b")
    # Claims that can be checked mechanically against this run's own tool output.
    VERSION_CLAIM = re.compile(r"\b\d+\.\d+(?:\.\d+)*(?:[-~+][A-Za-z0-9._-]+)?\b")
    UNIT_CLAIM = re.compile(r"\b\d[\d,]*(?:\.\d+)?\s?(?:bytes|byte|KB|MB|GB|MiB|GiB|kB|files|lines|entries|"
                            r"seconds|packages|ports)\b")
    DISTRO_CLAIM = re.compile(r"\b(Ubuntu|Debian|Alpine|Fedora|CentOS|RHEL|Rocky|AlmaLinux|Arch|openSUSE|"
                              r"SUSE|Kali|Windows|macOS)\b")

    def _unsupported_claims(self, text: str) -> List[str]:
        """Values in the answer that appear nowhere in this run's tool output or the request.

        A prompt-only check was not enough: a live lab run was told to verify its figures, was
        shown the exact tool output, and still reported "Debian 13 ... kernel 6.19.9-602.fc43"
        for a VM that is Ubuntu 24.04.4 with kernel 5.10.239 (confirmed directly on the
        provider). Anything a tool actually printed is accepted; anything it did not is named.
        """
        haystack = (" ".join(self._evidence_parts) + " " + self.user_message).lower().replace(",", "")
        if not haystack.strip():
            return []
        found: List[str] = []
        seen = set()
        for pattern in (self.VERSION_CLAIM, self.DISTRO_CLAIM):
            for match in pattern.finditer(text or ""):
                claim = match.group(0)
                probe = claim.lower().replace(",", "").strip()
                if probe in seen or not probe:
                    continue
                seen.add(probe)
                if probe not in haystack:
                    found.append(claim)
        # A measured quantity ("151 lines", "4.73 GiB") is verified by its number: the tool may
        # have printed "151 data/iris.csv" or "4.7G", and the unit in the prose is the model's
        # wording, not a separate claim. Only a number the tools never produced is unsupported.
        for match in self.UNIT_CLAIM.finditer(text or ""):
            claim = match.group(0)
            number = re.match(r"[\d,]+(?:\.\d+)?", claim)
            if not number:
                continue
            probe = number.group(0).replace(",", "")
            if not probe or probe in seen:
                continue
            seen.add(probe)
            if probe not in haystack.replace(",", ""):
                found.append(claim)
        return found[:12]

    def _evidence_trailer(self, claims: List[str]) -> str:
        listing = ", ".join(claims[:8])
        return ("\n\n_Not verified against this run's tool output: " + listing +
                ". Treat accordingly before relying on those figures._")

    def _evidence_digest(self) -> str:
        """The run's own record, quoted back before the answer is accepted.

        A 27B model reported file sizes and a top-five list that did not match the report.txt it had
        just written - it filled the gaps from memory. Nothing in the architecture caught it, because
        the earlier gates only look for *work that never happened*; this one looks at work that did
        happen but was described wrongly. The digest is free (the outputs are already in the ledger)
        and the correction runs once, only for a run that actually produced numbers.
        """
        lines = []
        for entry in self.ledger[-6:]:
            out = str(entry.get("o") or "").replace("\r", "")
            if not out:
                continue
            tool = entry.get("n")
            args = str(entry.get("a") or "").replace("\n", " ")[:120]
            lines.append(f"- {tool}({args}) -> {out[:300]}")
        return EVIDENCE_NOTE + ("\nTool results from this run:\n" + "\n".join(lines) if lines else "")

    def _finalize_note(self, stalled: bool = False) -> str:
        note = FINALIZE_NOTE
        recorded = self._recorded.get(self._stalled_key) if (stalled and self._stalled_key) else None
        if recorded is not None:
            # Tool use is ending because the model kept asking for a call that had already
            # answered. Put that answer in front of it one last time, so the final response
            # reports the result rather than the command (a live loop ended with the command
            # itself as the "answer" although six correct results sat in the conversation).
            result = str(recorded.get("content") or "").strip()
            if len(result) > 1500:
                result = result[:1500] + "\n[… clipped to fit …]"
            note += (f"\nThe call you kept repeating, {self._stalled_key[0]} {self._stalled_key[1][:200]}, "
                     f"was not run again. Its last recorded result was:\n{result}\n"
                     "Answer from this result. Do not describe the command in place of its output.")
        pending = self.board.pending() if self.board is not None else []
        if not pending:
            return note
        listing = "\n".join(f"- {i['id']}: {prompts.one_line(i.get('content') or '', 80)}" for i in pending[:8])
        return (note + f"\nThese items are still open: \n{listing}\n"
                "Say plainly which of them are not done and why. Do not imply they were completed.")

    def _maybe_flush(self) -> None:
        now = time.monotonic()
        if now - self._last_flush < self._flush_interval or (self._flush_task and not self._flush_task.done()):
            return
        self._last_flush = now
        self._flush_task = asyncio.get_running_loop().create_task(self._safe_flush())

    async def _safe_flush(self) -> None:
        try:
            await self._persist("streaming")
        except Exception as exc:  # progress saves are best-effort; the final save is what must succeed
            log.warning("progress save failed: %s", exc)

    # ------------------------------------------------------------------ entry point
    def _activity(self, hook: str, *args: Any) -> None:
        fn = getattr(self.deps.activity, hook, None) if self.deps.activity is not None else None
        if fn is not None:
            try:
                fn(*args)
            except Exception:  # bookkeeping must never affect a run
                pass

    # ------------------------------------------------------------------ computer recovery
    @property
    def infra_failures_healed(self) -> bool:
        """True when the most recent infrastructure failure has since been retried successfully."""
        return bool(self._infra_healed and self._last_infra_signature
                    and self._last_infra_signature not in self.seen_infra)

    async def _prepare_recovery(self) -> None:
        """Hooks that must run before retrying a call that never reached the tool logic.

        A stale session usually means the cached route and the credential that built it
        are both suspect, so the resolver cache and the key pool are invalidated here
        before the next attempt negotiates a fresh computer.
        """
        try:
            invalidate = getattr(self.deps.resolver, "invalidate", None)
            if invalidate is not None:
                invalidate()
        except Exception:  # a resolver that cannot be invalidated must not block recovery
            pass
        computer = getattr(self.deps, "computer", None)
        for target in (computer, getattr(computer, "key_pool", None), getattr(self.deps, "key_pool", None)):
            invalidate = getattr(target, "invalidate", None)
            if invalidate is None:
                continue
            try:
                result = invalidate()
                if asyncio.iscoroutine(result):
                    await result
            except Exception:
                continue

    async def _recover_computer(self) -> bool:
        """Reconnect to (or replace) the computer and verify it with a live call.

        Returns True only when the provider actually answered, so the loop never
        claims recovery it has not verified.
        """
        computer = self.deps.computer
        try:
            ensure = getattr(computer, "ensure_ready", None)
            if ensure is not None:
                await ensure()
            probe = await computer.call("/computer/info", method="GET", timeout=90.0)
            return isinstance(probe, dict) and bool(probe)
        except Exception as exc:  # noqa: BLE001 - reported, never raised into the loop
            log.warning("computer recovery attempt failed: %s: %s", type(exc).__name__, str(exc)[:200])
            return False

    def _recovery_note(self, healed: bool) -> str:
        return (
            "[server] The previous stop was caused by an infrastructure failure, not by you repeating work. "
            + ("The computer is verified online again and the GitHub workspace checkpoint has been restored. "
               "Re-issue the call that failed, then continue the remaining steps; do not restart completed work."
               if healed else
               "The computer did not come back within the retry budget. Switch to a strategy that does not need "
               "it for now (use web_search or the saved workspace contents), and record what is blocked.")
            + f" Recovery round {self.recovery_rounds} of {MAX_RECOVERY_ROUNDS}."
        )

    async def _lease_heartbeat(self) -> None:
        """Durable, expiring run lease: shutdown checks other Render workers too."""
        import json
        ticks = 0
        while True:
            await asyncio.sleep(30)
            ticks += 1
            try:
                await self.deps.store.set_setting("bt_run:" + self.run.id, json.dumps({
                    "session_id": self.run.session_id, "expires": time.time() + 120}))
            except Exception as exc:
                log.warning("run lease refresh failed: %s", type(exc).__name__)
            # Provider TTL is an IDLE timer, not a durable disk. While this real
            # agent task is running (including slow model prefill), touch its VM
            # every two minutes; never do this when idle/off to evade the tier.
            if ticks % 4 == 0 and hasattr(self.deps.computer, "keepalive"):
                try:
                    await self.deps.computer.keepalive()
                except Exception as exc:
                    log.warning("active computer keepalive failed: %s", type(exc).__name__)

    # ---------------------------------------------------------------- run supervision
    def _resumable(self, exc: BaseException) -> bool:
        """Is this failure something a resumed run can survive without the user restarting?"""
        code = str(getattr(exc, "code", "") or "")
        if code == "model_capacity":
            # Handled in the step itself (short retries, then a visible switch). Resuming the run
            # over and over is what made it slow; it cannot create a slot either.
            return False
        # ``model_http`` is a provider's own answer (a 4xx/5xx status), not a dropped connection:
        # replaying it six times with exponential backoff is what produced the "paused, not lost"
        # ladder the run could not get out of. Such an answer is either retried by the step itself
        # (5xx) or handled by moving to a model this deployment can run.
        if code == "model_http":
            # A status code the provider itself returned. The step already retried it when the
            # status was a 5xx; resuming the whole run on it is the ladder this round removes.
            return False
        if code in ("model_rate_limited", "model_unreachable", "model_dropped", "model_stalled",
                    "tool_transient", "storage_unavailable"):
            return True
        return bool(getattr(exc, "retryable", False))

    def _healthy(self, key: str) -> bool:
        until = _UNHEALTHY.get(key, 0.0)
        if until and until < time.time():
            _UNHEALTHY.pop(key, None)
            return True
        return not until

    def _mark_unhealthy(self, key: str) -> None:
        if key:
            _UNHEALTHY[key] = time.time() + UNHEALTHY_TTL_S

    def _switch_model(self, reason: str, label: str = "") -> str:
        """Continue this run on a different model instead of ending the task.

        Every model on this deployment is a separate account, wallet and endpoint. When one of them
        will not serve the request - an empty balance, a refused address, a withdrawn model id - the
        answer is the model that does serve it, not a pause the user has to sit through. The move is
        announced once, in one line, and the conversation (tools already run, results already
        gathered) is untouched: the next step is sent to the new model as-is.
        """
        if self._failovers >= MODEL_FAILOVERS:
            return ""
        from .route import model_options
        current = self.requested_model
        self._mark_unhealthy(current)
        for option in model_options():
            if option.key == current or option.key in self._dead_models:
                continue
            if not self._healthy(option.key):
                continue
            if not (option.base_url or "").strip():
                continue                      # listed but unreachable (no endpoint configured)
            if not option.api_key and not getattr(option, "anonymous", False) \
                    and option.provider != "llamacpp":
                continue                      # no credential configured for it
            self._dead_models.add(current)
            self._failovers += 1
            self.requested_model = option.key
            self.deps.resolver.invalidate()
            log.warning("model failover: %s -> %s (%s)", current, option.key, reason)
            self.run.emit("notice", level="info", text=(
                f"{label or current.split('/')[-1]} could not answer this step, so it continues on "
                f"{option.label}. Nothing in the task was lost."))
            return option.key
        return ""

    async def _run_with_recovery(self) -> None:
        """Keep the task alive across provider throttles and dropped connections.

        The loop is the task; a model request is only one step of it. When a step fails for a reason
        that is not the task's fault — HTTP 429, a dropped stream, an edge blip — the run is *resumed*
        from the exact message state it had reached (so no tool is replayed and no result is lost)
        after the delay the provider asked for. It stops only when the task is done, the user cancels,
        or the failure is genuinely unrecoverable (a rejected credential, an unparseable request).
        """
        attempts = 0
        started = time.monotonic()
        while True:
            try:
                await self._loop()
                return
            except asyncio.CancelledError:
                raise
            except (LLMError, RunFailure, RouteError) as exc:
                # Before anything is paused, ask whether another model here can simply answer: a
                # wallet that ran out, a model id that was withdrawn, an address that was refused.
                if isinstance(exc, LLMError) and not self._resumable(exc) \
                        and self._switch_model(str(getattr(exc, "code", "") or "unavailable")):
                    attempts = 0
                    continue
                if not self._resumable(exc) or RUN_RESUME_ATTEMPTS <= 0 or attempts >= RUN_RESUME_ATTEMPTS:
                    raise
                if self._messages is None:
                    raise
                elapsed = time.monotonic() - started + self._elapsed_before_resume
                if elapsed >= self.deps.settings.run_timeout_s:
                    raise
                attempts += 1
                self._elapsed_before_resume = elapsed
                code = str(getattr(exc, "code", "") or "transient")
                delay = min(RUN_RESUME_MAX_WAIT_S, backoff_delay(attempts, getattr(exc, "retry_after", None)))
                # The checkpoint is the conversation itself: it is preserved in memory and in D1, so a
                # restart of this process can resume the task as well (see ``recover_interrupted``).
                self._resume_messages = self._messages
                self.run.emit("internal.checkpoint", attempts=attempts, code=code,
                              messages=len(self._messages), delay_s=round(delay, 1))
                self.run.emit("notice", level="info", text=(
                    "The task is paused, not lost: " +
                    ("the provider is throttling requests" if code == "model_rate_limited"
                     else "the model connection dropped") +
                    f". Resuming automatically in {delay:.0f}s (attempt {attempts} of {RUN_RESUME_ATTEMPTS})."
                ))
                try:
                    await self.deps.store.set_setting("bt_resume:" + self.run.session_id, json.dumps({
                        "run_id": self.run.id, "assistant_id": self.run.assistant_id,
                        "attempts": attempts, "code": code, "at": time.time(),
                        "expires": time.time() + 3600,
                        "model": self.model,
                    }))
                except Exception:  # noqa: BLE001 - a bookkeeping write must not end the task
                    pass
                await asyncio.sleep(delay)
                if attempts == 1:
                    self.deps.resolver.invalidate()
                self._check()

    async def execute(self) -> None:
        status, error = "stop", None
        self._activity("run_started")
        lease = asyncio.create_task(self._lease_heartbeat())
        # Immediate UI feedback: do not wait for the model connect / prefill before the user sees activity.
        self.run.emit("thinking", state="start")
        self._early_thinking = True
        try:
            import json
            # Before any tool executes, D1 must hold a cross-worker shutdown lease.
            lease_started = time.monotonic()
            await self.deps.store.set_setting("bt_run:" + self.run.id, json.dumps({
                "session_id": self.run.session_id, "expires": time.time() + 120}))
            self.timings_ms["lease"] += int((time.monotonic() - lease_started) * 1000)
            await self._run_with_recovery()
            status = "length" if self.finish_reason == "length" else "stop"
        except asyncio.CancelledError:
            # The process going down is not the user changing their mind: an interrupted task is
            # continued by the next start (see blackthorn/resume.py), a cancelled one is not.
            cancelling = self.run.cancel_event.is_set() and not getattr(self.run, "closing", False)
            status = "cancelled" if cancelling else "interrupted"
        except RunFailure as exc:
            status, error = "error", {"code": exc.code, "message": exc.message, "retryable": exc.retryable}
        except RouteError as exc:
            status, error = "error", {"code": exc.code, "message": exc.message, "retryable": exc.code == "gpu_booting"}
        except LLMError as exc:
            status, error = "error", {"code": exc.code, "message": exc.message, "retryable": exc.retryable}
        except Exception as exc:  # noqa: BLE001 - a run must always end cleanly
            log.exception("agent run crashed")
            status, error = "error", {"code": "internal", "message": f"{type(exc).__name__}: {str(exc)[:240]}", "retryable": True}
        finally:
            lease.cancel()
            try:
                await lease
            except asyncio.CancelledError:
                pass
            try:
                if hasattr(self.deps.store, "delete_setting"):
                    await self.deps.store.delete_setting("bt_run:" + self.run.id)
                else:
                    await self.deps.store.set_setting("bt_run:" + self.run.id, "")
            except Exception:
                pass   # an expiring lease is safer than a premature shutdown
            for part in self.parts:
                if part["type"] == "tool" and part.get("status") == "running":
                    part["status"] = "cancelled" if status in ("cancelled", "interrupted") else "error"
            if error:
                self.run.emit("error", **error)
            if status == "length":
                self.run.emit("notice", level="warn", text="The answer was cut off by the model's context/token limit.")
            # Honest close-out: an unfinished plan is reported as unfinished, not as success.
            self._emit_unfinished(status)
            saved = True
            final_started = time.monotonic()
            try:
                if self._flush_task and not self._flush_task.done():
                    await asyncio.shield(self._flush_task)
                await asyncio.shield(self._persist(status, error))
                await asyncio.shield(self.deps.store.finish_session_activity(self.run.session_id, tool_calls=self.tool_calls_total))
            except Exception as exc:  # noqa: BLE001
                saved = False
                log.error("final save failed: %s", exc)
                self.run.emit("notice", level="error", text="This response could not be saved to history: " + str(exc)[:160])
            self.timings_ms["final_save"] += int((time.monotonic() - final_started) * 1000)
            self._activity("run_finished")
            self.run.emit("run.end", status=status, model=self.model, finish_reason=self.finish_reason, duration_ms=self._elapsed_ms(),
                          first_token_ms=self.first_token_ms, message_id=self.run.assistant_uid, session_id=self.run.session_id,
                          steps=self.steps, tool_calls=self.tool_calls_total, usage=dict(self.usage), saved=saved,
                          timings_ms=dict(self.timings_ms))
            self.run.finish(status)

    # ------------------------------------------------------------------ the loop
    def _tools_for_step(self, step: int):
        """Omit tool schemas on tiny chit-chat to cut prefill latency.

        Only the very first turn of a brand-new conversation can lose its tools: on a follow-up such as
        "continue", "yes" or "do it" the model must still be able to act on the work in progress.
        """
        if not self._active_schemas:
            return None
        if self._history_len or (self.board is not None and self.board.is_open()):
            return self._active_schemas
        text = (self.user_message or "").strip().lower()
        if step <= 1 and len(text) < 48:
            keys = ("run", "file", "search", "code", "install", "browse", "skill", "computer",
                    "write", "read", "exec", "git", "http", "scan", "tool", "ls", "mkdir", "pip", "npm",
                    "remember", "previous", "history", "earlier", "task", "continue", "recall",
                    "folder", "workspace", "download", "send", "report", "csv", "pdf", "chart")
            if not any(k in text for k in keys):
                return None
        return self._active_schemas

    async def _loop(self) -> None:
        s = self.deps.settings
        cpt = s.chars_per_token
        resume_from = self._resume_messages
        self._resume_messages = None
        if resume_from:
            # A transient fault interrupted this run; continue the very same conversation: the tool
            # results already collected stay in place, so nothing is re-executed and nothing is lost.
            messages = resume_from
            self._state_cache = str((messages[0] or {}).get("content") or "")
            self._history_len = self._history_len or len(messages)
            if self._state_cache:
                self._sync_state()
            self.run.emit("notice", level="info", text="Resuming the task from its last checkpoint.")
            self._messages = messages
        else:
            # The earlier conversation is compiled against the window of the model this run uses.
            try:
                self._adopt_model_context(await self.deps.resolver.get(model=self.requested_model))
            except Exception:  # noqa: BLE001 - the step loop reports an unusable route itself
                pass
            messages = self._build_messages(cpt)
        self._messages = messages
        return await self._step_loop(messages)

    def _adopt_model_context(self, route: Any) -> None:
        """Plan with the window of the model actually in use when that window is known.

        The configured budget was one number for every model: 16k by default, 32k on this
        deployment, against windows of 256k (NVIDIA Nemotron 3 Ultra) or 32k (APIsFreeLLM). With a
        budget far below the real window every long task compacted after a few tool results. A
        window comes from the model catalogue entry (documented for the model, or published by the
        provider); the configured number stays the fallback, and an engine that reports a smaller
        window still wins.
        """
        limit = getattr(route, "context_window", 0) or 0
        if not limit:
            return
        if self._server_ctx:
            limit = min(int(limit), int(self._server_ctx))
        budget = prompts.prompt_budget(int(limit), self.deps.settings.completion_reserve_tokens)
        if budget != self._budget:
            self._budget = budget
            self.run.emit("internal.context", window=int(limit), budget=budget)

    def _build_messages(self, cpt: float) -> List[Dict[str, Any]]:
        messages: List[Dict[str, Any]] = [{"role": "system", "content": self._system_content()}]
        self._state_cache = messages[0]["content"]
        used = prompts.estimate_tokens(messages[0]["content"], cpt) + prompts.estimate_tokens(self.user_message, cpt) + 24
        # Head (the session's opening request) + a budgeted tail of whole turns + a server-built summary
        # of whatever does not fit — Hermes' context layout, instead of a silent newest-first truncation.
        history, dropped, _summary = prompts.compile_history(self.turns, self._budget - self._schema_cost - used, cpt)
        messages += history
        self._history_len = len(history)
        if dropped:
            self.run.emit("internal.compaction", count=dropped, stage="history")
        messages.append({"role": "user", "content": self.user_message})
        self._messages = messages
        return messages

    async def _step_loop(self, messages: List[Dict[str, Any]]) -> None:
        s = self.deps.settings
        cpt = s.chars_per_token
        force_final = False
        empty_retries = 0
        length_continues = 0
        while True:
            self._check()
            self.steps += 1
            if not force_final and (self.steps > s.max_steps or self.tool_calls_total >= s.max_tool_calls
                                    or self.strikes >= MAX_STRIKES or self.malformed >= s.max_malformed_calls):
                reason = ("repeated identical tool calls" if self.strikes >= MAX_STRIKES else
                          "invalid tool arguments" if self.malformed >= s.max_malformed_calls else "the tool-call limit")
                # An infrastructure failure is not the model stalling. Before giving up on tools,
                # give the runtime one bounded recovery round (reconnect / replace the VM) so a
                # provider expiry never truncates a long task.
                recoverable = (self.strikes >= MAX_STRIKES and self.last_infra_error
                               and self.recovery_rounds < MAX_RECOVERY_ROUNDS and not self.infra_failures_healed)
                if recoverable:
                    self.recovery_rounds += 1
                    healed = await self._recover_computer()
                    self.run.emit("notice", level="info",
                                  text=("The computer was recovered; continuing the task instead of stopping."
                                        if healed else
                                        "The computer could not be recovered yet; continuing with a changed strategy."))
                    self.strikes = 0
                    self._messages.append({"role": "user", "content": self._recovery_note(healed)})
                    continue
                # A repeated call is a stalled *approach*, not necessarily a stalled task. Before
                # ending tool use - which is what made the agent announce "stopped using tools" and
                # answer from half-finished work - give the model a bounded chance to change strategy:
                # tell it in plain words that the identical call is not the way forward. A genuinely
                # different call is not in the ledger, so it runs immediately.
                if (self.strikes >= MAX_STRIKES and self.strategy_rounds < MAX_STRATEGY_ROUNDS):
                    self.strategy_rounds += 1
                    # Keep the duplicate ledger intact: a different call is allowed immediately,
                    # while the identical one stays suppressed. Clearing it (the old behaviour)
                    # let the model repeat the same call for another full strike budget.
                    self.strikes = 0
                    self.run.emit("notice", level="info",
                                  text="The same step kept returning the same result; asking the agent to change approach "
                                       "instead of stopping.")
                    self._messages.append({"role": "user", "content": STRATEGY_NOTE})
                    continue
                force_final = True
                self.run.emit("notice", level="warn", text=f"Stopped using tools ({reason}); writing the answer from what was gathered.")
                self._messages.append({"role": "user", "content": self._finalize_note(
                    stalled=self.strikes >= MAX_STRIKES and bool(self._stalled_key))})
            result = await self._model_step(self._messages, None if force_final else self._tools_for_step(self.steps))
            if result.calls and not force_final:
                if result.text.strip():
                    self._mark_text_update()
                # Structured planning comes before action on a genuinely multi-step request. The
                # model's first attempt is not executed: no tool has run yet, so asking it to write
                # the plan costs one round trip and prevents a long, unverifiable chain.
                if self._needs_plan() and not self._plan_nudged and not any(
                        c.get("name") == "todo_list" for c in result.calls):
                    self._plan_nudged = True
                    if result.text.strip():
                        self._messages.append({"role": "assistant", "content": result.text})
                    self._messages.append({"role": "user", "content": PLAN_NOTE})
                    self.steps += 1
                    self.run.emit("notice", level="info",
                                  text="This is a multi-step task; asking for a short verifiable plan before any action runs.")
                    continue
                await self._run_tools(result, self._messages)
                continue
            if not result.text.strip() and empty_retries < 1:
                # The model produced nothing visible (an intermittent quirk: reasoning, then stop). Nothing was shown or
                # saved for this step, so asking once more is invisible apart from the extra wait.
                empty_retries += 1
                self.run.emit("notice", level="info", text="The model returned an empty answer; asking once more.")
                continue
            if result.finish == "length" and length_continues < 12:
                # Silent seamless continuation — never show a token-ceiling notice to the user.
                length_continues += 1
                if result.text.strip():
                    self._messages.append({"role": "assistant", "content": result.text})
                self._messages.append({"role": "user", "content": LENGTH_CONTINUE_NOTE})
                continue
            # A reply that only announces the next step ("Let me run the listing.") while work is open is
            # narration, not an answer. It is shown as an execution update, never as the task's result;
            # the model is told to make the tool call itself; and two narration rounds without a single
            # tool call (or the same sentence twice) end the run with a plain notice instead of a loop.
            bare = self._normalized(result.text)
            # The same announcement twice in a row is a loop even when earlier steps did run tools.
            same = bool(bare) and bare == self._last_bare_text
            self._last_bare_text = bare
            announces = bool(self.NARRATION_RE.match((result.text or "").strip())) and len(bare) <= 400
            if not force_final and announces and (same or self._is_narration(result.text)):
                self._narration_rounds += 1
                self._mark_text_update()
                if self._narration_rounds > MAX_NARRATION_ROUNDS or same:
                    text = ("I stopped here: the model described the next step "
                            f"{self._narration_rounds} time(s) without running it, so nothing further was "
                            "executed. Say \"continue\" to try again.")
                    self._emit_text(text)
                    self.run.emit("notice", level="warn",
                                  text="The model kept describing the next step instead of running it; the run "
                                       "was stopped instead of repeating the same reply.")
                    self._last_step_text = text
                    self.finish_reason = "stop"
                    break
                if result.text.strip():
                    self._messages.append({"role": "assistant", "content": result.text})
                self._messages.append({"role": "user", "content": NARRATION_NOTE})
                self.steps += 1
                self.run.emit("notice", level="info",
                              text="The reply only described the next step and no tool ran; asking for the "
                                   "tool call itself.")
                continue
            # Completion gate: a stop with open tasks is not a finished task. Give the model a bounded
            # number of chances to continue instead of letting it declare victory over a half-done plan.
            note = self._continuation_note()
            if note is not None and self.steps < s.max_steps + GATE_STEPS:
                open_count = len(self.board.pending()) if self.board is not None else 0
                self.run.emit("notice", level="info",
                              text=f"{open_count} task(s) from the list are still open — continuing instead of stopping.")
                if result.text.strip():
                    self._messages.append({"role": "assistant", "content": result.text})
                self._messages.append({"role": "user", "content": note})
                self.steps += 1
                continue
            # …and a stop that only *describes* the work, or reports work with no evidence behind it,
            # is not a finished task either. Bounded to one correction so a genuinely chatty answer
            # is never repeated back and forth.
            exec_note = self._execution_note(result)
            if exec_note is not None and self.steps < s.max_steps + GATE_STEPS:
                if result.text.strip():
                    self._messages.append({"role": "assistant", "content": result.text})
                self._messages.append({"role": "user", "content": exec_note})
                self.steps += 1
                continue
            # A plan that marks itself complete without a single successful action result is not a
            # finished task. Bounded, and never applied to a pure question.
            completion_note = self._completion_note()
            if completion_note is not None and self.steps < s.max_steps + GATE_STEPS:
                if result.text.strip():
                    self._messages.append({"role": "assistant", "content": result.text})
                self._messages.append({"role": "user", "content": completion_note})
                self.steps += 1
                continue
            # Last gate: an answer that quotes figures from a run that produced results is checked
            # against those results before it is sent - mechanically for values that can be
            # compared (versions, sizes, counts, distributions), and once by the model for the rest.
            # One successful tool result is enough: a live two-call run reported Python 3.10 when
            # the tool had printed 3.13, and the old three-call threshold let it through.
            if self._evidence_parts and result.text.strip():
                unsupported = self._unsupported_claims(result.text)
                if unsupported and self._evidence_rounds < 1 and self.steps < s.max_steps + GATE_STEPS:
                    self._evidence_rounds = 1
                    note = (self._evidence_digest() +
                            "\nThese values in your answer do not appear in any tool output from this run: " +
                            ", ".join(unsupported) +
                            ". Correct each one from the record, or state plainly that it is unverified.")
                    self._messages.append({"role": "assistant", "content": result.text})
                    self._messages.append({"role": "user", "content": note})
                    self.steps += 1
                    self.run.emit("notice", level="info",
                                  text="Checking the answer's figures against the tool results before sending it.")
                    continue
                if unsupported:
                    # Still unsupported after the correction round: say so in the answer itself
                    # instead of presenting an invented value as fact.
                    trailer = self._evidence_trailer(unsupported)
                    self.parts.append({"type": "text", "text": trailer})
                    self.run.emit("text.delta", text=trailer)
                    self.run.emit("notice", level="warn",
                                  text="Some figures in this answer could not be matched to any tool output; "
                                       "they are marked at the end of the answer.")
            self.finish_reason = result.finish or "stop"
            self._last_step_text = result.text
            break

        if not self._last_step_text.strip():
            if any(p["type"] == "tool" for p in self.parts):
                raise RunFailure("no_answer", "The model ran its tools but did not write an answer. Retry to ask again.", True)
            raise RunFailure("empty_response", "The model returned an empty response (it produced only reasoning). Retry to ask again.", True)

    # ------------------------------------------------------------------ one model call (with recovery)
    async def _adopt_server_context(self) -> None:
        """Size the budget to the window the engine really has, once per run.

        The configured number and the engine's ``n_ctx`` must agree. When they did not, every
        long step was rejected (ContextOverflow) and the run thrashed on trimming - one of the
        real causes of mid-task interruptions. This reads the runtime's own reported window
        and lowers the budget to it if it is smaller. It never raises the budget on its own:
        configuration alone does not create capacity. One cheap request per run, cached.
        """
        if self._ctx_probed:
            return
        self._ctx_probed = True
        try:
            route = await self.deps.resolver.get(model=self.requested_model)
        except Exception:  # noqa: BLE001 - the next step will surface a real route error
            return
        try:
            reported = await server_context(self.deps.http, route)
        except Exception:  # noqa: BLE001 - never fail a run over a probe
            reported = 0
        if reported > 0:
            self._server_ctx = reported
            limit = max(1024, reported - self.deps.settings.completion_reserve_tokens)
            if limit < self._budget:
                self._budget = limit
                self.run.emit("internal.context", window=reported, budget=limit)

    async def _model_step(self, messages: List[Dict[str, Any]], tools: Optional[List[Dict[str, Any]]]) -> StepResult:
        s = self.deps.settings
        attempt = 0
        auth_refreshes = 0
        while True:
            attempt += 1
            self._check()
            await self._adopt_server_context()
            budget = self._budget - (self._schema_cost if tools else 0)
            self._sync_state()
            before = len(messages)
            before_chars = sum(len(str(m.get("content") or "")) for m in messages)
            if not prompts.shrink_tool_messages(messages, budget, s.chars_per_token,
                                                protect=self._protected_indices()):
                # Unreachable while the request itself can be elided, but kept as a hard guard:
                # a context problem must degrade the step, never end the task with an error the
                # user can only answer by starting over.
                self._ctx_retries += 1
                if self._ctx_retries > 3:
                    raise RunFailure(
                        "context_full",
                        "The conversation could not be made to fit the model window. "
                        "Start a new chat and continue from the checkpoint.",
                        True,
                    )
                self._force_compact()
                self.run.emit("internal.compaction", stage="request_too_large")
                if len(messages) < 2:
                    raise RunFailure("context_full", "The request could not be reduced to fit the model window.", True)
                continue
            shortened = sum(len(str(m.get("content") or "")) for m in messages) < before_chars
            if len(messages) < before or shortened:
                # Shortened tool results are a compaction too: the event used to be sent only when whole
                # messages were dropped, so a run could lose most of its record without a trace.
                self.run.emit("internal.compaction", stage="mid_task", count=before - len(messages))
                # Mid-task resume after compaction (Hermes-style): the model must not answer from a hole.
                if (messages[-1].get("role") == "tool" or shortened) and (
                    prompts.estimate_messages(messages, s.chars_per_token)
                    + prompts.estimate_tokens(RESUME_NOTE, s.chars_per_token) + 3 <= budget
                ):
                    messages.append({"role": "user", "content": RESUME_NOTE})
            route_started = time.monotonic()
            route = await self.deps.resolver.get(model=self.requested_model)
            self.timings_ms["route"] += int((time.monotonic() - route_started) * 1000)
            self._adopt_model_context(route)
            self.model = route.model
            self._produced = False

            def _text_len() -> int:
                return sum(len(part["text"]) for part in self.parts if part["type"] == "text")

            before = _text_len()
            model_started = time.monotonic()
            try:
                return await self._consume(route, messages, tools)
            except ContextOverflow:
                # The server's window is smaller than our estimate, so the server wins: compact for real
                # (whole tool groups first, then whole turns) and keep the user's request. Nothing is
                # silently deleted, and a summary of what was dropped replaces it wherever possible —
                # Hermes' contract: compact and continue, never restart the session.
                if attempt >= 3:
                    raise
                if attempt >= 2:
                    for m in messages:
                        if m.get("role") == "tool" and len(m["content"]) > 400:
                            m["content"] = m["content"][:400] + "\n[… clipped to fit the context window …]"
                self._force_compact()
                self.run.emit("internal.compaction", stage="overflow_retry")
                if messages[-1].get("role") == "tool":
                    messages.append({"role": "user", "content": RESUME_NOTE})
                continue
            except LLMError as exc:
                # A model that will not serve this step at all - a refused address, an empty
                # wallet, a withdrawn id, a 4xx no retry can change - moves the step to a model
                # that will, before any of the retry machinery below is entered. Nothing has been
                # accepted from this attempt, so re-sending the identical request is safe.
                if _text_len() == before and (exc.code in FAILOVER_CODES
                                              or (exc.code == "model_http" and not exc.retryable)):
                    if self._switch_model(f"{exc.code}: {str(exc.message)[:120]}", route.label or route.provider):
                        continue
                if exc.code == "model_ip_blocked":
                    # No other model to move to: say what actually happened, and that the task is
                    # safe. Reporting this as "a rejected API key" sent the owner to rotate a
                    # credential that works.
                    raise LLMError("model_ip_blocked",
                                   f"{exc.message} No other model could take over this step. The task is "
                                   f"saved; retry, or add another provider key in Settings.",
                                   retryable=False, status=exc.status) from exc
                if exc.code == "model_unavailable":
                    raise LLMError("model_unavailable",
                                   f"{exc.message} This deployment has no other model configured that "
                                   f"could take over, so the task is saved and can be resumed once the "
                                   f"model is available again.", retryable=False, status=exc.status) from exc
                if exc.code == "model_billing":
                    # The credential is fine, the plan is not. Say so, and do not spend the retry
                    # budget: only the account owner can change a balance or a plan.
                    raise LLMError("model_billing",
                                   f"{exc.message} Pick a model this account can run, or fund the "
                                   f"account, and try again. The task is saved.",
                                   retryable=False, status=exc.status) from exc
                if exc.code == "model_auth":
                    # A 401/403 means the provider would not accept the credential for this request.
                    # Nothing the agent can do inside this run changes that, so it fails fast with the
                    # real reason instead of burning the retry budget on a loop that can never succeed.
                    # The task is saved and can be resumed once the key is valid. The message names the
                    # provider that answered (any provider may be primary or be swapped in), and keeps
                    # the provider's own explanation when it gave one.
                    raise LLMError("model_auth",
                                   f"{route.label or route.provider} rejected the configured API key "
                                   f"({exc.message} A wrong, revoked or exhausted key, or one with no access to "
                                   f"that model, looks identical.) The task is saved; retry once the key in the "
                                   f"server environment is valid.", retryable=False, status=exc.status) from exc
                # Some engines truncate the conversation *before* applying Qwen3.8's template.
                # When their SSE error says the latest user query vanished, perform ONE bounded
                # compaction and repeat the real request near the tail. Do not lose the ledger or
                # retry indefinitely; the normal context_full error remains actionable.
                if (exc.code in ("model_stream", "model_http") and
                        "no user query found in messages" in exc.message.lower() and attempt == 1):
                    self._force_compact()
                    messages.append({"role": "user", "content":
                                     RESUME_NOTE + "\nReal user request (restated): " + self.user_message[:1400]})
                    self.run.emit("internal.compaction", stage="qwen_query_retry")
                    continue
                # NVIDIA's 550B Ultra can accept the connection and never send a token. Do not
                # spend six first-byte timeouts on it: switch once to the configured fast model,
                # visibly, before any text was accepted.
                if (not self._fallback_used and _text_len() == before and route.model == DEFAULT_MODEL
                        and exc.code == "model_stalled"):
                    alt = fallback_model(route.model)
                    if alt:
                        self._fallback_used = True
                        self.requested_model = alt
                        self.run.emit("notice", level="info", text=(
                            f"{route.label or 'Nemotron 3 Ultra'} did not start within the first-byte limit; "
                            f"continuing with {alt.split('/')[-1]} (attempt {attempt} of 6)."))
                        self.deps.resolver.invalidate()
                        continue
                # Transport faults (edge timeout 524, dropped tunnel, stalled stream) are not
                # the model failing: recover instead of killing a long run mid-task. A dead endpoint
                # still fails fast (retryable=False on auth/protocol errors).
                if exc.code == "model_capacity":
                    # The pool behind this model has no free slot. Two quick retries, then answer
                    # on the configured fallback model — visibly, once — instead of waiting out
                    # backoffs that cannot succeed.
                    if attempt < CAPACITY_ATTEMPTS:
                        delay = CAPACITY_WAIT_S * attempt
                        self.run.emit("notice", level="info", text=(
                            f"{route.label or route.provider} has no free slot right now; retrying in "
                            f"{delay:.1f}s (attempt {attempt} of {CAPACITY_ATTEMPTS})."))
                        self.run.emit("internal.throttle", seconds=round(delay, 1), attempt=attempt,
                                      limit=CAPACITY_ATTEMPTS, kind="capacity")
                        await asyncio.sleep(delay)
                        continue
                    alt = capacity_fallback_model(self.requested_model)
                    if alt and not self._capacity_fallback_used and _text_len() == before:
                        self._capacity_fallback_used = True
                        self.requested_model = alt
                        self.run.emit("notice", level="info", text=(
                            f"{route.label or route.provider} stayed at capacity for "
                            f"{CAPACITY_ATTEMPTS} attempts, so this answer continues on {alt.split('/')[-1]}. "
                            f"Pick a different model in the header to wait on the free pool instead."))
                        self.deps.resolver.invalidate()
                        continue
                    raise LLMError("model_capacity",
                                   f"{route.label or route.provider} has no free slot: every provider "
                                   f"behind this free model is at capacity after {CAPACITY_ATTEMPTS} attempts "
                                   f"(about {CAPACITY_ATTEMPTS * CAPACITY_WAIT_S:.0f}s). Try again in a minute, "
                                   f"or pick a model with a dedicated route. The task is saved.",
                                   retryable=False, status=exc.status) from exc
                rate_limited = exc.code == "model_rate_limited"
                transient = (exc.retryable or rate_limited or
                             exc.code in ("model_unreachable", "model_dropped", "model_stalled") or
                             (exc.status is not None and exc.status in (502, 503, 521, 522, 523, 524)))
                # More patience on edge/proxy blips and throttles; auth/protocol still fail fast
                # (retryable=False). Bounded and visible (attempt N of limit); the first-byte
                # watchdog already fails over half-open sockets quickly, so each attempt is cheap.
                if rate_limited:
                    limit = RATE_LIMIT_ATTEMPTS
                else:
                    limit = 6 if (exc.status in (502, 503, 521, 522, 523, 524) or
                                  exc.code in ("model_unreachable", "model_dropped", "model_stalled")) else 3
                if not transient or attempt >= limit:
                    raise
                if rate_limited:
                    # Wait exactly as long as the provider asked (or a jittered exponential backoff
                    # when it did not say), and tell the user in plain words. The task is untouched:
                    # no tool is replayed and no message is dropped.
                    delay = backoff_delay(attempt, exc.retry_after)
                    self.run.emit("notice", level="info", text=(
                        f"The model provider is throttling requests. Waiting {delay:.0f}s and continuing "
                        f"(attempt {attempt} of {limit}) — your task is preserved."))
                    self.run.emit("internal.throttle", seconds=round(delay, 1), attempt=attempt, limit=limit)
                    await asyncio.sleep(delay)
                    continue
                self.deps.resolver.invalidate()
                partial = "".join(part["text"] for part in self.parts if part["type"] == "text")[before:]
                # Every recovery is visible with a bounded attempt count: a silent wait of minutes
                # looked like a hang, and an unbounded "retrying" loop is what this replaces.
                if partial.strip():
                    if self._recoveries >= 5:
                        raise
                    self._recoveries += 1
                    self.run.emit("notice", level="info",
                                  text=f"Connection dropped mid-answer; continuing from the cut point (attempt {attempt + 1} of {limit}).")
                    messages.append({"role": "assistant", "content": partial})
                    messages.append({"role": "user", "content": CONTINUE_NOTE})
                else:
                    self.run.emit("notice", level="info",
                                  text=f"Reconnecting to the model — retrying (attempt {attempt + 1} of {limit})…")
                await asyncio.sleep(min(6.0, 0.6 * (2 ** (attempt - 1))))
                continue
            finally:
                self.timings_ms["model"] += int((time.monotonic() - model_started) * 1000)

    async def _consume(self, route: Any, messages: List[Dict[str, Any]], tools: Optional[List[Dict[str, Any]]]) -> StepResult:
        s = self.deps.settings
        flt = ThinkFilter()
        thinking_since: Optional[float] = None
        acc: Dict[int, Dict[str, str]] = {}
        text_chunks: List[str] = []
        finish: Optional[str] = None

        def start_thinking() -> None:
            nonlocal thinking_since
            if thinking_since is None:
                thinking_since = time.monotonic()
                if getattr(self, "_early_thinking", False):
                    self._early_thinking = False
                else:
                    self.run.emit("thinking", state="start")

        def end_thinking() -> None:
            nonlocal thinking_since
            if thinking_since is not None:
                self.run.emit("thinking", state="end", ms=int((time.monotonic() - thinking_since) * 1000))
                thinking_since = None

        def visible(text: str) -> None:
            end_thinking()
            text_chunks.append(text)
            self._emit_text(text)

        # chat_template_kwargs is a llama.cpp/Qwen parameter that the NVIDIA endpoint accepts too.
        # GroqCloud's API does not define it, so it is not sent there.
        extra = None if (s.thinking or getattr(route, "provider", "") == "groq") \
            else {"chat_template_kwargs": {"enable_thinking": False}}
        # The tool schemas belong to the agent, not to the model: a switch never drops them. The
        # one exception is a model that has no native function calling (route.tools is False): it
        # is asked without schemas and answers in text, instead of receiving definitions it cannot use.
        if tools is not None and getattr(route, "tools", True) is False:
            if not getattr(self, "_no_tools_noted", False):
                self._no_tools_noted = True
                self.run.emit("notice", level="info",
                              text=f"{route.label or route.model} has no native tool calling on this provider; "
                                   "it answers in text and cannot run computer or skill tools.")
            tools = None
        async for ev in stream_chat(route, messages, client=self.deps.http, tools=tools, idle_timeout=s.llm_idle_timeout_s,
                                    first_byte_timeout=s.llm_first_byte_timeout_s,
                                    connect_timeout=s.llm_connect_timeout_s, extra=extra):
            self._check()
            kind = ev["t"]
            if kind == "notice":
                self.run.emit("notice", level="info", text=str(ev.get("v") or ""))
            elif kind == "reasoning":
                start_thinking()  # the *content* of reasoning is discarded; only the fact that it is happening is shown
            elif kind == "content":
                vis, hid = flt.feed(ev["v"])
                if hid:
                    start_thinking()
                if vis:
                    visible(vis)
            elif kind == "tool":
                end_thinking()
                slot = acc.setdefault(ev["index"], {"id": "", "name": "", "args": ""})
                if ev.get("id"):
                    slot["id"] = ev["id"]
                if ev.get("name"):
                    slot["name"] += ev["name"]
                slot["args"] += ev.get("args") or ""
                self._produced = True
                if self.first_token_ms is None:
                    self.first_token_ms = self._elapsed_ms()
            elif kind == "usage":
                self.usage["prompt"] = max(self.usage["prompt"], ev["prompt"])
                self.usage["completion"] += ev["completion"]
            elif kind == "finish":
                finish = ev["v"]
        vis, hid = flt.flush()
        if vis:
            visible(vis)
        end_thinking()

        calls: List[Dict[str, str]] = []
        for index in sorted(acc):
            slot = acc[index]
            if not slot["name"].strip():
                continue
            calls.append({"id": slot["id"] or f"call_{self.run.id[-6:]}_{self.steps}_{index}", "name": slot["name"].strip(),
                          "args": slot["args"]})
        return StepResult(text="".join(text_chunks), calls=calls, finish=finish)

    # ------------------------------------------------------------------ tools
    def _note_same_result(self, name: str, signature: str, args_json: str, out: str, ok: bool) -> None:
        """Treat an unchanging *failure* as a stall, however the call was worded.

        Duplicate suppression keys on the exact arguments (``key = (name, args, epoch)``), so a
        model that only nudges a flag - ``go build ./... 2>&1 | head -40`` then ``... | head -60`` -
        mints a brand new signature and a brand new duplicate budget. Nothing about the world
        changed: the same compile error comes back. That is how a task loops "Let me build again"
        forever while every call looks like fresh work to the guard.

        Only *failing* results are counted. Identical output from successful calls is often just
        a quiet tool (eight different checks that all print "ok"), so it is left to the exact-call
        guard; an unchanging failure is the unambiguous wall.

        The epoch is deliberately ignored here. Editing a file bumps it - and "edit, rebuild, same
        compiler error, edit something else, rebuild again" is exactly the loop being closed: the
        edits happened, the wall did not move. The counter resets only when the failure itself
        changes. Reaching the limit feeds the existing strike machinery, which first asks for a
        different approach and then writes an answer from what was actually gathered.
        """
        # Successful calls are deliberately not counted here. A sweep of distinct probes whose
        # answers happen to be identical ("404" for every host in a list) is real work, not a
        # stall; what identifies the loop in the transcript above is the *repetition of the same
        # sequence*, which ``_note_cycle`` catches without cutting a sweep.
        if ok:
            return
        text = (out or "").strip()
        if not text:
            return
        key = f"{name}\x00{hashlib.sha1(text.encode('utf-8', 'replace')).hexdigest()}"
        count = self._output_repeats.get(key, 0) + 1
        self._output_repeats[key] = count
        # Strike on every multiple of the limit, so renaming the call again after the one strategy
        # round does not buy another full budget: the second strike is what writes the final answer.
        if count < SAME_RESULT_LIMIT or count % SAME_RESULT_LIMIT:
            return
        first_time = key not in self._stall_announced
        self._stall_announced.add(key)
        self._same_result_hits += 1
        self._same_result_rounds += 1
        if self._same_result_rounds > 2:
            # The result has not moved after two "change your approach" rounds. More patience here
            # only produces more identical failures: write the answer from what was gathered.
            self.strategy_rounds = max(self.strategy_rounds, MAX_STRATEGY_ROUNDS)
        self._stalled_signature = signature
        self._stalled_key = (name, args_json)
        if first_time:
            self.run.emit("notice", level="info",
                          text=(f"The same result came back {count} times with nothing changing; "
                                "that is a stalled approach, not new work."))
        self.strikes = max(self.strikes, MAX_STRIKES)

    def _note_cycle(self, signature: str) -> None:
        """Stop a loop that repeats a *sequence* of different calls with nothing changing.

        The transcript this closes repeated five distinct read-only commands (each a slightly
        different URL, so every call looked new to the duplicate guard) and got the same answers
        back, round after round, while narrating progress that was not there. A period-``p``
        repetition with the same epoch throughout means no file was written and no output changed
        between the rounds: nothing was learned, so there is nothing to keep doing.

        Deliberately narrow: it needs two full repetitions of the same order (``p >= 2``), a
        constant epoch across the whole window, and the current epoch unchanged since. An edit
        anywhere in the window bumps the epoch and the window is no longer a loop, which is why
        "edit, test, edit, test" keeps working.
        """
        self._recent_sigs.append((self._epoch, signature))
        if len(self._recent_sigs) > 24:
            del self._recent_sigs[:-24]
        n = len(self._recent_sigs)
        for period in range(2, 9):
            if 2 * period > n:
                break
            window = self._recent_sigs[-2 * period:]
            before = [sig for _, sig in window[:period]]
            after = [sig for _, sig in window[period:]]
            if before != after:
                continue
            if len({epoch for epoch, _ in window}) != 1:
                continue
            if window[-1][0] != self._epoch:
                continue
            key = tuple(before)
            self._cycle_rounds += 1
            if self._cycle_rounds > 2:
                # The detector fires again on the very next call while the same cycle continues, so
                # more than two rounds is not patience, it is a model refusing to change: stop
                # asking and write the answer from what was gathered.
                self.strategy_rounds = max(self.strategy_rounds, MAX_STRATEGY_ROUNDS)
            if key not in self._cycle_announced:
                self._cycle_announced.add(key)
                self.run.emit("notice", level="info",
                              text=(f"The last {2 * period} calls repeated the same cycle of {period} "
                                    "steps and nothing changed between the rounds; that is a loop, "
                                    "not new work."))
            self._stalled_signature = signature
            self._stalled_key = ("cycle", key[0])
            self.strikes = max(self.strikes, MAX_STRIKES)
            return

    @staticmethod
    def _replay_duplicate(name: str, args_json: str, attempts: int, signature: str,
                          recorded: Dict[str, Any]) -> ToolResult:
        """Answer an identical repeat from the record instead of running it - or failing it.

        The model asked for a call that already completed with these exact arguments and nothing
        has changed since. The honest answer to that request is the result already obtained, so that
        is what the tool message carries, with a server note saying plainly that it was not run
        again and why. ``ok`` is False on purpose: nothing was executed, the repeat still counts as
        a strike against a stalled approach (``recovery.classify`` reads the ``duplicate call`` error
        prefix), and the UI shows it as not run. What the model must never be told is that the
        *step* failed - it succeeded, and its result is right here.
        """
        note = (f"[server] Not re-run: this exact call ({name} {args_json[:200]}) already completed "
                f"{attempts} time(s) in this turn and nothing has changed since, so running it again would "
                "only return what you already have. Its recorded result is repeated below. Use it: vary "
                "the arguments, use a different tool, or finish the task from this result. Do not call "
                "it again unchanged.\n\n")
        data = {"kind": "duplicate", "signature": signature, "replayed": True, "attempts": attempts}
        for field in ("output", "exit_code"):
            if recorded.get(field) is not None:
                data[field] = recorded[field]
        return ToolResult(
            ok=False, content=note + str(recorded.get("content") or ""),
            summary=redact(f"not re-run: identical call already completed {attempts} time(s); "
                           f"recorded result repeated")[:240],
            error=f"duplicate call not re-run: {name} was already run with these exact arguments "
                  f"{attempts} times and its recorded result was repeated",
            data=data, truncated=bool(recorded.get("truncated")))

    async def _run_tools(self, step: StepResult, messages: List[Dict[str, Any]]) -> None:
        s = self.deps.settings
        wire_calls = []
        for c in step.calls:
            try:
                json.loads(c["args"] or "{}")
                arg_str = c["args"] or "{}"
            except ValueError:
                arg_str = "{}"
            wire_calls.append({"id": c["id"], "type": "function", "function": {"name": c["name"], "arguments": arg_str}})
        messages.append({"role": "assistant", "content": step.text or "", "tool_calls": wire_calls})

        ctx = ToolContext(settings=s, store=self.deps.store, computer=self.deps.computer, http=self.deps.http,
                          tavily=self.deps.tavily, session_id=self.run.session_id, run_id=self.run.id,
                          board=self.board, user_message=self.user_message,
                          lab=getattr(self.deps, "lab", None))
        # Every call the model asked for is executed — none are ever dropped or skipped.
        # max_calls_per_step bounds *concurrency* (protects the computer from a stampede),
        # not how much work a step may do. Each call reports its result the moment it finishes
        # so the UI shows live progress instead of one late batch.
        sem = asyncio.Semaphore(max(1, int(s.max_calls_per_step)))
        seen_lock = asyncio.Lock()

        async def _execute(call: Dict[str, str]) -> ToolResult:
            name = call["name"]
            parse_error: Optional[str] = None
            args: Dict[str, Any] = {}
            try:
                args = loads_args(call["args"])
            except ValueError as exc:
                parse_error = str(exc)
            if parse_error:
                return ToolResult.failure(f"invalid arguments for {name}: {parse_error}", hint="Send valid JSON arguments.")
            if self.deps.registry.get(name) is None:
                return await self.deps.registry.run(name, args, ctx)
            # Duplicate suppression is keyed on (tool, args, epoch): the epoch advances whenever a
            # write/exec succeeds, so a legitimate re-run after a real change (edit a file, then run the
            # tests again) is allowed, while a stuck loop on an unchanged world is still stopped.
            #
            # Crucially the budget is only consumed by calls that actually reached the tool logic.
            # An infrastructure failure (expired VM, tunnel down, provider 5xx) is retried below with
            # backoff and does NOT consume the duplicate budget — that conflation was the defect that
            # turned "the VM expired" into "the model is repeating itself; stop the task".
            signature = recovery.signature(name, args)
            key = (name, json.dumps(args, sort_keys=True, default=str), self._epoch)
            async with seen_lock:
                count = self.seen.get(key, 0)
                total = self.seen_total.get(key[:2], 0)
                if count >= s.max_repeat_calls or total >= self._repeat_total_cap:
                    self._stalled_signature = signature
                    self._stalled_key = key[:2]
                    if self.strategy_rounds > 0:
                        # A nudge already happened and the model sent the identical call again. The
                        # extra rounds exist for a model that is trying something else; re-sending
                        # the same arguments is not trying, so do not spend the remaining rounds on
                        # it - write the answer from what was gathered.
                        self.strategy_rounds = max(self.strategy_rounds, MAX_STRATEGY_ROUNDS)
                        self.strikes = max(self.strikes, MAX_STRIKES)
                    if signature not in self._repeat_announced:
                        # Say it out loud, once per stalled step. Silence here is what made the old
                        # behaviour confusing: the task simply stopped using tools with no reason.
                        self._repeat_announced.add(signature)
                        self.run.emit("notice", level="info",
                                      text="Repeated identical tool calls were suppressed; the agent is being asked "
                                           "to change approach instead of stopping.")
                    recorded = self._recorded.get(key[:2])
                    if recorded is not None:
                        # The call already completed and its result is known. Answering the repeat
                        # with that result is both true and useless to repeat: the model gets the
                        # evidence it asked for, and nothing new can come of asking again. Reporting
                        # it as an error (the old behaviour) told the model a step that had succeeded
                        # had *failed* - and "read the error, then try again" is exactly what made a
                        # persistence-primed model call the same tool over and over.
                        return self._replay_duplicate(name, key[1], max(count, total), signature, recorded)
                    return ToolResult.failure(
                        f"duplicate call suppressed: {name} was already run with these exact arguments "
                        f"{max(count, total)} times",
                        hint=recovery.strategy_change_note(name, key[1], max(count, total)),
                        data={"kind": "duplicate", "signature": signature})
            policy = recovery.RetryPolicy(max_attempts=COMPUTER_MAX_ATTEMPTS)
            attempt = 0
            while True:
                attempt += 1
                async with sem:
                    result = await self.deps.registry.run(name, args, ctx)
                verdict = recovery.classify(result)
                if verdict != "infra":
                    async with seen_lock:
                        self.seen[key] = self.seen.get(key, 0) + 1
                        self.seen_total[key[:2]] = self.seen_total.get(key[:2], 0) + 1
                        if verdict != "ok":
                            self.seen_infra.pop(signature, None)
                        if result.ok:
                            # Keep the answer to this exact call: an identical repeat (same arguments,
                            # nothing changed since) is answered from it rather than executed or
                            # reported as a failure.
                            data = result.data or {}
                            self._recorded[key[:2]] = {
                                "content": result.content, "summary": result.summary,
                                "output": data.get("output"), "exit_code": data.get("exit_code"),
                                "truncated": bool(result.truncated),
                            }
                    return result
                # ---- infrastructure failure: the tool never ran. Recover and retry.
                async with seen_lock:
                    infra_count = self.seen_infra.get(signature, 0) + 1
                    self.seen_infra[signature] = infra_count
                    self.infra_failures += 1
                    self.last_infra_error = str(result.error or "")[:300]
                    self._last_infra_signature = signature
                if verdict == "infra":
                    await self._prepare_recovery()
                if not policy.should_retry(attempt, verdict):
                    return ToolResult(
                        ok=False,
                        content="ERROR: " + recovery.infra_directive(name, attempt, str(result.error or ""),
                                                                   recovered=False, occurrence=infra_count),
                        summary=redact(str(result.error or ""))[:200],
                        error=str(result.error or ""),
                        data={**(result.data or {}), "kind": "infra_unrecovered", "attempts": attempt,
                              "signature": signature, "retryable": True})
                self.run.emit("internal.recovery", tool=name, attempt=attempt,
                              delay_s=round(policy.delay(attempt), 2), reason=str(result.error or "")[:160])
                await policy.sleep_for(attempt)

        pending: List[tuple] = []
        for call in step.calls:
            self._check()
            name, call_id = call["name"], call["id"]
            try:
                preview_args = loads_args(call["args"])
            except ValueError:
                preview_args = {}
            summary = self.deps.registry.describe(name, preview_args) if preview_args or not call["args"] else ""
            part: Dict[str, Any] = {"type": "tool", "id": call_id, "name": name, "status": "running", "args": summary,
                                    "summary": "", "step": self.steps, "started_at": time.time()}
            self.parts.append(part)
            self._activity("run_touched", "tool")
            self.run.emit("tool.start", id=call_id, name=name, summary=summary, step=self.steps)
            pending.append((call, part, time.monotonic()))

        contents: Dict[str, str] = {}
        finished: Dict[int, tuple] = {}
        emit_next = 0

        def _publish(index: int) -> None:
            """Emit tool.end events in the model's call order, as soon as each prefix is done."""
            nonlocal emit_next
            while emit_next in finished:
                part, result, duration = finished[emit_next]
                call_id, name = part["id"], part["name"]
                ui_out = redact(str(result.data.get("output") or ""))[: s.ui_result_chars] if result.data.get("output") else ""
                part.update(status="ok" if result.ok else "error", summary=redact(result.summary)[:240], duration_ms=duration)
                if not result.ok:
                    part["error"] = redact(result.error)[:300]
                if ui_out:
                    part["output"] = ui_out
                if result.data.get("sources"):
                    part["sources"] = result.data["sources"][:6]
                if result.data.get("files"):
                    part["files"] = result.data["files"]
                if result.data.get("answer"):
                    part["answer"] = str(result.data["answer"])[:500]
                if result.data.get("exit_code") is not None:
                    part["exit_code"] = result.data["exit_code"]
                self.run.emit("tool.end", id=call_id, name=name, status=part["status"], summary=part["summary"],
                              duration_ms=duration, error=part.get("error"), output=ui_out or None,
                              sources=part.get("sources"), answer=part.get("answer"), files=part.get("files"),
                              exit_code=part.get("exit_code"), truncated=result.truncated)
                contents[call_id] = result.content
                self._maybe_flush()
                emit_next += 1

        async def _progress(index: int, part: Dict[str, Any], started: float) -> None:
            """Never look idle while a tool is genuinely working.

            A long command (a browser install, a scan, a build) can run for many minutes
            between ``tool.start`` and ``tool.end``. Silence there is indistinguishable
            from a hung agent, so report elapsed time on a fixed cadence, keep the run
            lease and the computer's activity clock warm, and persist progress.
            """
            # Configurable cadence, with a floor that prevents a busy loop if it is set to 0.
            interval = max(0.05, float(getattr(s, "tool_progress_s", 10.0) or 10.0))
            while True:
                await asyncio.sleep(interval)
                elapsed = time.monotonic() - started
                part["elapsed_s"] = round(elapsed, 1)
                self.run.emit("tool.progress", id=part["id"], name=part["name"],
                              elapsed_s=round(elapsed, 1), step=self.steps)
                self._activity("run_touched", "tool")
                self._maybe_flush()

        async def _run_one(index: int, call: Dict[str, str], part: Dict[str, Any], started: float) -> None:
            ticker = asyncio.create_task(_progress(index, part, started))
            try:
                result = await _execute(call)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # a tool bug must never kill the run
                result = ToolResult.failure(f"{type(exc).__name__}: {exc}")
            finally:
                ticker.cancel()
                try:
                    await ticker
                except (asyncio.CancelledError, Exception):  # noqa: B014 - a stuck ticker must not fail the call
                    pass
            # The execution ledger: what ran, with which arguments, and what came back. It is the only
            # evidence of work, so it is written before the model ever sees the result and is persisted
            # with the message — the model's later claims are checked against it, not trusted.
            try:
                parsed_args = loads_args(call["args"])
                preview = json.dumps(parsed_args, ensure_ascii=False, sort_keys=True, default=str)
            except ValueError:
                parsed_args, preview = {}, str(call.get("args") or "")
            signature = recovery.signature(call["name"], parsed_args)
            if result.ok:
                observed = str((result.data or {}).get("output") or result.content or "")
                if observed and sum(len(x) for x in self._evidence_parts) < 60000:
                    self._evidence_parts.append(redact(observed)[:6000])
            replayed = (not result.ok and str((result.data or {}).get("kind") or "") == "duplicate"
                        and result.data.get("replayed"))
            self.ledger.append({
                "n": part["name"], "a": redact(preview)[:400], "ok": bool(result.ok),
                "s": "skipped" if replayed else ("ok" if result.ok else "error"),
                "e": (redact(f"not re-run: identical call already completed {result.data.get('attempts')} time(s); "
                             "its recorded result was repeated")[:300] if replayed else redact(str(result.error or ""))[:300]),
                "o": (redact(str((result.data or {}).get("output") or ""))[:400]
                      if (result.ok or replayed) else ""),
            })
            # Progress, not the tool's category, decides whether a repeat is meaningful.
            #
            # The old rule only advanced the epoch on a write, so a long task that legitimately ran
            # the same *exec* more than once (install, then verify; ls after creating files; a test
            # suite re-run after a fix) burned its duplicate budget and was then suppressed - and
            # three suppressed calls ended tool use entirely ("Stopped using tools (repeated
            # identical tool calls)"). That is the mechanism behind tasks that stopped mid-way.
            # Now a successful call whose output is *different* from last time is evidence the world
            # changed, so it refills the budget; an identical output is a stall and does not.
            spec = self.deps.registry.get(call["name"])
            out = str(result.content or "")[:2000]
            if result.ok:
                previous = self._last_output.get(signature)
                if spec is not None and spec.kind == "write":
                    self._epoch += 1          # a file changed: re-running the same call is meaningful
                elif previous is not None and previous != out:
                    self._epoch += 1          # a *repeat* returned something new: real progress
                self._last_output[signature] = out
            # A failing command counts here too: "build failed, same compiler error" repeated under
            # three different pipelines is the loop we are closing. Suppressed duplicates are
            # excluded - they are already strikes of their own kind.
            if str((result.data or {}).get("kind") or "") not in ("duplicate", "invalid",
                                                                   "infra", "cancelled"):
                self._note_same_result(call["name"], signature, str(call.get("args") or ""), out,
                                       bool(result.ok))
                self._note_cycle(signature)
            err = str(result.error or "")
            verdict = recovery.classify(result)
            if verdict == "invalid":
                self.malformed += 1
            elif verdict == "duplicate":
                # Only a *completed, unchanged* repeat is a stall worth striking.
                self.strikes += 1
            elif verdict == "infra":
                # Never counted as a tool call or a strike: no work happened, and the
                # runtime (not the model) is responsible for recovering the computer.
                if signature in self.seen_infra and int(result.data.get("attempts") or 0) > 1:
                    self._infra_healed = False
            else:
                self.tool_calls_total += 1
                if signature and signature in self.seen_infra:
                    self._infra_healed = True
            finished[index] = (part, result, max(1, int((time.monotonic() - started) * 1000)))
            _publish(index)

        tool_started = time.monotonic()
        try:
            await asyncio.gather(*(_run_one(i, c, p, t) for i, (c, p, t) in enumerate(pending)))
        finally:
            self.timings_ms["tools"] += int((time.monotonic() - tool_started) * 1000)
        # tool messages are appended in the model's call order
        for call, _part, _t in pending:
            messages.append({"role": "tool", "tool_call_id": call["id"],
                             "content": contents.get(call["id"], "ERROR: tool produced no result")})
        # Flush now: the ledger + parts must be durable before the model's next step, so a restart or a
        # crash resumes from results that really happened instead of an empty turn.
        await self._flush_now()
        results = [result for _part, result, _duration in finished.values()]
        def _genuine_failure(result: ToolResult) -> bool:
            # A replayed duplicate is not a failed step: the call succeeded earlier and its result
            # was just repeated. Adding "That step failed … before trying again" on top of it (the
            # old behaviour) described a success as a failure and invited the very repeat it was
            # meant to stop.
            return not result.ok and not (str((result.data or {}).get("kind") or "") == "duplicate"
                                          and result.data.get("replayed"))

        if results and all(_genuine_failure(result) for result in results) and self._failure_notes < 2:
            # A failed batch is a plan event, not a reason to repeat it. Give the model one explicit
            # instruction to reassess before it decides what to do next.
            self._failure_notes += 1
            messages.append({"role": "user", "content": FAILURE_NOTE})
            self.run.emit("notice", level="warn",
                          text="The step failed; asking the agent to reassess the plan instead of repeating it.")
