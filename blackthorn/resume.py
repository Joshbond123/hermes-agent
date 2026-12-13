"""Continue a task that a server restart cut off.

The defect this closes, seen from the outside: *"the AI agent gets cut out and stops"*. A run is a
background task inside this process, so a deploy, a crash or a free-tier restart ends it where it
stands. The store is then left with an assistant row in ``streaming``; the next page load sweeps it
to ``interrupted`` and that is where the task died - the user had to notice, retype, and hope.

Nothing about the task was actually lost: the conversation, the plan and every tool result already
written are in the store. So the restart continues the task itself, in the same session, with a
message that says plainly what happened. It is bounded: only recent cut turns, two sessions per
start, two resumptions per session per half hour, never a session that already has a live run, and
never on top of a message the user sent afterwards.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any, Dict, List, Optional, Sequence

log = logging.getLogger(__name__)

# A cut turn older than this is history, not work in progress. Resuming a day-old task because the
# process restarted would be a surprise, not a rescue.
MAX_AGE_S = 45 * 60
# Bounds. Two sessions per start keeps a restart from turning into a stampede of model requests;
# two resumptions per session per window stops a crash loop from looping with it.
MAX_SESSIONS = 2
MAX_PER_SESSION = 2
WINDOW_S = 30 * 60

RESUME_TEXT = (
    "[automatic resume] My previous response was cut off because the server restarted while I was "
    "working. Continue the same task from where it stopped. Every tool result above is real: do not "
    "repeat a step whose result you can already see, and do not re-announce a plan you already "
    "started. If you need a result that is missing, run only that step."
)


# What the last sweep saw and did. Exposed by GET /api/chat/resume so "why did nothing resume?"
# has an answer that does not require reading the host's logs (this deployment cannot).
LAST: Dict[str, Any] = {"hook_at": 0.0, "at": 0.0, "candidates": [], "resumed": [], "errors": []}


def _resume_key(session_id: str) -> str:
    return "bt_autoresume:" + session_id


async def _resume_budget_ok(store: Any, session_id: str) -> bool:
    """Has this session already been resumed too often, too recently?"""
    try:
        raw = await store.get_setting(_resume_key(session_id))
        data = json.loads(raw) if raw else {}
    except Exception:  # noqa: BLE001 - an unreadable budget is spent, not free
        return False
    if not isinstance(data, dict):
        return True
    at = float(data.get("at") or 0)
    count = int(data.get("count") or 0)
    if time.time() - at > WINDOW_S:
        return True
    return count < MAX_PER_SESSION


async def _note_resume(store: Any, session_id: str) -> None:
    try:
        raw = await store.get_setting(_resume_key(session_id))
        data = json.loads(raw) if raw else {}
        if not isinstance(data, dict) or time.time() - float(data.get("at") or 0) > WINDOW_S:
            data = {"count": 0}
        data["count"] = int(data.get("count") or 0) + 1
        data["at"] = time.time()
        await store.set_setting(_resume_key(session_id), json.dumps(data))
    except Exception as exc:  # noqa: BLE001 - bookkeeping must not stop the rescue
        log.debug("resume budget write failed: %s", type(exc).__name__)


async def _cut_sessions(store: Any, limit: int = 12) -> List[Dict[str, Any]]:
    """Sessions whose newest message is an assistant row that never finished."""
    out: List[Dict[str, Any]] = []
    try:
        sessions = await store.list_sessions(archived=False, q="", limit=limit)
    except Exception as exc:  # noqa: BLE001
        log.warning("resume: could not list sessions: %s", type(exc).__name__)
        return []
    now = time.time()
    for row in sessions or []:
        sid = str(row.get("id") or "")
        if not sid:
            continue
        updated = float(row.get("updated_at") or 0)
        if updated and now - updated > MAX_AGE_S:
            continue
        try:
            messages = await store.get_messages(sid, limit=6)
        except Exception:  # noqa: BLE001 - one unreadable session must not stop the sweep
            continue
        if not messages:
            continue
        last = messages[-1]
        if last.get("role") != "assistant":
            continue
        status = str(last.get("status") or "")
        if status not in ("streaming", "interrupted"):
            continue
        out.append({"id": sid, "created_at": float(last.get("created_at") or 0), "model": str(row.get("model") or "")})
    out.sort(key=lambda r: r["created_at"], reverse=True)
    return out


async def resume_orphaned_turns(services: Any, *, now: Optional[float] = None) -> List[str]:
    """Start the continuation for each task a restart cut off. Returns the session ids resumed.

    ``services`` is the app's service container: it needs ``store``, ``runs``, ``resolver``,
    ``settings`` and ``deps()`` - the same objects the streaming endpoint uses.
    """
    from .agent import AgentRun
    from .tools import TaskBoard
    from . import prompts

    store, runs = services.store, services.runs
    resumed: List[str] = []
    LAST.update({"at": time.time(), "candidates": [], "resumed": [], "errors": []})
    candidates = await _cut_sessions(store)
    LAST["candidates"] = [c["id"] for c in candidates]
    for candidate in candidates:
        if len(resumed) >= MAX_SESSIONS:
            break
        sid = candidate["id"]
        try:
            if runs.live_for_session(sid):
                continue
            if not await _resume_budget_ok(store, sid):
                log.info("resume: %s has already been resumed recently; leaving it to the user", sid)
                continue
            model = candidate.get("model") or ""
            route = await services.resolver.get(model=model)
            system = prompts.system_prompt(await services.user_prompt(), await services.memories())
            begin = await store.begin_turn(sid, RESUME_TEXT, model=route.model,
                                           history_limit=services.settings.history_messages)
            board = await TaskBoard.load(store, sid)
            run = runs.create(sid, begin["assistant_uid"])
            run.emit("run.start", run_id=run.id, session_id=sid, assistant_id=begin["assistant_uid"],
                     user_id=begin.get("user_uid"), model=route.model, session=begin["session"],
                     created=True, resumed=True)
            run.emit("notice", level="info",
                     text=("The previous response was cut off by a server restart; the task is "
                           "continuing from where it stopped."))
            agent = AgentRun(run, services.deps(), system=system, history=begin["history"],
                             user_message=RESUME_TEXT, model=route.model, turns=begin.get("turns"),
                             board=board, resume_hint="Continue the interrupted task; do not repeat "
                                                      "steps whose results are already recorded.")
            run.agent = agent
            run.task = asyncio.create_task(agent.execute(), name=f"blackthorn-resume-{run.id}")
            await _note_resume(store, sid)
            resumed.append(sid)
            log.warning("resume: continuing the interrupted task in %s", sid)
        except Exception as exc:  # noqa: BLE001 - a rescue that fails must stay quiet
            log.warning("resume: %s could not be continued: %s: %s", sid, type(exc).__name__, str(exc)[:160])
            LAST["errors"].append(f"{sid}: {type(exc).__name__}: {str(exc)[:200]}")
    LAST["resumed"] = list(resumed)
    return resumed


async def resume_after_restart(services: Any, *, delays: Sequence[float] = (20.0, 70.0, 160.0)) -> List[str]:
    """The startup hook: continue what a restart cut off, retrying while the app warms up.

    One shot at +20s was not enough on the live service: the first sweep ran before the route
    resolver could answer, the per-session failure was caught (a rescue must never crash startup),
    and the task sat there interrupted with no second chance. The sweep now retries a few times,
    and stops as soon as there is nothing left to continue.
    """
    LAST["hook_at"] = time.time()
    resumed: List[str] = []
    waited = 0.0
    for target in delays:
        await asyncio.sleep(max(0.0, float(target) - waited))
        waited = float(target)
        try:
            resumed = await resume_orphaned_turns(services)
        except Exception as exc:  # noqa: BLE001 - a failed rescue is reported, never fatal
            log.warning("resume: startup sweep failed: %s: %s", type(exc).__name__, str(exc)[:160])
            resumed = []
        try:
            await services.store.set_setting("bt_resume_last", json.dumps(LAST))
        except Exception:  # noqa: BLE001 - bookkeeping only
            pass
        pending = [c for c in LAST.get("candidates") or [] if c not in resumed]
        if not pending:
            return resumed
        # A candidate can fail for a reason that outlives one attempt - the live service answered
        # "database is locked [SQLITE_BUSY]" when two resumes started together - so the next attempt
        # looks at everything still pending, not only at "did the first pass resume anything".
        log.info("resume: %d candidate(s) still pending after attempt at +%ss", len(pending), int(target))
    return resumed
