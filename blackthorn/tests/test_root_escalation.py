"""The computer grants passwordless root; a command must not die because the agent forgot sudo.

The owner's report: "apt-get failed due to permission denied (no root access)". The machine grants
``(ALL) NOPASSWD: ALL`` - what was missing was the escalation. A permission failure is now re-run
with ``sudo -n`` and the agent is told what happened, instead of concluding the computer is locked.
"""

from __future__ import annotations

from types import SimpleNamespace

from blackthorn.tools.computer import _download_hint, _escalatable, _needs_root, _record_installs
from .fakes import call, finish, say

LOCKED = ("E: Could not open lock file /var/lib/dpkg/lock-frontend - open (13: Permission denied)\n"
          "E: Unable to acquire the dpkg frontend lock (/var/lib/dpkg/lock-frontend), are you root?\n")


def sh(cmd: str, **kw):
    return call("run_command", {"command": cmd}, **kw)


def test_a_permission_error_is_recognised_and_an_escalation_is_allowed():
    assert _needs_root(LOCKED)
    assert _needs_root("bash: /root/x: Permission denied")
    assert not _needs_root("gcc: error: undefined reference to `main'")
    assert _escalatable("apt-get install -y nmap")
    assert not _escalatable("sudo -n apt-get install -y nmap"), "already root: do not stack sudo"
    assert not _escalatable("echo hi | sudo tee /etc/x"), "a sudo inside a pipeline is the model's call"


async def test_a_command_that_needs_root_is_rerun_with_sudo_and_succeeds(stack):
    stack.backend.exec_output = LOCKED
    stack.backend.exec_code = 100
    stack.backend.exec_outputs = {"sudo -n apt-get install": "Setting up nmap (7.95) ...\n"}
    stack.backend.exec_codes = {"sudo -n apt-get install": 0}
    stack.backend.queue([sh("apt-get install -y nmap", cid="a1"), finish("tool_calls")],
                        [*say("nmap is installed."), finish("stop")])

    out = await stack.stream({"message": "Install nmap on the computer."})
    part = out.of("tool.end")[0]
    assert part["status"] == "ok", part
    assert "re-run with sudo -n" in part["output"]
    assert "Setting up nmap" in part["output"]
    assert "the first attempt failed for permissions" in part["output"]


async def test_a_command_that_already_uses_sudo_is_not_escalated_again(stack):
    stack.backend.exec_output = LOCKED
    stack.backend.exec_code = 100
    stack.backend.queue([sh("sudo -n apt-get install -y nmap", cid="a1"), finish("tool_calls")],
                        [*say("It failed even as root."), finish("stop")])

    await stack.stream({"message": "Install nmap as root."})
    bodies = [c["body"]["command"] for c in stack.backend.computer_calls if c["name"] == "exec"]
    assert len(bodies) == 1, bodies
    assert "sudo -n sudo" not in bodies[0]


async def test_an_install_that_succeeds_is_written_to_the_ledger(stack):
    """A tool installed by hand survives a replacement instead of vanishing with the container."""
    recorded = []

    class _Tools:
        async def record_command(self, shell, command):
            recorded.append(command)

    stack.backend.exec_output = "Setting up nmap ...\n"
    stack.backend.queue([sh("sudo apt-get install -y nmap", cid="a1"), finish("tool_calls")],
                        [*say("Installed."), finish("stop")])
    stack.services.computer.tools = _Tools()
    stack.services.computer._shell = object()

    await stack.stream({"message": "Install nmap."})
    assert recorded == ["sudo apt-get install -y nmap"], recorded


def test_a_download_that_was_an_error_page_says_so():
    html = "gzip: stdin: not in gzip format\ntar: Child returned status 1"
    assert "not an archive" in _download_hint(html)
    assert _download_hint("go: cannot find main module") == ""
