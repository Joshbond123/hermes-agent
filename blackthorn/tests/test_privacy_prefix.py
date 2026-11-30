"""The privacy shell prefix runs before every agent command, so it must never kill the shell.

Regression: ``.`` (source) is a POSIX *special builtin*. Sourcing a file that does not exist makes a
non-interactive shell exit immediately with status 2 before running anything else, and the
``2>/dev/null`` that hid the message made a healthy sandbox look dead — every ``run_command``
answered "exit code 2" with no output whenever the Proton profile was absent (the default).
"""

import subprocess

from blackthorn.privacy import PrivacyManager


def _sh(command: str) -> subprocess.CompletedProcess:
    return subprocess.run(["sh", "-c", command], capture_output=True, text=True, timeout=30)


def test_env_prefix_is_inert_when_proxy_env_is_missing():
    res = _sh(f"{PrivacyManager.env_prefix()}echo alive")
    assert res.returncode == 0, f"prefix aborted the shell: {res.stderr!r}"
    assert res.stdout.strip() == "alive"


def test_env_prefix_still_runs_the_agent_command_after_a_failing_source():
    # The old prefix sourced a missing file directly; this proves a command that itself exits
    # non-zero still reports *its own* status rather than the shell dying before it started.
    res = _sh(f"{PrivacyManager.env_prefix()}exit 3")
    assert res.returncode == 3
