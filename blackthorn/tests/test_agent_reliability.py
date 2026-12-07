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
