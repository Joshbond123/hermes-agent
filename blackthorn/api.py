"""HTTP API of the Blackthorn app."""

from __future__ import annotations

import asyncio
import json
import os
import logging
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, AsyncIterator, Dict, List, Literal, Optional, Tuple

import httpx
from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from . import prompts
from .agent import AgentRun, Deps
from .colab_accounts import ColabError
from .route import (GROQ_KEYS_SETTING, GROQ_MODEL, GROQ_MODEL_ID, GROQ_REASONING_EFFORTS, GROQ_REASONING_SETTING,
                    INFERWAY_KEYS_SETTING, INFERWAY_MODEL, PROVIDER_KEYS_SETTING, RouteError, RouteResolver,
                    groq_reasoning_effort, key_id as public_key_id, parse_key_list,
                    set_groq_reasoning_effort, set_stored_provider_keys)
from .runs import Run, RunManager
from .store import ChatStore, NotFound
from .tools import TaskBoard, ToolError, ToolRegistry, redact

log = logging.getLogger("blackthorn.api")
router = APIRouter()

MAX_MESSAGE_CHARS = 20_000
SSE_HEADERS = {"Cache-Control": "no-cache, no-transform", "Connection": "keep-alive", "X-Accel-Buffering": "no", "Content-Encoding": "identity"}


@dataclass
class Services:
    settings: Any
    store: ChatStore
    resolver: RouteResolver
    registry: ToolRegistry
    http: httpx.AsyncClient
    tavily: Any
    computer: Any
    runs: RunManager
    power: Any                  # the OpenHandsComputer: the agent's own computer (power-managed)
    static_dir: Path
    lab: Any = None             # dedicated malware/ransomware execution lab (own provider account)
    capabilities: Any = None    # drive-hosted skills/tools restored onto every machine
    gpu: Any = None             # the Kaggle GPU that serves the local Qwen model
    colab: Any = None           # connected Google Colab accounts and their OAuth flows
    keepalive: Any = None       # the loop that keeps the free-tier host awake while runs work
    dashboard: Any = None       # the measured status table (real probes, never config files)
    _prompt_cache: tuple = field(default=(0.0, ""))
    _memory_cache: tuple = field(default=(0.0, ()))

    def deps(self) -> Deps:
        return Deps(settings=self.settings, store=self.store, resolver=self.resolver, registry=self.registry,
                    http=self.http, tavily=self.tavily, computer=self.computer, activity=self.power,
                    lab=self.lab)

    async def user_prompt(self) -> str:
        ts, value = self._prompt_cache
        if time.monotonic() - ts < 30:
            return value
        try:
            value = await self.store.get_setting("blackthorn_system_prompt")
        except Exception as exc:
            log.warning("system prompt unavailable: %s", exc)
            value = value or ""
        self._prompt_cache = (time.monotonic(), value)
        return value

    def set_prompt_cache(self, value: str) -> None:
        self._prompt_cache = (time.monotonic(), value)

    async def memories(self) -> List[str]:
        ts, value = self._memory_cache
        if time.monotonic() - ts < 60:
            return list(value)
        try:
            value = tuple(await self.store.list_memories(6))
        except Exception as exc:
            log.warning("memories unavailable: %s", exc)
        self._memory_cache = (time.monotonic(), value)
        return list(value)


def svc(request: Request) -> Services:
    return request.app.state.bt


def _err(status: int, code: str, message: str, **extra: Any) -> HTTPException:
    return HTTPException(status_code=status, detail={"code": code, "message": message, **extra})


def _computer_err(exc: Exception, fallback_code: str) -> HTTPException:
    """A closed privacy gate is 423 Locked, not a generic 502: it is a policy refusal, not an outage."""
    if getattr(exc, "code", "") == "privacy_blocked":
        return _err(423, "privacy_blocked", getattr(exc, "message", str(exc)))
    return _err(502, fallback_code, f"{type(exc).__name__}: {str(exc)[:200]}")


# --------------------------------------------------------------------------- health / version
@router.api_route("/api/health", methods=["GET", "HEAD"])
async def health(request: Request) -> Dict[str, Any]:
    """Liveness plus the deployed build identity, so a deploy can be verified externally.

    Only non-secret identifiers are exposed: version, commit, start time, uptime, and whether the
    keep-alive loop is currently holding the host awake. That last part is the one signal an
    operator needs to see why a free instance is or is not spinning down.
    """
    from . import __version__
    from .version import STARTED_AT, _git_commit
    body = {"ok": True, "app": "blackthorn", "version": __version__, "commit": _git_commit(),
            "started_at": STARTED_AT, "uptime_seconds": int(time.time() - STARTED_AT)}
    from .egress import EGRESS
    st = EGRESS.status()
    # Whether a provider that refuses this host's address has another address to go out of, and
    # which one it is right now. No secrets: a proxy port on localhost and a public exit address.
    body["egress"] = {"state": st["state"], "address": st["address"], "rotations": st["rotations"],
                      "enabled": st["enabled"]}
    ka = getattr(getattr(request.app.state, "bt", None), "keepalive", None)
    if ka is not None:
        st = ka.state()
        body["keepalive"] = {k: st[k] for k in
                             ("awake", "active_runs", "pings", "failures", "interval_s", "grace_s",
                              "published_until", "public_url")}
    return body


@router.post("/api/egress/rotate")
async def egress_rotate(request: Request) -> Dict[str, Any]:
    """Start the rotating exit (if needed) and move to a fresh address, verified.

    The owner's switch for the one case where the deployment's own address is refused by a
    provider: it is the same operation the model client performs automatically, exposed so the
    change can be proven from outside rather than assumed.
    """
    from .egress import EGRESS
    ok, info = await EGRESS.rotate(reason="requested by the owner")
    return {"ok": ok, "address": info, **(EGRESS.status())}


@router.get("/api/keepalive")
async def keepalive_state(request: Request) -> Dict[str, Any]:
    """Whether this deployment is holding itself awake, and why. No secrets."""
    ka = getattr(svc(request), "keepalive", None)
    if ka is None:
        return {"enabled": False, "detail": "keep-alive loop not started"}
    return {"enabled": True, **ka.state()}


@router.get("/api/lab")
async def lab_state(request: Request) -> Dict[str, Any]:
    """Whether this deployment has the malware execution lab wired. No secrets, no provider call."""
    from .keys_role import describe as _describe_keys
    lab = getattr(svc(request), "lab", None)
    keys = _describe_keys()
    if lab is None:
        return {"available": False, "open": False, "keys": keys,
                "detail": "not configured (no dedicated PANDASTACK_LAB_API_KEY on this deployment)"}
    session = lab.session
    return {"available": True, "configured": lab.configured(),
            "open": session is not None,
            "sealed": bool(session.sealed) if session else False,
            "runs": len(session.runs) if session else 0,
            "ttl_s": lab.ttl_s, "idle_close_s": lab.idle_s,
            "dedicated_key": bool(getattr(lab, "key_is_dedicated", False)),
            "os": (session.os if session else {}),
            "held": int(getattr(lab, "holds", 0) or 0),
            "capabilities": getattr(lab, "capability_status", {}),
            "keys": keys,
            "tools": ["lab_open", "lab_status", "lab_detonate", "lab_exec", "lab_os", "lab_close", "lab_file"]}


@router.get("/api/version")
async def version(request: Request) -> Dict[str, Any]:
    from .version import build_info
    return build_info(svc(request).static_dir)


# --------------------------------------------------------------------------- remote analysis egress (authenticated by AuthMiddleware)
@router.get("/api/malware-analyzer/egress")
async def malware_analyzer_egress() -> Dict[str, Any]:
    """Prove the server can reach the public API via verified Proton exit; expose no IP."""
    from .malware_analyzer import API, EGRESS, EgressUnavailable
    try:
        client = await EGRESS.client()
        try:
            response = await client.get(API + "/v1/status")
            if response.is_redirect or response.status_code != 200:
                raise EgressUnavailable("provider status was not HTTP 200")
        finally:
            await client.aclose()
        return {"ok": True, "vpn_exit_distinct_from_host": True, "provider_status": response.status_code,
                "remote_sample_execution": "not tested by status check"}
    except (EgressUnavailable, httpx.HTTPError) as exc:
        reason = str(exc) if isinstance(exc, EgressUnavailable) else f"provider status unavailable ({type(exc).__name__})"
        # Only a fixed-category diagnostic; never return either IP, key or profile.
        raise _err(503, "vpn_unavailable", "VPN egress/provider status not verified; remote analysis is disabled.",
                   reason=reason[:120]) from exc


@router.get("/api/malware-analyzer/report/{sha256}")
async def malware_analyzer_public_report(sha256: str) -> Dict[str, Any]:
    """Authenticated, read-only diagnostic of a PUBLIC report via the verified exit."""
    from .malware_analyzer import EgressUnavailable, HASH, request_report
    if not HASH.fullmatch(sha256):
        raise _err(422, "invalid_hash", "A SHA-256 hash is required.")
    try:
        result = await request_report(sha256)
    except EgressUnavailable as exc:
        raise _err(503, "remote_report_unavailable", "The verified VPN report lookup did not complete.") from exc
    data = result.get("data", {}) if isinstance(result, dict) else {}
    attrs = data.get("attributes", {}) if isinstance(data, dict) else {}
    if not isinstance(attrs, dict):
        attrs = {}
    return {"ok": True, "sha256": sha256.lower(), "visibility": attrs.get("visibility"),
            "verdict": attrs.get("verdict"), "dynamicDegraded": attrs.get("dynamicDegraded")}


# --------------------------------------------------------------------------- sessions
class SessionPatch(BaseModel):
    title: Optional[str] = Field(default=None, max_length=200)
    pinned: Optional[bool] = None
    archived: Optional[bool] = None
    model: Optional[str] = Field(default=None, max_length=200)


@router.get("/api/models")
async def list_models(request: Request):
    """The models this conversation can switch between, and which one it is using."""
    s = svc(request)
    active = ""
    session_id = request.query_params.get("session_id") or ""
    if session_id:
        try:
            active = str((await s.store.get_session(session_id)).get("model") or "")
        except Exception:  # noqa: BLE001 - an unknown session just means "the default model"
            active = ""
    await s.resolver.refresh_inferway_keys()      # a key added in Settings shows in the picker at once
    # The extra providers publish their catalogues themselves; refresh them off the request path
    # so the picker lists what they serve right now.
    for provider in DISCOVERY_PROVIDERS:
        try:
            loop = asyncio.get_running_loop()
            loop.create_task(s.resolver.discover(provider))
        except RuntimeError:  # noqa: BLE001 - no loop: the picker shows the configured entries
            pass
    return s.resolver.describe_all(active=active)


@router.get("/api/chat/sessions")
async def list_sessions(request: Request, archived: bool = False, q: str = "", limit: int = Query(100, ge=1, le=300)):
    s = svc(request)
    try:
        return {"sessions": await s.store.list_sessions(archived=archived, q=q, limit=limit)}
    except Exception as exc:
        log.warning("list sessions failed: %s", exc)
        raise _err(502, "storage_unavailable", "Chat history is temporarily unavailable. Try again in a moment.")


@router.get("/api/chat/sessions/{session_id}")
async def get_session(session_id: str, request: Request):
    s = svc(request)
    try:
        session = await s.store.get_session(session_id)
        messages = await s.store.get_messages(session_id)
    except NotFound:
        raise _err(404, "not_found", "That conversation no longer exists.")
    except Exception as exc:
        log.warning("get session failed: %s", exc)
        raise _err(502, "storage_unavailable", "Could not load this conversation. Try again in a moment.")
    live = s.runs.live_for_session(session_id)
    if not live and any(m["role"] == "assistant" and m["status"] == "streaming" for m in messages):
        try:
            await s.store.sweep_interrupted(session_id)
        except Exception as exc:
            log.warning("sweep failed: %s", exc)
        for m in messages:
            if m["role"] == "assistant" and m["status"] == "streaming":
                m["status"] = "interrupted"
    return {"session": session, "messages": messages, "live_run": live.info() if live else None}


@router.patch("/api/chat/sessions/{session_id}")
async def patch_session(session_id: str, patch: SessionPatch, request: Request):
    s = svc(request)
    if patch.model is not None:
        option = s.resolver.find(patch.model)
        if option is None:
            raise _err(422, "model_unknown", f"The model “{patch.model}” is not configured on this server.")
        if not option.available:
            raise _err(409, "model_unavailable", f"{option.label} is not available: {option.reason}.")
    try:
        session = await s.store.update_session(session_id, title=patch.title, pinned=patch.pinned,
                                              archived=patch.archived, model=patch.model)
    except NotFound:
        raise _err(404, "not_found", "That conversation no longer exists.")
    except ValueError as exc:
        raise _err(422, "invalid", str(exc))
    out: Dict[str, Any] = {"session": session}
    if patch.model is not None:
        live = s.runs.live_for_session(session_id)
        # A task that is already executing keeps the model that started it: saying so is the honest
        # behaviour, and it is what makes the switch explicit instead of a silent swap mid-task.
        out["model"] = patch.model
        out["applies_to"] = "next_turn"
        if live is not None:
            running_model = getattr(getattr(live, "agent", None), "requested_model", "") or ""
            out["active_run"] = {"id": live.id, "model": running_model,
                                 "note": ("The task that is running keeps the model it started with; the "
                                          "switch applies to your next message.")}
    return out


@router.delete("/api/chat/sessions/{session_id}")
async def delete_session(session_id: str, request: Request):
    s = svc(request)
    live = s.runs.live_for_session(session_id)
    if live:
        s.runs.cancel(live.id)
        await asyncio.sleep(0.2)
    try:
        await s.store.delete_session(session_id)
    except NotFound:
        raise _err(404, "not_found", "That conversation no longer exists.")
    return {"ok": True, "deleted": session_id}


# --------------------------------------------------------------------------- streaming chat
class AttachmentIn(BaseModel):
    name: str = Field(max_length=200)
    content: str = ""


class StreamRequest(BaseModel):
    session_id: Optional[str] = None
    message: Optional[str] = None
    regenerate: bool = False
    attachments: List[AttachmentIn] = Field(default_factory=list)
    # Optional per-message override. Normally the conversation's own model is used, so switching in
    # the header changes the model for the chat without creating a new one.
    model: Optional[str] = Field(default=None, max_length=200)


def _sse_bytes(event: Dict[str, Any]) -> bytes:
    return f"id: {event['seq']}\ndata: {json.dumps(event, ensure_ascii=False)}\n\n".encode("utf-8")


async def _sse(run: Run, after: int, heartbeat: float) -> AsyncIterator[bytes]:
    # Force proxy flush + immediately drain pre-emitted events (run.start / thinking).
    yield b"retry: 1000\n\n"
    yield b": " + (b" " * 16384) + b"\n\n"
    await asyncio.sleep(0)
    try:
        for event in list(getattr(run, "events", []) or []):
            seq = int(event.get("seq") or 0)
            if seq > after:
                after = seq
                yield _sse_bytes(event)
    except Exception:
        pass
    async for event in run.subscribe(after=after, heartbeat=heartbeat):
        yield b": ping\n\n" if event is None else _sse_bytes(event)





async def _stage_attachments(s: Services, items: List[AttachmentIn]) -> List[Dict[str, Any]]:
    staged: List[Dict[str, Any]] = []
    cfg = s.settings
    for item in items[: cfg.max_attachments]:
        name = prompts.safe_filename(item.name)
        content = item.content[: cfg.max_attachment_chars]
        entry: Dict[str, Any] = {"name": name, "chars": len(content), "preview": content[: cfg.attachment_preview_chars],
                                 "truncated": len(content) > cfg.attachment_preview_chars, "workspace_path": None}
        try:
            await s.computer.call("/computer/write_file", {"path": f"uploads/{name}", "content": content}, timeout=40.0)
            entry["workspace_path"] = f"uploads/{name}"
        except ToolError:
            entry["preview"] = content[: cfg.attachment_preview_chars * 2]
            entry["truncated"] = len(content) > len(entry["preview"])
        staged.append(entry)
    return staged


@router.post("/api/chat/stream")
async def chat_stream(body: StreamRequest, request: Request):
    s = svc(request)
    cfg = s.settings
    text = (body.message or "").strip()
    if body.regenerate:
        if not body.session_id:
            raise _err(422, "invalid", "regenerate needs a session_id")
    else:
        if not text:
            raise _err(422, "empty_message", "Type a message first.")
        if len(text) > MAX_MESSAGE_CHARS:
            raise _err(413, "too_long", f"Messages are limited to {MAX_MESSAGE_CHARS:,} characters.")
    if s.runs.at_capacity():
        raise _err(429, "busy", "The assistant is handling several requests right now. Try again in a moment.")
    if body.session_id and s.runs.live_for_session(body.session_id):
        raise _err(409, "run_in_progress", "This conversation is still generating a response.")
    # A message is real work for the computer: the idle clock measures this, not page loads.
    if getattr(s, "computer", None) is not None:
        try:
            await s.computer.keepalive()
        except Exception as exc:  # noqa: BLE001 - accounting must never block a message
            log.debug("computer keepalive failed: %s", exc)
    # Which model answers this message: an explicit override, else the one this conversation already
    # uses (that is what makes switching in the header feel like switching inside ChatGPT).
    requested = (body.model or "").strip()
    if not requested and body.session_id:
        try:
            requested = str((await s.store.get_session(body.session_id)).get("model") or "")
        except Exception:  # noqa: BLE001 - a missing session is reported by begin_turn below
            requested = ""
    # Parallelize route + prompt + memories so simple messages are not stuck on serial D1 reads.
    try:
        route, user_prompt, memories = await asyncio.gather(
            s.resolver.get(model=requested), s.user_prompt(), s.memories())
    except RouteError as exc:
        raise _err(409, exc.code, exc.message)
    system = prompts.system_prompt(user_prompt, memories)
    try:
        if body.regenerate:
            begin = await s.store.begin_regeneration(body.session_id or "", model=route.model, history_limit=cfg.history_messages)
            model_text = begin["user_text"]
        else:
            attachments = await _stage_attachments(s, body.attachments) if body.attachments else []
            display = [{"name": a["name"], "chars": a["chars"], "workspace_path": a["workspace_path"]} for a in attachments]
            begin = await s.store.begin_turn(body.session_id, text, model=route.model, attachments=display or None,
                                             history_limit=cfg.history_messages)
            model_text = prompts.user_message_with_attachments(text, attachments)
    except NotFound:
        raise _err(404, "not_found", "That conversation no longer exists.")
    except ValueError as exc:
        raise _err(422, "invalid", str(exc))
    except Exception as exc:
        log.error("could not start turn: %s", exc)
        raise _err(502, "storage_unavailable", "Could not save your message (history storage is unavailable). Nothing was sent; try again.")

    # The session's task list is restored before the run starts, so a follow-up ("continue"), a restart
    # or a compacted context all resume the same plan instead of restarting it.
    try:
        board = await TaskBoard.load(s.store, begin["session_id"])
    except Exception:
        # A missing D1 read must not silently turn an unfinished job into an empty plan.
        await s.store.update_assistant(begin["assistant_uid"], text="", parts=[], status="interrupted")
        raise _err(503, "task_storage_unavailable", "Could not restore the saved task list; nothing was sent to the model. Retry later.")
    if board.items and not board.is_open():
        # The previous plan is finished: drop it so a new request is not steered by a stale list.
        # The evidence of what ran is not lost — it lives in each turn's execution ledger.
        board.write([], merge=False)
        board.goal = ""
        try:
            await board.save()
        except Exception:
            await s.store.update_assistant(begin["assistant_uid"], text="", parts=[], status="interrupted")
            raise _err(503, "task_storage_unavailable", "Could not clear the completed task list; retry later.")
    run = s.runs.create(begin["session_id"], begin["assistant_uid"])
    run.emit("run.start", run_id=run.id, session_id=begin["session_id"], assistant_id=begin["assistant_uid"],
             user_id=begin.get("user_uid"), model=route.model, session=begin["session"], created=begin["created"])
    resume_hint = ""
    if begin.get("previous_attempt"):
        resume_hint = ("The previous answer to this request was discarded by the user. Steps it had already run are "
                       "listed above: do not repeat them unless a check shows they failed.")
    agent = AgentRun(run, s.deps(), system=system, history=begin["history"], user_message=model_text, model=route.model,
                     turns=begin.get("turns"), board=board, previous_attempt=begin.get("previous_attempt"),
                     resume_hint=resume_hint)
    run.agent = agent          # lets the status endpoint report the model a live task is using
    run.task = asyncio.create_task(agent.execute(), name=f"blackthorn-{run.id}")
    return StreamingResponse(_sse(run, 0, cfg.heartbeat_s), media_type="text/event-stream", headers=SSE_HEADERS)


@router.post("/api/chat/resume")
async def chat_resume(request: Request):
    """Continue the tasks a restart cut off. The startup hook runs this itself after a crash.

    Exposed because "the agent stopped by itself in the middle of the task" should be answerable
    without waiting for the next deploy: this asks the same, bounded resume to run now.
    """
    from .resume import resume_orphaned_turns
    s = svc(request)
    try:
        resumed = await resume_orphaned_turns(s)
    except Exception as exc:  # noqa: BLE001 - a failed rescue is reported, not raised
        return {"ok": False, "resumed": [], "error": f"{type(exc).__name__}: {str(exc)[:200]}"}
    return {"ok": True, "resumed": resumed}


@router.get("/api/chat/resume")
async def chat_resume_state(request: Request):
    """What the last resume sweep saw and did, so "nothing resumed" is answerable."""
    from . import resume as resume_mod
    return {"last": dict(resume_mod.LAST)}


@router.get("/api/chat/runs/{run_id}/events")
async def run_events(run_id: str, request: Request, after: int = Query(0, ge=0)):
    s = svc(request)
    run = s.runs.get(run_id)
    if run is None:
        raise _err(404, "run_gone", "That response is no longer live. Reload the conversation to see what was saved.")
    return StreamingResponse(_sse(run, after, s.settings.heartbeat_s), media_type="text/event-stream", headers=SSE_HEADERS)


@router.post("/api/chat/runs/{run_id}/cancel")
async def cancel_run(run_id: str, request: Request):
    s = svc(request)
    run = s.runs.get(run_id)
    if run is None:
        raise _err(404, "run_gone", "That response is no longer running.")
    cancelled = s.runs.cancel(run_id)
    if run.task is not None:
        try:
            await asyncio.wait_for(asyncio.shield(run.task), timeout=8)
        except (asyncio.TimeoutError, asyncio.CancelledError, Exception):
            pass
    return {"ok": True, "cancelled": cancelled, "status": run.status, "done": run.done}


# --------------------------------------------------------------------------- faults on the user's own screen
class ClientErrorBody(BaseModel):
    where: str = Field(default="", max_length=80)
    message: str = Field(default="", max_length=500)
    stack: str = Field(default="", max_length=3000)


_CLIENT_ERRORS: List[float] = []      # when the last reports were written, so a loop cannot fill the log


@router.post("/api/client-error")
async def client_error(request: Request, body: ClientErrorBody):
    """One log line for an error in the page. A fault that only one browser or one chat meets leaves no
    other trace on the server, and the person who sees it cannot copy a stack trace from a phone."""
    now = time.monotonic()
    _CLIENT_ERRORS[:] = [t for t in _CLIENT_ERRORS if now - t < 60.0]
    if len(_CLIENT_ERRORS) >= 20:
        return {"ok": True, "logged": False}
    _CLIENT_ERRORS.append(now)

    def line(text: str, limit: int) -> str:
        return " | ".join(str(redact(text)).split("\n"))[:limit].replace("\r", " ")

    log.warning("page error in %s: %s; browser=%s; at=%s", line(body.where, 80), line(body.message, 500),
                line(request.headers.get("user-agent", ""), 200), line(body.stack, 2400))
    return {"ok": True, "logged": True}


# --------------------------------------------------------------------------- system prompt
class PromptBody(BaseModel):
    prompt: str = Field(default="", max_length=8000)


@router.get("/api/system-prompt")
async def get_prompt(request: Request):
    s = svc(request)
    try:
        value = await s.store.get_setting("blackthorn_system_prompt")
    except Exception:
        raise _err(502, "storage_unavailable", "Could not load the system prompt.")
    # Always show a usable default in the header UI when the user has not saved one yet.
    if not (value or "").strip():
        from .prompts import BASE_PROMPT
        value = BASE_PROMPT
    return {"prompt": value}


@router.put("/api/system-prompt")
async def put_prompt(body: PromptBody, request: Request):
    s = svc(request)
    try:
        await s.store.set_setting("blackthorn_system_prompt", body.prompt)
    except Exception:
        raise _err(502, "storage_unavailable", "Could not save the system prompt (storage unavailable).")
    s.set_prompt_cache(body.prompt)
    return {"ok": True, "prompt": body.prompt}


# --------------------------------------------------------------------------- Inferway API keys
INFERWAY_KEY_MIN_LEN = 16
PROVIDERS = ("abliterator", "freellm", "malibu")
# Every model the provider publishes is added to the picker only for these. Malibu is a router with
# 25+ models: its catalogue is far too long for a dropdown, so the two curated routes in
# ``route.model_options`` are what it contributes, while its key is still managed like any other.
DISCOVERY_PROVIDERS = ("abliterator", "freellm")
_PROVIDER_ENV = {"abliterator": ("ABLITERATOR_API_KEYS", "ABLITERATOR_API_KEY"),
                 # APIsFreeLLM needs no key; an optional one would still be honoured.
                 "freellm": ("FREELLM_API_KEYS", "FREELLM_API_KEY"),
                 "malibu": ("MALIBU_API_KEYS", "MALIBU_API_KEY")}


class InferwayKeyBody(BaseModel):
    key: str = Field(min_length=INFERWAY_KEY_MIN_LEN, max_length=512)


def _key_label(key: str) -> str:
    """What the UI shows for one key: the provider's public format prefix, an ellipsis and the
    last four characters.

    The full key never leaves the server, and neither does a meaningful part of it: only the
    constant prefix a provider gives every key (``sk-abl-v1-``, ``nvapi-``) is shown, never the
    first characters of the secret itself. The last four are enough to tell two keys apart.
    """
    key = str(key or "")
    if len(key) <= 8:
        return "…"
    head = key[:12]
    prefix = head[: head.rfind("-") + 1] if "-" in head else key[:4]
    return f"{prefix}…{key[-4:]}"


async def _read_setting(s: Any, key: str) -> str:
    try:
        return await s.store.get_setting(key)
    except Exception:
        raise _err(502, "storage_unavailable", "Could not read the saved keys (storage unavailable).")


async def _write_inferway_keys(s: Any, keys: List[str]) -> None:
    try:
        await s.store.set_setting(INFERWAY_KEYS_SETTING, json.dumps(keys))
    except Exception:
        raise _err(502, "storage_unavailable", "Could not save the key (storage unavailable).")


def _inferway_key_rows(stored: Tuple[str, ...], merged: Tuple[str, ...]) -> List[Dict[str, str]]:
    return [{"id": public_key_id(k), "label": _key_label(k),
             "source": "settings" if k in stored else "environment"} for k in merged]


@router.get("/api/inferway/keys")
async def list_inferway_keys(request: Request):
    """The Inferway keys in use, by public id only. The key itself is never returned."""
    s = svc(request)
    stored = await s.resolver.refresh_inferway_keys(force=True)
    return {"keys": _inferway_key_rows(stored, s.resolver.inferway_keys()),
            "active": s.resolver.active_key_id(INFERWAY_MODEL), "rotation": "on-failure"}


@router.post("/api/inferway/keys")
async def add_inferway_key(body: InferwayKeyBody, request: Request):
    """Add one Inferway key. There is no limit: every key is one more fallback for the model."""
    s = svc(request)
    key = body.key.strip()
    if any(ch.isspace() for ch in key) or "," in key or ";" in key:
        raise _err(400, "invalid_key", "An API key is a single token: paste one key, without spaces.")
    stored = list(parse_key_list(await _read_setting(s, INFERWAY_KEYS_SETTING)))
    added = key not in stored
    if added:
        stored.insert(0, key)                      # newest first
        await _write_inferway_keys(s, stored)
    s.resolver.set_inferway_keys(tuple(stored))
    return {"ok": True, "added": added, "id": public_key_id(key), "label": _key_label(key), "total": len(stored)}


@router.delete("/api/inferway/keys/{ident}")
async def remove_inferway_key(ident: str, request: Request):
    """Remove one key added in Settings (by its public id). Environment keys are managed on the host."""
    s = svc(request)
    stored = list(parse_key_list(await _read_setting(s, INFERWAY_KEYS_SETTING)))
    remaining = [k for k in stored if public_key_id(k) != ident]
    if len(remaining) == len(stored):
        raise _err(404, "unknown_key", "That key is not in the saved list.")
    await _write_inferway_keys(s, remaining)
    s.resolver.set_inferway_keys(tuple(remaining))
    return {"ok": True, "total": len(remaining)}


# --------------------------------------------------------------------------- GroqCloud API keys
GROQ_KEY_MIN_LEN = 16
_GROQ_KEY_IN_TEXT = re.compile(r"gsk_[A-Za-z0-9_\-]+")


class GroqKeyBody(BaseModel):
    key: str = Field(min_length=GROQ_KEY_MIN_LEN, max_length=512)


class GroqReasoningBody(BaseModel):
    effort: str = Field(pattern="^(low|medium|high)$")


def _groq_key_rows(s: Any, stored: Tuple[str, ...]) -> List[Dict[str, Any]]:
    """The Groq keys by public id and masked label, each with its health. Never the key itself."""
    health = {row["id"]: row for row in s.resolver.groq_ring().states()}
    rows: List[Dict[str, Any]] = []
    for key in s.resolver.groq_keys():
        row: Dict[str, Any] = {"id": public_key_id(key), "label": _key_label(key),
                               "source": "settings" if key in stored else "environment"}
        row.update(health.get(row["id"], {"state": "ready"}))
        rows.append(row)
    return rows


@router.get("/api/groq/keys")
async def list_groq_keys(request: Request):
    """The GroqCloud keys in use, by public id only, with the health of each one."""
    s = svc(request)
    await s.resolver.refresh_inferway_keys(force=True)
    stored = s.resolver._stored_groq
    return {"keys": _groq_key_rows(s, stored), "active": s.resolver.active_key_id(GROQ_MODEL),
            "rotation": "on-failure", "provider": "GroqCloud", "model": GROQ_MODEL_ID,
            "reasoning_effort": groq_reasoning_effort(), "reasoning_efforts": list(GROQ_REASONING_EFFORTS)}


async def _write_groq_setting(s: Any, name: str, value: str) -> None:
    try:
        await s.store.set_setting(name, value)
    except Exception:
        raise _err(502, "storage_unavailable", "Could not save the setting (storage unavailable).")


def _validate_key(key: str) -> None:
    if any(ch.isspace() for ch in key) or "," in key or ";" in key:
        raise _err(400, "invalid_key", "An API key is a single token: paste one key, without spaces.")


@router.post("/api/groq/keys")
async def add_groq_key(body: GroqKeyBody, request: Request):
    """Add one GroqCloud key. There is no limit: every key is one more fallback for the model."""
    s = svc(request)
    key = body.key.strip()
    _validate_key(key)
    stored = list(parse_key_list(await _read_setting(s, GROQ_KEYS_SETTING)))
    added = key not in stored
    if added:
        stored.insert(0, key)                      # newest first
        await _write_groq_setting(s, GROQ_KEYS_SETTING, json.dumps(stored))
    s.resolver.set_groq_keys(tuple(stored))
    return {"ok": True, "added": added, "id": public_key_id(key), "label": _key_label(key), "total": len(stored)}


@router.delete("/api/groq/keys/{ident}")
async def remove_groq_key(ident: str, request: Request):
    """Remove one key added in Settings (by its public id). Environment keys are managed on the host."""
    s = svc(request)
    stored = list(parse_key_list(await _read_setting(s, GROQ_KEYS_SETTING)))
    remaining = [k for k in stored if public_key_id(k) != ident]
    if len(remaining) == len(stored):
        raise _err(404, "unknown_key", "That key is not in the saved list.")
    await _write_groq_setting(s, GROQ_KEYS_SETTING, json.dumps(remaining))
    s.resolver.set_groq_keys(tuple(remaining))
    return {"ok": True, "total": len(remaining)}


@router.put("/api/groq/reasoning")
async def set_groq_reasoning(body: GroqReasoningBody, request: Request):
    """How much reasoning the Groq model does before it answers: low, medium or high."""
    s = svc(request)
    await _write_groq_setting(s, GROQ_REASONING_SETTING, body.effort)
    set_groq_reasoning_effort(body.effort)
    return {"ok": True, "reasoning_effort": groq_reasoning_effort()}


@router.post("/api/groq/keys/{ident}/test")
async def test_groq_key(ident: str, request: Request):
    """Check one key against GroqCloud with a real, tiny completion.

    Listing models proves nothing about a key; only a completion does. The key is sent to Groq and
    nowhere else, and the answer never carries it: Groq's own refusal text can quote part of a key,
    so only a classification of the outcome is returned for an authentication failure.
    """
    s = svc(request)
    key = next((k for k in s.resolver.groq_keys() if public_key_id(k) == ident), None)
    if key is None:
        raise _err(404, "unknown_key", "That key is not in the list.")
    option = s.resolver.find(GROQ_MODEL)
    started = time.monotonic()
    try:
        async with httpx.AsyncClient(timeout=25.0) as client:
            resp = await client.post(
                f"{option.base_url}/v1/chat/completions", headers={"Authorization": f"Bearer {key}"},
                json={"model": option.model, "messages": [{"role": "user", "content": "Reply with the word ok."}],
                      "max_completion_tokens": 64, "reasoning_effort": "low", "reasoning_format": "parsed",
                      "stream": False})
    except httpx.HTTPError:
        return {"ok": False, "code": "unreachable", "error": "GroqCloud did not answer.",
                "latency_ms": int((time.monotonic() - started) * 1000), "model": option.model}
    latency = int((time.monotonic() - started) * 1000)
    if resp.status_code == 200:
        return {"ok": True, "latency_ms": latency, "model": option.model, "provider": "GroqCloud"}
    code = {401: "invalid_key", 403: "key_forbidden", 429: "rate_limited"}.get(resp.status_code,
                                                                              f"http_{resp.status_code}")
    detail = ""
    if resp.status_code not in (401, 403):
        detail = _GROQ_KEY_IN_TEXT.sub("gsk_…", resp.text)[:160]
    return {"ok": False, "code": code, "status": resp.status_code, "error": detail,
            "latency_ms": latency, "model": option.model}


# --------------------------------------------------------------------------- Abliterator and APIsFreeLLM
class ProviderKeyBody(BaseModel):
    provider: str = Field(pattern="^(abliterator|freellm)$")
    key: str = Field(min_length=8, max_length=512)


async def _provider_key_map(s: Any) -> Dict[str, List[str]]:
    raw = await _read_setting(s, PROVIDER_KEYS_SETTING)
    try:
        data = json.loads(raw or "{}")
    except ValueError:
        data = {}
    return {p: [k for k in ((data or {}).get(p) or []) if isinstance(k, str) and k] for p in PROVIDERS}


async def _save_provider_keys(s: Any, mapping: Dict[str, List[str]]) -> None:
    try:
        await s.store.set_setting(PROVIDER_KEYS_SETTING, json.dumps(mapping))
    except Exception:
        raise _err(502, "storage_unavailable", "Could not save the key (storage unavailable).")
    set_stored_provider_keys({p: tuple(v) for p, v in mapping.items()})
    s.resolver._rings.clear()          # a changed key set must not reuse a ring built for the old one
    s.resolver._catalogue_at = 0.0     # and the catalogue is re-read with the new key


def _env_provider_keys(provider: str) -> List[str]:
    out: List[str] = []
    for name in _PROVIDER_ENV[provider]:
        for key in (os.environ.get(name) or "").replace(";", ",").replace("\n", ",").split(","):
            key = key.strip().strip('"').strip("'")
            if key and key not in out:
                out.append(key)
    return out


def _provider_rows(s: Any, mapping: Dict[str, List[str]]) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    for provider in PROVIDERS:
        option = next((o for o in s.resolver.options() if o.provider == provider and o.key == f"{provider}/{o.model}"),
                      None)
        if option is None:
            option = next((o for o in s.resolver.options() if o.provider == provider), None)
        stored = mapping.get(provider) or []
        merged = list(dict.fromkeys(stored + _env_provider_keys(provider)))
        rows.append({
            "id": provider, "label": option.label if option else provider,
            "model": option.model if option else "", "base_url": option.base_url if option else "",
            "anonymous": bool(option and option.anonymous), "available": bool(option and option.available),
            "reason": option.reason if option else "not configured", "tools": bool(option and option.tools),
            "keys": [{"id": public_key_id(k), "label": _key_label(k),
                      "source": "settings" if k in stored else "environment"} for k in merged],
            "key_source": "settings+environment" if stored and _env_provider_keys(provider) else (
                "settings" if stored else ("environment" if _env_provider_keys(provider) else "none")),
        })
    return rows


@router.get("/api/providers")
async def list_providers(request: Request):
    """Abliterator and APIsFreeLLM: configured state, keys by public id only, never the keys."""
    s = svc(request)
    await s.resolver.refresh_inferway_keys()
    return {"providers": _provider_rows(s, await _provider_key_map(s))}


@router.post("/api/providers/keys")
async def add_provider_key(body: ProviderKeyBody, request: Request):
    s = svc(request)
    key = body.key.strip()
    if any(ch.isspace() for ch in key) or "," in key or ";" in key:
        raise _err(400, "invalid_key", "An API key is a single token: paste one key, without spaces.")
    mapping = await _provider_key_map(s)
    stored = mapping.get(body.provider) or []
    added = key not in stored
    if added:
        stored.insert(0, key)
        mapping[body.provider] = stored
        await _save_provider_keys(s, mapping)
    return {"ok": True, "added": added, "id": public_key_id(key), "label": _key_label(key), "total": len(stored)}


@router.delete("/api/providers/{provider}/keys/{ident}")
async def remove_provider_key(provider: str, ident: str, request: Request):
    if provider not in PROVIDERS:
        raise _err(404, "unknown_provider", "Unknown provider.")
    s = svc(request)
    mapping = await _provider_key_map(s)
    stored = mapping.get(provider) or []
    remaining = [k for k in stored if public_key_id(k) != ident]
    if len(remaining) == len(stored):
        raise _err(404, "unknown_key", "That key is not in the saved list.")
    mapping[provider] = remaining
    await _save_provider_keys(s, mapping)
    return {"ok": True, "total": len(remaining)}


@router.get("/api/providers/{provider}/models")
async def provider_models(provider: str, request: Request):
    """The models the provider serves right now, from its own catalogue."""
    if provider not in PROVIDERS:
        raise _err(404, "unknown_provider", "Unknown provider.")
    s = svc(request)
    await s.resolver.refresh_inferway_keys()
    found = await s.resolver.discover(provider, force=True)
    return found


@router.post("/api/providers/{provider}/test")
async def provider_test(provider: str, request: Request):
    """Prove the key works with a real 16-token completion.

    A model list is public on these providers (Abliterator answers it for a wrong key too), so
    listing models proves nothing about the key. Only a completion does.
    """
    if provider not in PROVIDERS:
        raise _err(404, "unknown_provider", "Unknown provider.")
    s = svc(request)
    await s.resolver.refresh_inferway_keys()
    option = next((o for o in s.resolver.options() if o.provider == provider), None)
    if option is None or not option.base_url:
        raise _err(409, "not_configured", f"{provider} has no endpoint configured on this server.")
    # A keyless endpoint (APIsFreeLLM) is called with no Authorization header at all.
    key = option.api_key or ""
    if not key and not option.anonymous:
        raise _err(409, "no_key", f"Add a {option.label} key in Settings before testing it.")
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    started = time.monotonic()
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(20.0, read=170.0)) as client:
            resp = await client.post(f"{option.base_url}/v1/chat/completions",
                                     headers=headers,
                                     json={"model": option.model,
                                           "messages": [{"role": "user", "content": "Reply with OK."}],
                                           "max_tokens": 16, "stream": False})
    except Exception as exc:  # noqa: BLE001 - the test reports, it does not raise
        return {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:160]}",
                "latency_ms": int((time.monotonic() - started) * 1000)}
    latency = int((time.monotonic() - started) * 1000)
    if resp.status_code != 200:
        detail = resp.text[:200]
        code = "key_rejected" if resp.status_code in (401, 403) else (
            "no_worker" if resp.status_code in (408, 429, 503) else f"http_{resp.status_code}")
        return {"ok": False, "code": code, "status": resp.status_code, "error": detail, "latency_ms": latency}
    try:
        text = str(((resp.json().get("choices") or [{}])[0].get("message") or {}).get("content") or "").strip()
    except ValueError:
        text = ""
    return {"ok": True, "status": 200, "latency_ms": latency, "model": option.model,
            "sample": text[:80], "anonymous": bool(option.anonymous and not option.api_key)}




# --------------------------------------------------------------------------- GPU
class OffBody(BaseModel):
    confirm: bool = False
    role: Literal["all", "model", "computer"] = "all"


class AutoOffBody(BaseModel):
    minutes: int




def _power(request: Request) -> Any:
    power = svc(request).power
    if power is None:
        raise _err(503, "computer_unconfigured",
                   "No OpenHands sandbox is configured on this server (OPENHANDS_API_KEY is missing).")
    return power


# ------------------------------------------------------------------- computer: power
@router.get("/api/computer/status")
async def computer_status(request: Request, refresh: bool = False):
    """Power state, idle clock, workspace and the privacy layer, as measured on the computer."""
    power = _power(request)
    try:
        out = await power.lifecycle_snapshot() if refresh else await power.status()
    except Exception as exc:  # noqa: BLE001
        log.warning("computer status failed: %s", exc)
        raise _err(502, "computer_status_failed", f"{type(exc).__name__}: {str(exc)[:160]}") from exc
    try:
        out["privacy"] = await power.privacy_status()
    except Exception as exc:  # noqa: BLE001 - the panel still shows the computer without it
        out["privacy"] = {"applied": False, "error": type(exc).__name__}
    return out


async def _files(request: Request, start: bool = False):
    """The workspace, when the computer is on. A paused one is started only when that was asked for."""
    from .workspace_files import WorkspaceFiles
    power = _power(request)
    if not start and str((await power.status()).get("state") or "OFF") == "OFF":
        raise _err(409, "computer_off", "The computer is paused. Start it to open its files.")
    return WorkspaceFiles(power)


def _files_err(exc: Exception) -> HTTPException:
    from .workspace_files import FileError
    if isinstance(exc, HTTPException):
        return exc
    if isinstance(exc, FileError):
        return _err(exc.status, exc.code, exc.message)
    return _computer_err(exc, "files_unavailable")


@router.get("/api/computer/files")
async def computer_files(request: Request, path: str = "", hidden: bool = False, start: bool = False):
    """One folder of the workspace."""
    try:
        return await (await _files(request, start)).list(path, hidden)
    except Exception as exc:  # noqa: BLE001
        raise _files_err(exc) from exc


@router.get("/api/computer/files/stat")
async def computer_file_stat(request: Request, path: str, start: bool = False):
    """Is this file still there? Asked before a download, so a failure is a message and not a page of JSON."""
    from .workspace_files import public, why
    try:
        (item,) = await (await _files(request, start)).stat([path])
        if item["error"]:
            raise why(item["error"])
        return public(item)
    except Exception as exc:  # noqa: BLE001
        raise _files_err(exc) from exc


@router.get("/api/computer/files/preview")
async def computer_file_preview(request: Request, path: str, start: bool = False):
    """What a file is, and its first 256 KB when it is text."""
    try:
        return await (await _files(request, start)).preview(path)
    except Exception as exc:  # noqa: BLE001
        raise _files_err(exc) from exc


@router.get("/api/computer/files/download")
async def computer_file_download(request: Request, path: str, inline: bool = False):
    """A file as it is, or a folder as a zip archive, streamed from the computer."""
    from .workspace_files import content_type, disposition
    try:
        name, size, chunks = await (await _files(request)).open(path)
    except Exception as exc:  # noqa: BLE001
        raise _files_err(exc) from exc
    kind = content_type(name, True) if inline else ""
    headers = {"Content-Disposition": disposition(name, bool(kind)), "X-Accel-Buffering": "no"}
    if size is not None:
        headers["Content-Length"] = str(size)
    if kind == "image/svg+xml":
        # An SVG opened by itself is a document that can carry scripts.
        headers["Content-Security-Policy"] = "default-src 'none'; style-src 'unsafe-inline'; img-src data:; sandbox"
    return StreamingResponse(chunks, media_type=kind or content_type(name, False), headers=headers)


@router.post("/api/computer/start")
async def computer_start(request: Request):
    power = _power(request)
    try:
        return await power.ensure_running()
    except Exception as exc:  # noqa: BLE001
        raise _computer_err(exc, "computer_start_failed") from exc


@router.post("/api/computer/stop")
async def computer_stop(request: Request, force: bool = False):
    power = _power(request)
    try:
        return await power.stop(reason="manual", force=force)
    except Exception as exc:  # noqa: BLE001
        raise _err(502, "computer_stop_failed", f"{type(exc).__name__}: {str(exc)[:200]}") from exc


@router.post("/api/computer/browser/store")
async def computer_browser_store(request: Request):
    """Keep a copy of this machine's browser so the next one restores instead of downloading it."""
    power = _power(request)
    bundle = getattr(power, "browser_bundle", None)
    if bundle is None:
        raise _err(501, "browser_store_unsupported", "no browser store is configured")
    try:
        await power.ensure_running()
        return await bundle.save(power._shell)
    except Exception as exc:  # noqa: BLE001
        raise _computer_err(exc, "browser_store_failed") from exc


@router.post("/api/computer/replace")
async def computer_replace(request: Request):
    """Build a new sandbox for this computer, restoring the workspace and the browser from the drive.

    The cure for a machine that cannot be repaired in place — a full disk, a broken image, a
    provider state that never clears — without losing the task: the checkpoint is restored onto
    the new machine.
    """
    power = _power(request)
    if not hasattr(power, "replace"):
        raise _err(501, "computer_replace_unsupported", "this computer cannot be replaced")
    try:
        return await power.replace(reason="manual")
    except Exception as exc:  # noqa: BLE001
        raise _computer_err(exc, "computer_replace_failed") from exc


@router.post("/api/computer/restart")
async def computer_restart(request: Request):
    """Checkpoint, pause, resume: the same computer with a clean boot and its work intact."""
    power = _power(request)
    try:
        return await power.handover(reason="manual")
    except Exception as exc:  # noqa: BLE001
        raise _computer_err(exc, "computer_restart_failed") from exc


@router.get("/api/computer/tools")
async def computer_tools(request: Request):
    """The security toolset on the computer: what is installed, right now, measured in the sandbox."""
    power = _power(request)
    tools = getattr(power, "tools", None)
    if tools is None:
        return {"ok": False, "error": "tool provisioning is not configured"}
    try:
        await power.ensure_running()
        shell = getattr(power, "_shell", None)
        if shell is None:
            return {"ok": False, "error": "the computer is not attached"}
        return await tools.status(shell)
    except Exception as exc:  # noqa: BLE001
        raise _computer_err(exc, "computer_tools_failed") from exc


@router.post("/api/computer/tools/verify")
async def computer_tools_verify(request: Request):
    """Check the toolset now and repair it if anything is missing."""
    power = _power(request)
    if not hasattr(power, "ensure_tools"):
        return {"ok": False, "error": "tool provisioning is not configured"}
    try:
        return await power.ensure_tools()
    except Exception as exc:  # noqa: BLE001
        raise _computer_err(exc, "computer_tools_verify_failed") from exc


@router.post("/api/computer/tools/install")
async def computer_tools_install(request: Request):
    """Re-run the installer. Idempotent: on a provisioned machine this is a marker check."""
    power = _power(request)
    tools = getattr(power, "tools", None)
    if tools is None:
        return {"ok": False, "error": "tool provisioning is not configured"}
    try:
        await power.ensure_running()
        shell = getattr(power, "_shell", None)
        if shell is None:
            return {"ok": False, "error": "the computer is not attached"}
        return await tools.ensure(shell, getattr(power, "_boot", ""), force=True)
    except Exception as exc:  # noqa: BLE001
        raise _computer_err(exc, "computer_tools_install_failed") from exc


@router.get("/api/computer/usage")
async def computer_usage(request: Request):
    """Measured running time for this month, plus the configured idle window.

    OpenHands does not publish a billing figure through this API, so the number is what the app
    itself observed and it says so; it is never presented as a provider invoice.
    """
    power = _power(request)
    status = await power.status()
    measured_s = await power.ledger.seconds_this_month()
    return {"provider": "OpenHands sandbox", "state": status.get("state"),
            "running": status.get("state") == "ON", "sandbox": status.get("sandbox") or "",
            "agent_using": bool(status.get("agent_using")), "agent_connected": bool(status.get("agent_connected")),
            "last_activity": status.get("last_activity") or "",
            "hours_used": round(measured_s / 3600.0, 2), "usage_source": "measured by Blackthorn",
            "idle_stop_seconds": status.get("idle_stop_seconds"),
            "idle_stop_hours": status.get("idle_stop_hours"),
            "month": time.strftime("%Y-%m", time.gmtime()), "updated_at": int(time.time())}


# ---------------------------------------------------------------- computer: privacy
@router.get("/api/computer/privacy")
async def computer_privacy(request: Request):
    power = _power(request)
    return await power.privacy_status()


@router.post("/api/computer/privacy/verify")
async def computer_privacy_verify(request: Request):
    """Run the leak probes on the computer itself: direct egress, DNS, IPv6, kill-switch failover."""
    power = _power(request)
    try:
        return await power.privacy_verify()
    except Exception as exc:  # noqa: BLE001
        raise _err(502, "privacy_verify_failed", f"{type(exc).__name__}: {str(exc)[:200]}") from exc


@router.get("/api/health/dashboard")
async def health_dashboard(request: Request, refresh: bool = Query(False)):
    """Every row is a measurement on the machine, not a configuration file read back."""
    dash = getattr(svc(request), "dashboard", None)
    if dash is None:
        raise _err(503, "dashboard_unavailable", "the dashboard is not wired on this deployment")
    try:
        report = await dash.report(force=bool(refresh))
    except Exception as exc:  # noqa: BLE001
        raise _err(502, "dashboard_failed", f"{type(exc).__name__}: {str(exc)[:200]}") from exc
    report["markdown"] = dash.as_markdown(report.get("rows") or [])
    return report


@router.get("/api/computer/warp")
async def computer_warp(request: Request, probe: bool = Query(True)):
    """Cloudflare WARP: measured, never assumed. Nothing green without Cloudflare confirming it."""
    power = _power(request)
    warp = getattr(power, "warp", None)
    if warp is None:
        return {"state": "unconfigured", "verified": False,
                "reason": "this deployment has no WARP probe wired"}
    shell = getattr(power, "_shell", None)
    if shell is None or not probe:
        return warp.summary()
    try:
        return await warp.probe(shell)
    except Exception as exc:  # noqa: BLE001
        raise _err(502, "warp_probe_failed", f"{type(exc).__name__}: {str(exc)[:200]}") from exc


@router.post("/api/computer/privacy/rotate")
async def computer_privacy_rotate(request: Request):
    """Ask the chain for a new exit and report whether the public address actually changed."""
    power = _power(request)
    privacy = getattr(power, "privacy", None)
    if privacy is None or not hasattr(privacy, "rotate"):
        raise _err(503, "privacy_unavailable", "the privacy layer is not configured on this deployment")
    await power.ensure_running()
    shell = getattr(power, "_shell", None)
    if shell is None:
        raise _err(503, "computer_off", "the computer is not attached")
    power.note_activity("privacy_rotate")
    try:
        return await privacy.rotate(shell, reason="requested by the owner")
    except Exception as exc:  # noqa: BLE001
        raise _err(502, "privacy_rotate_failed", f"{type(exc).__name__}: {str(exc)[:200]}") from exc


@router.get("/api/computer/privacy/rotations")
async def computer_privacy_rotations(request: Request):
    privacy = getattr(_power(request), "privacy", None)
    if privacy is None or not hasattr(privacy, "rotation_history"):
        return {"rotations": []}
    return {"rotations": await privacy.rotation_history()}


@router.get("/api/computer/policy")
async def computer_policy(request: Request):
    """The security policy this computer is running, and whether it still matches."""
    power = _power(request)
    try:
        return await power.policy()
    except Exception as exc:  # noqa: BLE001
        raise _err(502, "policy_check_failed", f"{type(exc).__name__}: {str(exc)[:200]}") from exc


@router.post("/api/computer/policy/apply")
async def computer_policy_apply(request: Request):
    """Re-apply the policy. Idempotent: this is also how drift is repaired."""
    power = _power(request)
    try:
        return await power.policy(apply=True)
    except Exception as exc:  # noqa: BLE001
        raise _err(502, "policy_apply_failed", f"{type(exc).__name__}: {str(exc)[:200]}") from exc


class PrivacyModeBody(BaseModel):
    mode: Literal["direct", "vpn", "vpn+tor"]


@router.post("/api/computer/privacy/mode")
async def computer_privacy_mode(request: Request, body: PrivacyModeBody):
    power = _power(request)
    try:
        return await power.set_privacy_mode(body.mode)
    except Exception as exc:  # noqa: BLE001
        raise _err(502, "privacy_mode_failed", f"{type(exc).__name__}: {str(exc)[:200]}") from exc


# ----------------------------------------------------------------- computer session
@router.get("/api/computer/session")
async def computer_session(request: Request):
    """Computer session state for the operator: power, workspace, checkpoint and privacy."""
    power = svc(request).power
    if power is None:
        return {"provider": "OpenHands sandbox", "session": {"state": "OFF", "error": "unconfigured"}}
    try:
        session = await power.lifecycle_snapshot()
    except Exception as exc:  # noqa: BLE001
        session = {"error": type(exc).__name__}
    out: Dict[str, Any] = {"provider": "OpenHands sandbox", "session": session}
    try:
        out["privacy"] = await power.privacy_status()
    except Exception as exc:  # noqa: BLE001
        out["privacy"] = {"applied": False, "error": type(exc).__name__}
    return out


@router.post("/api/computer/checkpoint")
async def computer_checkpoint(request: Request):
    """Durability barrier: publish the workspace snapshot that a replacement sandbox restores."""
    try:
        result = await svc(request).computer.call("/computer/checkpoint", {}, timeout=230.0,
                                                  idempotent=False)
    except ToolError as exc:
        raise _err(502, "checkpoint_failed",
                   "Checkpoint failed: " + (str(getattr(exc, "message", "") or exc) or "the computer did not confirm it")) from exc
    if not result.get("ok"):
        raise _err(502, "checkpoint_failed", str(result.get("error") or "Checkpoint not published")[:160])
    return result


# --------------------------------------------------------------- Kaggle GPU model
# The model Blackthorn serves itself. Every answer here is measured, not assumed: the probe is a
# real round-trip to the endpoint, and the test route is a real streaming completion.
def _kaggle(request: Request) -> Any:
    gpu = getattr(svc(request), "gpu", None)
    if gpu is None:
        raise _err(503, "kaggle_unconfigured", "No Kaggle endpoint is configured on this server.")
    return gpu


@router.get("/api/kaggle/status")
async def kaggle_status(request: Request):
    """Connection state, latency, power, idle policy and measured weekly usage, in one call."""
    return await _kaggle(request).panel()


@router.get("/api/gpu/status")
async def gpu_status(request: Request):
    """Backwards-compatible alias for the panel that used to manage the GPU kernel."""
    return await _kaggle(request).panel()


class ColabConnectBody(BaseModel):
    label: str = ""


class ColabCodeBody(BaseModel):
    code: str = ""


class ColabActivateBody(BaseModel):
    gpu: str = "T4"


class ColabServeBody(BaseModel):
    hf_token: str = ""


class ColabRegisterBody(BaseModel):
    url: str
    model: str = ""


def _colab(request: Request) -> Any:
    manager = getattr(svc(request), "colab", None)
    if manager is None:
        raise _err(503, "colab_unavailable", "Colab account management is not configured.")
    return manager


@router.get("/api/colab/accounts")
async def colab_accounts(request: Request):
    """Connected Colab accounts. OAuth tokens never leave the server."""
    try:
        return await _colab(request).summary()
    except ColabError as exc:
        raise _err(409, exc.code, exc.message) from exc


@router.post("/api/colab/connect")
async def colab_connect(request: Request, body: ColabConnectBody):
    """Start the official CLI's OAuth flow and return the URL to show the user."""
    try:
        account = await _colab(request).connect(body.label)
    except ColabError as exc:
        raise _err(409, exc.code, exc.message) from exc
    except Exception as exc:  # noqa: BLE001
        raise _err(502, "colab_connect_failed", f"{type(exc).__name__}: {exc}") from exc
    return {"account": account}


@router.post("/api/colab/connect/{account_id}/code")
async def colab_submit_code(request: Request, account_id: str, body: ColabCodeBody):
    """Exchange the pasted Google authorization code for a durable Colab token."""
    try:
        account = await _colab(request).submit_code(account_id, body.code)
    except ColabError as exc:
        raise _err(409, exc.code, exc.message) from exc
    except Exception as exc:  # noqa: BLE001
        raise _err(502, "colab_code_failed", f"{type(exc).__name__}: {exc}") from exc
    return {"account": account}


@router.delete("/api/colab/accounts/{account_id}")
async def colab_remove(request: Request, account_id: str):
    try:
        return await _colab(request).remove(account_id)
    except ColabError as exc:
        raise _err(404, exc.code, exc.message) from exc


@router.post("/api/colab/accounts/{account_id}/activate")
async def colab_activate(request: Request, account_id: str, body: ColabActivateBody):
    """Create a GPU runtime for one account and stop any other active runtime."""
    try:
        return {"account": await _colab(request).activate(account_id, body.gpu)}
    except ColabError as exc:
        raise _err(409, exc.code, exc.message) from exc
    except Exception as exc:  # noqa: BLE001
        raise _err(502, "colab_activate_failed", f"{type(exc).__name__}: {exc}") from exc


@router.post("/api/colab/accounts/{account_id}/serve")
async def colab_serve(request: Request, account_id: str, body: ColabServeBody):
    """Start llama.cpp in the background; the account's runtime status carries the URL."""
    try:
        return {"account": await _colab(request).serve(account_id, body.hf_token)}
    except ColabError as exc:
        raise _err(409, exc.code, exc.message) from exc
    except Exception as exc:  # noqa: BLE001
        raise _err(502, "colab_serve_failed", f"{type(exc).__name__}: {exc}") from exc


@router.post("/api/colab/accounts/{account_id}/register")
async def colab_register(request: Request, account_id: str, body: ColabRegisterBody):
    """Attach an already-running OpenAI-compatible endpoint to an account."""
    try:
        return {"account": await _colab(request).register(account_id, body.url, body.model)}
    except ColabError as exc:
        raise _err(409, exc.code, exc.message) from exc


@router.post("/api/colab/accounts/{account_id}/stop")
async def colab_stop(request: Request, account_id: str):
    try:
        return {"account": await _colab(request).stop(account_id)}
    except ColabError as exc:
        raise _err(404, exc.code, exc.message) from exc


@router.get("/api/gpu/usage")
async def gpu_usage(request: Request):
    """Weekly GPU hours: measured consumption, labelled allowance, live session length."""
    return await _kaggle(request).usage()


class GPUSettingsBody(BaseModel):
    idle_minutes: Optional[int] = Field(default=None, ge=1, le=600)
    weekly_hours: Optional[float] = Field(default=None, ge=1, le=200)


@router.patch("/api/gpu/settings")
async def gpu_update_settings(request: Request, body: GPUSettingsBody):
    """Change the idle window (how long an unused GPU keeps running) or the weekly allowance."""
    gpu = _kaggle(request)
    try:
        settings = await gpu.update_settings(idle_minutes=body.idle_minutes, weekly_hours=body.weekly_hours)
    except Exception as exc:  # noqa: BLE001
        raise _err(422, getattr(exc, "code", "gpu_bad_settings"),
                   getattr(exc, "message", f"{type(exc).__name__}: {exc}")) from exc
    return {"settings": settings, "status": await gpu.status()}


@router.post("/api/gpu/start")
async def gpu_start(request: Request):
    """Turn the GPU on: clear any stop order and run the kernel if it is not serving."""
    gpu = _kaggle(request)
    try:
        result = await gpu.start()
    except Exception as exc:  # noqa: BLE001
        raise _err(502, getattr(exc, "code", "gpu_start_failed"),
                   getattr(exc, "message", f"{type(exc).__name__}: {exc}")) from exc
    return {**result, "panel": await gpu.panel()}


@router.post("/api/gpu/reset")
async def gpu_reset(request: Request):
    """Delete a kernel stuck in Kaggle's queue; the next start pushes a clean version."""
    gpu = _kaggle(request)
    try:
        result = await gpu.reset()
    except Exception as exc:  # noqa: BLE001
        raise _err(502, getattr(exc, "code", "gpu_reset_failed"),
                   getattr(exc, "message", f"{type(exc).__name__}: {exc}")) from exc
    return {**result, "panel": await gpu.panel()}

@router.post("/api/gpu/stop")
async def gpu_stop(request: Request, force: bool = False):
    """Turn the GPU off. A kernel that is working is not stopped unless ``force`` says so."""
    gpu = _kaggle(request)
    try:
        result = await gpu.stop(force=force)
    except Exception as exc:  # noqa: BLE001
        raise _err(409, getattr(exc, "code", "gpu_stop_failed"),
                   getattr(exc, "message", f"{type(exc).__name__}: {exc}")) from exc
    return {**result, "panel": await gpu.panel()}


def _kernel_token_ok(request: Request, gpu: Any) -> bool:
    header = request.headers.get("authorization") or ""
    token = header[7:].strip() if header.lower().startswith("bearer ") else ""
    return bool(gpu.kernel_token) and token == gpu.kernel_token


@router.post("/api/gpu/register")
async def gpu_register(request: Request):
    """A kernel that is serving Qwen announces its tunnel (authenticated with the GPU token)."""
    gpu = _kaggle(request)
    if not _kernel_token_ok(request, gpu):
        raise _err(401, "gpu_bad_token", "This kernel is not authorised to register.")
    body = await request.json()
    body = body if isinstance(body, dict) else {}
    if not str(body.get("base_url") or "").startswith("http"):
        raise _err(400, "gpu_bad_url", "The kernel must report the public URL it is serving on.")
    return await gpu.register(base_url=str(body["base_url"]), session=str(body.get("session") or ""))


@router.post("/api/gpu/heartbeat")
async def gpu_heartbeat(request: Request):
    """The kernel asks whether to stop. A busy kernel is never told to stop."""
    gpu = _kaggle(request)
    if not _kernel_token_ok(request, gpu):
        raise _err(401, "gpu_bad_token", "This kernel is not authorised to heartbeat.")
    body = await request.json()
    body = body if isinstance(body, dict) else {}
    return await gpu.heartbeat(busy=bool(body.get("busy")), base_url=str(body.get("base_url") or ""),
                               phase=str(body.get("phase") or ""))


@router.post("/api/direct/announce")
async def direct_announce(request: Request):
    """The kernel publishes its URL here and asks whether to keep running.

    This is the stop channel for the notebook that actually serves Qwen: it polls every 30 s, so an
    idle stop or an operator switch reaches the GPU without anyone touching Kaggle.
    """
    gpu = _kaggle(request)
    key = request.headers.get("x-runtime-key") or ""
    if not gpu.kernel_token or key != gpu.kernel_token:
        raise _err(401, "gpu_bad_token", "This kernel is not authorised to announce.")
    body = await request.json()
    body = body if isinstance(body, dict) else {}
    if str(body.get("url") or "").startswith("http"):
        await gpu.register(base_url=str(body["url"]))
    order = await gpu.heartbeat(busy=False)
    return {"ok": True, "stop": bool(order.get("stop")), "reason": order.get("reason", "")}


@router.post("/api/kaggle/recover")
async def kaggle_recover(request: Request):
    """Probe, and re-run the kernel if the endpoint is not answering."""
    gpu = _kaggle(request)
    try:
        return await gpu.ensure()
    except Exception as exc:  # noqa: BLE001
        raise _err(502, "kaggle_recover_failed", f"{type(exc).__name__}: {str(exc)[:200]}") from exc


class KaggleTestBody(BaseModel):
    prompt: str = Field(default="Reply with exactly: OK", max_length=400)
    max_tokens: int = Field(default=512, ge=1, le=2048)


@router.post("/api/kaggle/test")
async def kaggle_test(request: Request, body: Optional[KaggleTestBody] = None):
    """One real streamed completion, timed end to end (first token, total, tokens, tool calls)."""
    gpu = _kaggle(request)
    body = body or KaggleTestBody()
    state = await gpu.health()
    if not state.get("ok"):
        raise _err(502, "kaggle_unreachable", str(state.get("error") or state.get("status") or "offline"))
    headers = {"Content-Type": "application/json", "Accept": "text/event-stream",
               "ngrok-skip-browser-warning": "1"}
    if gpu.key:
        headers["Authorization"] = f"Bearer {gpu.key}"
    payload = {"model": gpu.model, "stream": True, "max_tokens": body.max_tokens,
               "messages": [{"role": "user", "content": body.prompt}]}
    started = time.monotonic()
    ttft = None
    text: List[str] = []
    tool_calls = 0
    try:
        async with svc(request).http.stream("POST", f"{gpu.url}/chat/completions", headers=headers,
                                            json=payload, timeout=httpx.Timeout(180.0, connect=20.0)) as resp:
            if resp.status_code >= 400:
                detail = (await resp.aread()).decode("utf-8", "replace")[:200]
                raise _err(502, "kaggle_test_failed", f"HTTP {resp.status_code}: {detail}")
            async for line in resp.aiter_lines():
                line = (line or "").strip()
                if not line.startswith("data:"):
                    continue
                piece = line[5:].strip()
                if not piece or not piece.startswith("{"):
                    continue
                try:
                    event = json.loads(piece)
                except ValueError:
                    continue
                delta = ((event.get("choices") or [{}])[0] or {}).get("delta") or {}
                if delta.get("tool_calls"):
                    tool_calls += 1
                if delta.get("content"):
                    if ttft is None:
                        ttft = int((time.monotonic() - started) * 1000)
                    text.append(str(delta["content"]))
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise _err(502, "kaggle_test_failed", f"{type(exc).__name__}: {str(exc)[:200]}") from exc
    total = int((time.monotonic() - started) * 1000)
    answer = "".join(text).strip()
    return {"ok": bool(answer) or tool_calls > 0, "model": gpu.model, "url": gpu.url,
            "ttft_ms": ttft, "total_ms": total, "chars": len(answer), "tool_calls": tool_calls,
            "answer": answer[:400]}
