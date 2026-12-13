"""The loop the owner reported: the same steps, over and over, with no progress.

The transcript behind these tests ran five different read-only commands in the same order five
times over — each URL a little different, so every call looked like new work to the duplicate
guard — and every one of them succeeded, so the same-result guard (which only counted failures)
never counted them either. The agent narrated "Good! ... exposes ASP.NET_SessionId" at each 404
and had to be stopped by hand, twice.

Two nets are tested here: a repeating *cycle* of calls with no write in between, and a successful
call that keeps answering exactly as it did with nothing written since.
"""

from __future__ import annotations

from .fakes import call, finish, say


def sh(cmd: str, **kw):
    return call("run_command", {"command": cmd}, **kw)


CYCLE = [
    'curl -sI "https://www.gapinc.com/en-us/administration/login.aspx" | grep -i viewstate',
    'curl -s "https://www.gapinc.com/en-us/administration/login.aspx" | grep -i viewstate',
    'curl -sI "https://www.gapinc.com/(S(test123))/en-us/administration/login.aspx" | head -5',
    "python3 nemesiis_scan.py --target https://www.gapinc.com --check-patch",
    'curl -sI "https://www.gapinc.com/en-us/administration/login.aspx" | grep -i aspnet',
]

OUTPUTS = {
    # Identical answers, round after round: exit code 0 every time, no new information.
    'grep -i viewstate': "HTTP/2 404\r\nexpires: 0\r\nx-aspnet-version: 4.0.30319\r\n",
    "(S(test123))": "HTTP/2 200\r\ncontent-length: 40213\r\n",
    "nemesiis_scan": "[+] cookieless sessions: enabled\n[-] WinSxS aspnet_webadmin: not exposed\n",
    "grep -i aspnet": "HTTP/2 404\r\nx-aspnet-version: 4.0.30319\r\n",
}


async def test_a_repeating_cycle_of_successful_calls_is_cut(stack):
    stack.backend.exec_outputs = dict(OUTPUTS)
    steps = []
    for i in range(6):
        for j, cmd in enumerate(CYCLE):
            steps.append([sh(cmd, cid=f"c{i}{j}"), finish("tool_calls")])
    for _ in range(4):
        steps.append([*say("Nothing further to check; here is what the probes showed."), finish("stop")])
    stack.backend.queue(*steps)

    out = await stack.stream({"message": "Scan gapinc.com for the IIS bug."})
    ran = [e for e in out.of("tool.end") if e["name"] == "run_command"]
    notices = [n["text"] for n in out.of("notice")]

    # The second full round of five is what identifies the cycle (ten calls); the run then spends
    # one nudge proving the model will not change, and answers. Not the twenty-eight a silent loop
    # took, and not an immediate stop either - a task is allowed to continue past one bad patch.
    assert len(ran) <= 13, f"the loop ran {len(ran)} calls"
    assert any("repeated the same cycle" in t for t in notices), notices
    # The cut is what matters: the loop is not left running until a human presses stop. (The
    # scripted model keeps asking for tools after being told to answer, so the terminal status
    # here is the harness's business; the test below covers a run that does answer.)
    assert any("Stopped using tools" in t for t in notices), notices


async def test_an_edit_and_test_cycle_is_not_a_loop(stack):
    """"Edit, run the test, edit, run the test" writes between rounds and must not be cut."""
    stack.backend.exec_outputs = {}
    steps = []
    for i in range(3):
        steps.append([call("write_file", {"path": f"fix{i}.py", "content": "x = 1\n"}, cid=f"w{i}"),
                      finish("tool_calls")])
        steps.append([sh("python3 -m pytest -q", cid=f"t{i}"), finish("tool_calls")])
    steps.append([*say("All three suites pass."), finish("stop")])
    stack.backend.queue(*steps)

    out = await stack.stream({"message": "Fix the failing tests, one at a time."})
    notices = [n["text"] for n in out.of("notice")]
    assert not any("repeated the same cycle" in t for t in notices), notices
    assert len([e for e in out.of("tool.end") if e["name"] == "run_command"]) == 3
    assert out.end["status"] == "stop"


async def test_a_sweep_of_distinct_probes_with_the_same_answer_is_not_a_loop(stack):
    """Guard against over-correction: eight different hosts answering 404 is a sweep, not a loop.

    Cutting this would be the old failure in reverse: a working agent stopped in the middle of
    real work. Only a *repeating sequence* is a cycle; a straight line through distinct targets
    is not.
    """
    stack.backend.exec_output = "HTTP/2 404\r\nx-aspnet-version: 4.0.30319\r\n"
    hosts = [f"host{i}.example.com" for i in range(8)]
    steps = [[sh(f"curl -sI https://{h}/admin", cid=f"s{i}"), finish("tool_calls")]
             for i, h in enumerate(hosts)]
    for _ in range(3):
        steps.append([*say("All eight hosts answer 404."), finish("stop")])
    stack.backend.queue(*steps)

    out = await stack.stream({"message": "Check the admin page on each host."})
    notices = [n["text"] for n in out.of("notice")]
    assert not any("repeated the same cycle" in t for t in notices), notices
    assert len([e for e in out.of("tool.end") if e["name"] == "run_command"]) == 8


async def test_a_successful_call_that_changes_its_answer_is_progress(stack):
    """Guard against over-correction: a probe whose answer keeps changing is doing work."""
    steps = []
    outputs = ["v1", "v2", "v3", "v4", "v5"]
    for i in range(5):
        steps.append([sh(f"python3 probe.py --round {i}", cid=f"p{i}"), finish("tool_calls")])
    steps.append([*say("The probe changed on every round; done."), finish("stop")])
    stack.backend.queue(*steps)
    stack.backend.exec_outputs = {f"--round {i}": f"state={v}\n" for i, v in enumerate(outputs)}

    out = await stack.stream({"message": "Watch the probe until it settles."})
    notices = [n["text"] for n in out.of("notice")]
    assert not any("same result came back" in t for t in notices), notices
    assert len([e for e in out.of("tool.end") if e["name"] == "run_command"]) == 5
