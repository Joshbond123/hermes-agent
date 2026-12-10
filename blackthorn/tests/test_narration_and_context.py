"""Regressions for the narration loop and for context compaction in long tasks.

Reported behaviour: the model wrote "Let me run the listing." as if it were its answer, repeated
that indefinitely, and a long task lost every earlier tool result as soon as it outgrew a 16k
budget that was applied to every model. These tests run the real agent loop over real HTTP/SSE
against the scripted model backend, plus direct tests of the shrinking logic.
"""

import copy

from blackthorn import prompts
from blackthorn.prompts import estimate_messages, shrink_tool_messages
from blackthorn.route import DEFAULT_MODEL, RouteResolver, model_options
from .fakes import call, finish, say

LIST = "List the files in the project directory and tell me what you find."
LONG = "Run the commands echo step 1 to echo step 8 on the computer, one at a time."


def sh(cmd: str, cid: str):
    return call("run_command", {"command": cmd}, cid=cid)


async def session_messages(stack, sid):
    import httpx
    async with httpx.AsyncClient() as c:
        r = await c.get(f"{stack.url}/api/chat/sessions/{sid}")
    assert r.status_code == 200, r.text
    return r.json()


# ------------------------------------------------------------------------- narration: an update, never the answer
async def test_a_step_announcement_is_an_execution_update_not_the_answer(stack):
    stack.backend.queue([*say("Let me list the files."), sh("ls", "c1"), finish("tool_calls")])
    stack.backend.queue([*say("There are three files."), finish("stop")])
    out = await stack.stream({"message": LIST})
    assert [m["role"] for m in out.of("text.role")] == ["update"]
    data = await session_messages(stack, out.session_id)
    assistant = data["messages"][-1]
    # The stored answer is the answer. The narration stays visible in the trajectory, labelled.
    assert assistant["content"] == "There are three files."
    texts = [p for p in assistant["parts"] if p["type"] == "text"]
    assert [(p.get("role", "answer"), p["text"]) for p in texts] == [
        ("update", "Let me list the files."), ("answer", "There are three files.")]


async def test_reasoning_is_never_streamed_as_text(stack):
    from .fakes import think
    stack.backend.queue([think("I should list the files first, then read each one."), *say("Here is the answer."), finish("stop")])
    out = await stack.stream({"message": "What is in the project?"})
    assert out.text == "Here is the answer."
    assert "I should list" not in "".join(str(e) for e in out.events)


# ------------------------------------------------------------------------- narration without a tool call: bounded
async def test_after_one_correction_the_tool_call_is_made_and_the_task_completes(stack):
    stack.backend.queue([*say("Let me list the files."), finish("stop")])
    stack.backend.queue([sh("ls", "c1"), finish("tool_calls")])
    stack.backend.queue([*say("There are three files."), finish("stop")])
    out = await stack.stream({"message": LIST})
    assert [t["name"] for t in out.of("tool.start")] == ["run_command"]
    assert out.end["status"] == "stop" and out.end["tool_calls"] == 1
    assert "There are three files." in out.text
    assert any("no tool ran" in n["text"] for n in out.of("notice"))


async def test_the_same_announcement_twice_ends_the_run_instead_of_looping(stack):
    for _ in range(8):
        stack.backend.queue([*say("Let me run the listing."), finish("stop")])
    out = await stack.stream({"message": LIST})
    assert len(stack.backend.requests) == 2, "the same announcement again must stop the run, not be answered again"
    assert out.of("tool.start") == []                      # nothing ran, and nothing is claimed to have run
    data = await session_messages(stack, out.session_id)
    assert data["messages"][-1]["content"].startswith("I stopped here")   # the narration is not the answer
    assert data["messages"][-1]["content"].count("Let me run the listing.") == 0
    assert all(p.get("role") == "update" for p in data["messages"][-1]["parts"] if "Let me run the listing." in p.get("text", ""))
    assert any("describing the next step" in n["text"] for n in out.of("notice"))
    assert out.end["status"] == "stop"
    

async def test_different_announcements_are_bounded_to_two_corrections(stack):
    for text in ("Let me run the listing.", "Let me list the files.", "Let me check the veilweave directory.",
                 "Now I will inspect the folder."):
        stack.backend.queue([*say(text), finish("stop")])
    out = await stack.stream({"message": LIST})
    assert len(stack.backend.requests) == 3                # two corrections, then a plain stop
    assert out.end["status"] == "stop"
    assert out.of("tool.start") == []
    data = await session_messages(stack, out.session_id)
    updates = [p for p in data["messages"][-1]["parts"] if p["type"] == "text" and p.get("role") == "update"]
    assert len(updates) == 3                               # every announcement is kept, labelled as an update
    assert data["messages"][-1]["content"].startswith("I stopped here")


async def test_a_real_answer_that_starts_with_a_common_word_is_not_treated_as_narration(stack):
    answer = "Now that the listing has been checked: the directory holds three files, a.txt, b.txt and c.txt."
    stack.backend.queue([*say(answer), finish("stop")])
    out = await stack.stream({"message": "What did the earlier listing of the directory contain? Answer from memory."})
    assert len(stack.backend.requests) == 1 and out.end["status"] == "stop"
    assert out.text == answer and out.of("text.role") == []


# ------------------------------------------------------------------------- compaction: only under real pressure
def _group(cid: str, size: int):
    return [{"role": "assistant", "content": "",
             "tool_calls": [{"id": cid, "type": "function",
                             "function": {"name": "run_command", "arguments": "{\"command\": \"ls\"}"}}]},
            {"role": "tool", "tool_call_id": cid, "content": "A" * size}]


def _conversation(sizes):
    messages = [{"role": "system", "content": "S" * 320}, {"role": "user", "content": "U" * 320}]
    for i, size in enumerate(sizes):
        messages += _group(f"c{i}", size)
    return messages


def _outputs(messages):
    return [m["content"] for m in messages if m.get("role") == "tool"]


def test_a_small_overflow_clips_the_oldest_result_and_keeps_every_other_result_whole():
    messages = _conversation([4000, 4000, 4000])
    budget = estimate_messages(messages) - 400             # about 1,300 characters over
    before = _outputs(messages)
    assert shrink_tool_messages(messages, budget)
    assert estimate_messages(messages) <= budget
    after = _outputs(messages)
    assert after[0] != prompts.STUB and "middle of this tool output removed" in after[0]
    assert after[0].startswith("A" * 600) and after[0].endswith("A" * 900)   # head and tail are kept
    assert after[1:] == before[1:]


def test_results_are_given_up_oldest_first_and_only_as_far_as_needed():
    messages = _conversation([4000, 4000, 4000, 4000])
    budget = estimate_messages(messages) - 1500            # one clip is not enough, two stubs are more than needed
    before = _outputs(messages)
    assert shrink_tool_messages(messages, budget)
    assert estimate_messages(messages) <= budget
    after = _outputs(messages)
    assert after[0] == prompts.STUB                         # the oldest goes first
    assert after[1] != prompts.STUB and "middle of this tool output removed" in after[1]
    assert after[2:] == before[2:]                          # the newest two were never touched


def test_a_conversation_within_its_budget_is_left_untouched():
    messages = _conversation([4000, 4000])
    snapshot = copy.deepcopy(messages)
    assert shrink_tool_messages(messages, estimate_messages(messages))
    assert messages == snapshot


def test_each_model_is_planned_with_its_own_documented_window(monkeypatch):
    monkeypatch.delenv("BLACKTHORN_MODEL", raising=False)
    windows = {o.key: o.context_window for o in model_options()}
    assert windows[DEFAULT_MODEL] == 262_144                # NVIDIA Nemotron 3 Ultra, native context
    assert windows["freellm/free-ai"] == 32_768
    assert 0 in windows.values(), "a window that is not documented is never guessed"


async def test_the_route_carries_the_model_window_to_the_agent(monkeypatch):
    monkeypatch.setenv("NVIDIA_API_KEY", "test-key")
    assert (await RouteResolver().get(model=DEFAULT_MODEL)).context_window == 262_144
    assert (await RouteResolver().get(model="freellm/free-ai")).context_window == 32_768


def _queue_long_task(stack, count=8):
    stack.backend.exec_output = "0123456789abcdef\n" * 600                 # ~10k characters per result
    for n in range(1, count + 1):
        stack.backend.queue([sh(f"echo step {n}", f"c{n}"), finish("tool_calls")])
    stack.backend.queue([*say(f"All {count} commands ran."), finish("stop")])


async def test_a_long_task_with_large_outputs_is_not_compacted_on_a_large_window_model(stack):
    _queue_long_task(stack, 8)
    out = await stack.stream({"message": LONG})
    assert out.end["status"] == "stop", out.end
    assert out.of("internal.compaction") == [], "80k characters is far inside a 262,144-token window"
    assert len(stack.backend.requests) == 9 and out.end["tool_calls"] == 8
    sent = [c["body"]["command"] for c in stack.backend.computer_calls if c["name"] == "exec"]
    assert sent == [f"echo step {n}" for n in range(1, 9)], "every command once, in order, none repeated"
    assert f"All 8 commands ran." in out.text


async def test_under_real_pressure_the_task_still_finishes_without_repeating_work(stack):
    await stack.set_model(model="test/small-window")                        # not in the catalogue: configured budget
    object.__setattr__(stack.services.settings, "context_tokens", 9000)
    _queue_long_task(stack, 8)
    out = await stack.stream({"message": LONG})
    assert out.end["status"] == "stop", out.end
    assert out.of("internal.compaction"), "80k characters cannot fit a 9k-token window: compaction is due"
    assert len(stack.backend.requests) == 9 and out.end["tool_calls"] == 8
    sent = [c["body"]["command"] for c in stack.backend.computer_calls if c["name"] == "exec"]
    assert sent == [f"echo step {n}" for n in range(1, 9)], "nothing is run again after a compaction"
    final = stack.backend.requests[-1]["messages"]
    outputs = [m["content"] for m in final if m.get("role") == "tool"]
    # The tool itself stores up to ``tool_result_chars`` of a result; that is not a compaction.
    whole = 3200
    assert outputs[-1].startswith("exit code 0") and len(outputs[-1]) > whole
    assert len(outputs[-2]) == len(outputs[-1])                         # the two newest results are whole
    assert outputs[0] == prompts.STUB and outputs[1] == prompts.STUB    # the oldest go first …
    # … and every other earlier result is either shortened or replaced by the explicit stub marker
    assert all(o == prompts.STUB or "middle of this tool output removed" in o for o in outputs[:-2])
    # After a compaction the model is told to keep working from the record instead of starting over.
    assert any("earliest part of this turn was compacted" in str(m.get("content"))
               for r in stack.backend.requests[3:] for m in r["messages"] if m.get("role") == "user")
    assert any(m.get("role") == "user" and "echo step 1" in str(m.get("content")) for m in final)
    assert f"All 8 commands ran." in out.text
