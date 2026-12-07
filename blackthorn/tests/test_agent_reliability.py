"""Planning, completion-evidence and failed-step gates on the real agent loop."""

from __future__ import annotations

from .fakes import call, finish, say


def sh(cmd: str, **kw):
    return call("run_command", {"command": cmd}, **kw)


async def test_a_multi_step_request_must_plan_before_the_first_action(stack):
    stack.backend.queue(
        [sh("echo premature", cid="a1"), finish("tool_calls")],
        [call("todo_list", {"todos": [
            {"id": "1", "content": "Inspect the workspace", "status": "pending"},
            {"id": "2", "content": "Write the verified report", "status": "pending"},
        ]}, cid="p1"), finish("tool_calls")],
        [sh("echo inspected", cid="a2"), finish("tool_calls")],
        [*say("Inspected and reported."), finish("stop")],
    )
    out = await stack.stream({
        "message": "Please investigate the workspace, write report.txt with the findings, and then read it back to verify the result."
    })
    assert out.end["status"] == "stop", (out.end, out.of("error"))
    assert any("plan" in n["text"].lower() for n in out.of("notice"))
    # The action before the plan was not executed. Only the post-plan action reached the computer.
    assert [c["body"].get("command") for c in stack.backend.computer_calls] == ["echo inspected"]
    assert any(m.get("role") == "user" and "call todo_list" in str(m.get("content"))
               for m in stack.backend.requests[1]["messages"])


async def test_a_plan_marked_complete_without_action_evidence_is_rejected(stack):
    stack.backend.queue(
        [call("todo_list", {"todos": [
            {"id": "1", "content": "Create report.txt", "status": "completed"},
        ]}, cid="p1"), finish("tool_calls")],
        [*say("Done."), finish("stop")],
        [*say("I did not create or verify report.txt; that item is unverified."), finish("stop")],
    )
    out = await stack.stream({"message": "Create report.txt and verify that it exists."})
    assert out.end["status"] == "stop"
    assert any("without a successful action result" in n["text"].lower() for n in out.of("notice"))
    assert "unverified" in out.text.lower()


async def test_a_repeat_after_the_strategy_round_ends_tool_use_instead_of_looping(stack):
    same = lambda i: [sh("whoami", cid=f"r{i}"), finish("tool_calls")]  # noqa: E731
    stack.backend.queue(same(1), same(2), same(3), same(4), same(5), same(6), same(7),
                        [*say("I already have the result: root"), finish("stop")])
    out = await stack.stream({"message": "who am i"})
    assert out.end["status"] == "stop"
    assert len([c for c in stack.backend.computer_calls if c["name"] == "exec"]) == 2
    assert out.end["steps"] <= 9, "a stalled call must not consume the whole step budget"
    assert any("change approach" in n["text"].lower() for n in out.of("notice"))


async def test_a_single_tool_result_is_enough_to_check_a_quoted_version(stack):
    stack.backend.exec_output = "Python 3.13.15\n"
    stack.backend.queue(
        [sh("python3 --version"), finish("tool_calls")],
        [*say("The computer reports Python 3.10."), finish("stop")],
        [*say("The computer reports Python 3.13.15."), finish("stop")],
    )
    out = await stack.stream({"message": "Run python3 --version and report the version."})
    assert out.end["status"] == "stop"
    assert any("figures" in n["text"].lower() for n in out.of("notice"))
    assert out.text.rstrip().endswith("3.13.15.")


async def test_a_failed_step_asks_for_a_plan_change_instead_of_repeating_it(stack):
    stack.backend.queue(
        [call("read_file", {"path": "missing.txt"}, cid="f1"), finish("tool_calls")],
        [*say("I could not read missing.txt."), finish("stop")],
    )
    out = await stack.stream({"message": "Read missing.txt and report its contents."})
    assert out.end["status"] == "stop"
    assert any("reassess the plan" in n["text"].lower() for n in out.of("notice"))
    second = stack.backend.requests[1]["messages"]
    assert any(m.get("role") == "user" and "reassess the plan" in str(m.get("content")).lower()
               for m in second)


# --------------------------------------------------------------------------- identical repeats: answer from the record
#
# Production loops (12-05/12-07: 14 of 28 tool turns) all had the same shape: the model re-issued a
# call that had already succeeded, the server executed it a second time, then reported the third as
# "ERROR: duplicate call suppressed" plus "That step failed ... before trying again". The model was
# being told a successful step had failed and to try again - by the server - and it did.

async def test_an_identical_repeat_is_answered_from_its_recorded_result_not_as_a_failure(stack):
    stack.backend.exec_output = "sandbox-96c17cef\n"
    same = lambda i: [sh("hostname", cid=f"h{i}"), finish("tool_calls")]  # noqa: E731
    stack.backend.queue(same(1), same(2), same(3), same(4),
                        [*say("The hostname is sandbox-96c17cef."), finish("stop")])
    out = await stack.stream({"message": "run hostname and report the output"})
    assert out.end["status"] == "stop"
    executed = [c for c in stack.backend.computer_calls if c["name"] == "exec"]
    assert len(executed) == 2, "the identical call runs only as often as max_repeat_calls, never more"
    # What the model was told on the third call: the recorded result, with a plain note - not an error.
    third = stack.backend.requests[3]["messages"]      # the request after the third call
    tool_msgs = [m for m in third if m["role"] == "tool"]
    last = tool_msgs[-1]["content"]
    assert last.startswith("[server] Not re-run"), last
    assert "sandbox-96c17cef" in last, "the repeat is answered with the result already obtained"
    assert not last.startswith("ERROR:")
    # No "That step failed ... try again" anywhere: nothing failed, and that note invited the repeat.
    for req in stack.backend.requests:
        for m in req["messages"]:
            if m.get("role") == "user":
                assert "reassess the plan" not in str(m.get("content", "")).lower()
    assert not any("step failed" in n["text"].lower() for n in out.of("notice"))
    # The repeat still counts as a stall (strike) and is announced, so a genuine loop is still caught.
    assert any("repeated identical tool calls" in n["text"].lower() for n in out.of("notice"))
    replayed = [e for e in out.of("tool.end") if "duplicate" in (e.get("error") or "")]
    assert replayed and all("not re-run" in e["error"] for e in replayed)
    assert all(e.get("output") == "sandbox-96c17cef" for e in replayed), "the UI shows the recorded output"
    assert "sandbox-96c17cef" in out.text


async def test_a_repeat_storm_ends_tool_use_with_the_recorded_result_in_the_final_note(stack):
    stack.backend.exec_output = "sandbox-96c17cef\n"
    same = lambda i: [sh("hostname", cid=f"h{i}"), finish("tool_calls")]  # noqa: E731
    stack.backend.queue(same(1), same(2), same(3), same(4), same(5), same(6), same(7),
                        [*say("The hostname is sandbox-96c17cef."), finish("stop")])
    out = await stack.stream({"message": "run hostname and report the output"})
    assert out.end["status"] == "stop"
    executed = [c for c in stack.backend.computer_calls if c["name"] == "exec"]
    assert len(executed) == 2, "a stalled call is never re-executed, not even after the strategy round"
    assert out.end["steps"] <= 10
    assert any("change approach" in n["text"].lower() for n in out.of("notice"))
    assert any("stopped using tools (repeated identical tool calls)" in n["text"].lower()
               for n in out.of("notice"))
    # The forced final answer is written with the stalled call's result in front of the model, so
    # the answer reports the output instead of the command (a live loop answered with the command).
    final = stack.backend.requests[-1]
    assert "tools" not in final
    tail = str(final["messages"][-1].get("content") or "")
    assert "Tool use is finished" in tail
    assert "sandbox-96c17cef" in tail and "was not run again" in tail
    assert "sandbox-96c17cef" in out.text


async def test_a_different_call_after_a_replayed_duplicate_still_runs(stack):
    stack.backend.exec_output = "root\n"
    stack.backend.queue(
        [sh("ls", cid="a1"), finish("tool_calls")],
        [sh("ls", cid="a2"), finish("tool_calls")],
        [sh("ls", cid="a3"), finish("tool_calls")],            # replayed from the record
        [sh("whoami", cid="a4"), finish("tool_calls")],        # a different call runs normally
        [*say("Listed the directory; the user is root."), finish("stop")],
    )
    out = await stack.stream({"message": "run ls, then whoami, and report both"})
    assert out.end["status"] == "stop"
    executed = [c["body"].get("command") for c in stack.backend.computer_calls if c["name"] == "exec"]
    assert executed == ["ls", "ls", "whoami"]
    ends = out.of("tool.end")
    assert [e["status"] for e in ends] == ["ok", "ok", "error", "ok"]
    assert "duplicate" in (ends[2].get("error") or "")
    assert ends[3]["status"] == "ok" and out.end["status"] == "stop"
    fourth = stack.backend.requests[4]["messages"]      # the request after the fourth call
    assert [m for m in fourth if m["role"] == "tool"][-1]["content"].rstrip().endswith("root")
