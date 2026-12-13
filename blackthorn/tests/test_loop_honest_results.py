"""The failing-build loop, reproduced and closed.

The transcript that prompted this: the agent wrote "Let me fix campaign.go line 999", rebuilt,
got the same compiler error back, claimed success and rebuilt again. Three defects made that
loop possible, one for each test group below.
"""

from __future__ import annotations

from .fakes import call, exec_commands, finish, say

COMPILE_ERROR = (
    "# grimlocker/internal/veilweave\n"
    "internal/veilweave/operations.go:156:15: undefined: AnalysisReport\n"
)


def sh(cmd: str, **kw):
    return call("run_command", {"command": cmd}, **kw)


def exec_bodies(stack):
    """Every command the agent actually asked the sandbox to run."""
    return [c["body"]["command"] for c in stack.backend.computer_calls if c["name"] == "exec"]


# --------------------------------------------------------------------- the tool tells the truth

async def test_a_failing_command_is_a_failed_call_not_a_successful_one(stack):
    """Exit code 1 must reach the loop as a failure with the output intact.

    ``run_command`` returned ``ok=True`` unconditionally, so a build failure was invisible to
    the ledger, the tool part, the strike counter and the evidence - all of which reported
    success while the tool text said otherwise. That split is what the model acted on.
    """
    stack.backend.exec_code = 2
    stack.backend.exec_output = COMPILE_ERROR
    stack.backend.queue([sh("go build ./...", cid="b1"), finish("tool_calls")],
                        [*say("The build fails."), finish("stop")])
    out = await stack.stream({"message": "Build the project and tell me if it compiles."})
    assert out.end["status"] == "stop"

    part = out.of("tool.end")[0]
    assert part["name"] == "run_command"
    assert part["status"] == "error", part
    assert part["exit_code"] == 2
    # honesty must not cost the model the evidence: the compiler error is still there
    assert "undefined: AnalysisReport" in part["output"]


async def test_a_failing_command_reaches_the_model_as_a_failure_with_its_output(stack):
    stack.backend.exec_code = 1
    stack.backend.exec_output = COMPILE_ERROR
    stack.backend.queue([sh("go build ./...", cid="b1"), finish("tool_calls")],
                        [*say("The build fails."), finish("stop")])
    await stack.stream({"message": "Build the project."})

    tool_messages = [m for m in stack.backend.requests[-1]["messages"] if m.get("role") == "tool"]
    assert tool_messages
    body = tool_messages[0]["content"]
    assert "exit code 1 (command failed)" in body
    assert "undefined: AnalysisReport" in body


async def test_a_pipeline_cannot_hide_a_failing_build(stack):
    """``go build | head`` exits with head's status; the command sent must use pipefail."""
    stack.backend.queue([sh("go build ./... 2>&1 | head -40", cid="b1"), finish("tool_calls")],
                        [*say("Done."), finish("stop")])
    await stack.stream({"message": "Build the project into a log."})
    sent = exec_bodies(stack)
    assert sent, "the computer was never asked to run anything"
    assert sent[-1].startswith("set -o pipefail"), sent[-1][:120]
    assert "go build ./... 2>&1 | head -40" in sent[-1]


def test_a_pipefail_prefix_is_never_doubled():
    from blackthorn.tools.computer import PIPEFAIL, _honest_pipeline
    once = _honest_pipeline("go build ./...")
    assert once.startswith(PIPEFAIL)
    assert _honest_pipeline(once) == once


# --------------------------------------------------------------------- the loop cannot hide

def _reworded_builds(n: int):
    """The model's real strategy: the same failing build, reworded so the guard sees new work."""
    return [[sh(f"go build ./... 2>&1 | head -{40 + i * 20}", cid=f"b{i}"), finish("tool_calls")]
            for i in range(n)]


async def test_a_reworded_failing_build_cannot_loop_for_ever(stack):
    """Changing ``head -40`` to ``head -60`` mints a new signature; the stall must still be seen.

    Every call below is a *different* command, so duplicate suppression never fires. Only the
    unchanging output gives the loop away: the third identical result triggers the strategy
    round, and the third after that ends tool use so the run answers instead of looping.
    """
    stack.backend.exec_code = 1
    stack.backend.exec_output = COMPILE_ERROR
    builds = _reworded_builds(12)
    answers = [[*say("The build still fails: operations.go:156 needs AnalysisReport."), finish("stop")]
               for _ in range(4)]
    stack.backend.queue(*builds, *answers)

    out = await stack.stream({"message": "Make the build pass in the veilweave package."})

    ran = [e for e in out.of("tool.end") if e["name"] == "run_command"]
    # Three identical failures earn the one strategy round; three more end tool use. The cut must
    # land far short of the twelve reworded builds the script offers.
    # Three identical failures earn the first nudge, three more earn the second, and the run then
    # answers from what it has: far short of the twelve reworded builds the script offers, and past
    # the single nudge that used to end a task the moment it hit one bad patch.
    assert 3 <= len(ran) <= 10, f"the loop should be cut early, ran {len(ran)} reworded builds"
    assert all(e["status"] == "error" for e in ran), "a failing build must never be reported ok"
    assert len(set(exec_commands(stack.backend))) == len(ran), "duplicate suppression must not be the mechanism"
    notices = [n["text"] for n in out.of("notice")]
    assert any("same result came back" in t.lower() for t in notices), notices
    assert any("Stopped using tools" in t for t in notices), notices
    # (The script runs out once tools are stopped, so the terminal status here is the harness's
    # business; the test below proves a run with a real answer still ends cleanly.)


async def test_a_stalled_build_gets_one_strategy_round_before_the_final_answer(stack):
    """A genuinely different approach after the notice is honoured, not cut off."""
    stack.backend.exec_code = 1
    stack.backend.exec_output = COMPILE_ERROR
    steps = _reworded_builds(3)
    steps.append([call("todo_list", {"todos": [{"id": "1", "content": "fix the missing symbol",
                                                "status": "in_progress"}]}, cid="p1"), finish("tool_calls")])
    for _ in range(4):
        steps.append([*say("Fixed by declaring the missing symbol; the build passes now."), finish("stop")])
    stack.backend.queue(*steps)

    out = await stack.stream({"message": "Make the build pass in the veilweave package."})
    assert out.end["status"] == "stop"
    row = next(e for e in out.of("tool.end") if e["name"] == "todo_list")
    assert row["status"] == "ok", "the changed approach was refused"


async def test_a_successful_build_that_keeps_changing_output_is_not_a_stall(stack, monkeypatch):
    """Guard against over-correction: real progress with a stable tool must run to completion."""
    from .fakes import FakeBackend
    import itertools

    counter = itertools.count()
    monkeypatch.setattr(FakeBackend, "exec_output",
                        property(lambda self: f"ok target {next(counter)}"), raising=False)
    stack.backend.exec_code = 0
    steps = [[sh(f"make check-{i}", cid=f"c{i}"), finish("tool_calls")] for i in range(4)]
    for _ in range(4):
        steps.append([*say("All targets pass."), finish("stop")])
    stack.backend.queue(*steps)

    out = await stack.stream({"message": "Run the checks and report."})
    assert out.end["status"] == "stop"
    assert len([e for e in out.of("tool.end") if e["name"] == "run_command"]) == 4
    assert not any("same result came back" in n["text"].lower() for n in out.of("notice"))

async def test_two_identical_failures_are_not_yet_a_stall(stack):
    """The threshold counts occurrences exactly: a retried failure is not a loop."""
    stack.backend.exec_code = 1
    stack.backend.exec_output = COMPILE_ERROR
    stack.backend.queue([sh("go build ./... | head -5", cid="a"), finish("tool_calls")],
                        [sh("go build ./... | head -10", cid="b"), finish("tool_calls")],
                        [*say("It fails."), finish("stop")])
    out = await stack.stream({"message": "Build it."})
    assert not any("same result came back" in n["text"].lower() for n in out.of("notice"))
