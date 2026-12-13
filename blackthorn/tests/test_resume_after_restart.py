"""A task a restart cut off is continued, not left as a dead row.

The owner's words: "the AI agent gets cut out and stop". A run lives inside the process, so a
deploy or a restart ends it mid-task. The conversation, the plan and every tool result survive in
the store, so the restart can carry on instead of asking the user to notice and retype.
"""

from __future__ import annotations

import json
import time

import httpx

from blackthorn.resume import RESUME_TEXT


async def _resume(stack):
    """Ask the app to resume (it creates the run on its own loop, as the startup hook does)."""
    async with httpx.AsyncClient(timeout=60) as client:
        resp = await client.post(f"{stack.url}/api/chat/resume")
        assert resp.status_code == 200, resp.text
        return resp.json().get("resumed") or []


async def _cut_session(stack, *, age_s: int = 0, status: str = "interrupted", tail_user: bool = False):
    """A session whose newest answer never finished."""
    begin = await stack.services.store.begin_turn(None, "Scan the target and report.", model="test/model",
                                                  history_limit=12)
    await stack.services.store.update_assistant(
        begin["assistant_uid"], text="Both targets have", status="streaming",
        parts=[{"type": "tool", "name": "run_command", "status": "ok", "output": "HTTP/2 404"}])
    await stack.services.store.finish_session_activity(begin["session_id"])
    if status != "streaming":
        await stack.services.store.sweep_interrupted(begin["session_id"])
    if age_s:
        # backdate the row so the age guard can be exercised
        await stack.services.store.db.query(
            "UPDATE messages SET timestamp = ? WHERE message_uid = ?",
            [time.time() - age_s, begin["assistant_uid"]])
        await stack.services.store.db.query(
            "UPDATE sessions SET last_activity_at = ? WHERE id = ?",
            [time.time() - age_s, begin["session_id"]])
    if tail_user:
        await stack.services.store.db.query(
            "INSERT INTO messages (session_id, role, content, timestamp, active, _compressed_summary, "
            "message_uid, finish_reason) VALUES (?, 'user', 'never mind, do something else', ?, 1, 0, ?, 'stop')",
            [begin["session_id"], time.time(), "m-later-user"])
    return begin


async def test_a_cut_task_is_continued_after_the_restart(stack):
    begin = await _cut_session(stack)
    stack.backend.queue([*__import__("blackthorn.tests.fakes", fromlist=["say"]).say("Continuing the scan.")],
                        [*__import__("blackthorn.tests.fakes", fromlist=["say"]).say("Done.")])
    resumed = await _resume(stack)
    assert resumed == [begin["session_id"]], resumed

    messages = await stack.services.store.get_messages(begin["session_id"])
    texts = [m.get("content") or "" for m in messages]
    assert any(t.startswith("[automatic resume]") for t in texts), texts
    # The cut answer is still there: the continuation adds to the record, it does not rewrite it.
    assert any(m.get("content") == "Both targets have" for m in messages)
    # The model was actually asked to continue.
    assert stack.backend.requests, "no model request was made for the resumed task"


async def test_a_session_the_user_already_moved_on_from_is_left_alone(stack):
    begin = await _cut_session(stack, tail_user=True)
    resumed = await _resume(stack)
    assert resumed == []
    messages = await stack.services.store.get_messages(begin["session_id"])
    assert not any((m.get("content") or "").startswith("[automatic resume]") for m in messages)


async def test_an_old_cut_task_is_not_resumed_hours_later(stack):
    begin = await _cut_session(stack, age_s=3 * 3600)
    resumed = await _resume(stack)
    assert resumed == []


async def test_a_session_is_not_resumed_twice_in_a_row(stack, monkeypatch):
    from blackthorn import resume as resume_mod

    begin = await _cut_session(stack)
    say = __import__("blackthorn.tests.fakes", fromlist=["say"]).say
    stack.backend.queue([*say("Continuing.")], [*say("Continuing again.")])
    first = await _resume(stack)
    assert first == [begin["session_id"]]

    # Simulate the second restart finding the same session still cut, without waiting for it.
    monkeypatch.setattr(resume_mod, "MAX_PER_SESSION", 1)
    second = await _resume(stack)
    assert second == []


async def test_the_resume_budget_is_spent_it_does_not_grow_forever(stack):
    begin = await _cut_session(stack)
    await stack.services.store.set_setting("bt_autoresume:" + begin["session_id"],
                                           json.dumps({"count": 2, "at": time.time()}))
    say = __import__("blackthorn.tests.fakes", fromlist=["say"]).say
    stack.backend.queue([*say("Continuing.")])
    assert await _resume(stack) == []


def test_a_shutdown_is_not_a_user_cancel():
    """A deploy cancels the task; that must be recorded as interrupted so it can be continued."""
    import asyncio
    from blackthorn.runs import RunManager

    async def scenario():
        runs = RunManager()
        run = runs.create("studio-x", "m-x")
        run.task = asyncio.ensure_future(asyncio.sleep(30))
        await runs.shutdown()
        return run

    run = asyncio.run(scenario())
    assert run.closing is True, "shutdown must be distinguishable from a user cancel"
    assert run.cancel_event.is_set()


async def test_the_startup_hook_always_records_that_it_ran(stack):
    """Live, the hook never ran and nothing said so; it now records its own start."""
    from blackthorn import resume as resume_mod

    resume_mod.LAST["hook_at"] = 0.0
    await resume_mod.resume_after_restart(stack.services, delays=(0.0,))
    assert resume_mod.LAST["hook_at"] > 0, resume_mod.LAST


async def test_a_candidate_that_failed_is_retried_and_not_dropped(stack, monkeypatch):
    """Live, the second cut task failed with SQLITE_BUSY and was never looked at again."""
    from blackthorn import resume as resume_mod

    begin = await _cut_session(stack)
    calls = {"n": 0}
    real = resume_mod.resume_orphaned_turns

    async def flaky(services):
        calls["n"] += 1
        if calls["n"] == 1:
            resume_mod.LAST.update({"at": 1.0, "candidates": [begin["session_id"]],
                                    "resumed": [], "errors": ["busy"]})
            return []
        return await real(services)

    monkeypatch.setattr(resume_mod, "resume_orphaned_turns", flaky)
    say = __import__("blackthorn.tests.fakes", fromlist=["say"]).say
    stack.backend.queue([*say("Continuing.")])
    await resume_mod.resume_after_restart(stack.services, delays=(0.0, 0.0))
    assert calls["n"] >= 2, "a pending candidate was not retried"
