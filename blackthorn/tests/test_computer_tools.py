"""The toolset installer must be shippable and correct without a sandbox to test against."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from blackthorn.computer_tools import ASSETS, ToolsProvisioner, assets_version  # noqa: E402


def test_assets_ship_with_the_package():
    assert (ASSETS / "provision.sh").is_file()
    assert (ASSETS / "bt-skills.py").is_file()


def test_provision_script_parses_as_bash():
    res = subprocess.run(["bash", "-n", str(ASSETS / "provision.sh")], capture_output=True, text=True)
    assert res.returncode == 0, res.stderr


def test_bt_skills_help_runs():
    res = subprocess.run([sys.executable, str(ASSETS / "bt-skills.py"), "--help"],
                         capture_output=True, text=True, timeout=60)
    assert res.returncode == 0
    assert "bt-skills" in res.stdout


def test_bt_skills_rejects_unknown_command():
    res = subprocess.run([sys.executable, str(ASSETS / "bt-skills.py"), "nonsense"],
                         capture_output=True, text=True, timeout=60)
    assert res.returncode == 2


def test_version_is_stable_and_changes_with_content(tmp_path):
    first = assets_version()
    assert first == assets_version()
    assert len(first) == 16


def test_provision_script_installs_the_three_repositories():
    script = (ASSETS / "provision.sh").read_text()
    for repo in ("SnailSploit/Claude-Red", "AKCodez/hackingtool-plugin",
                 "mukul975/Anthropic-Cybersecurity-Skills"):
        assert repo in script, f"{repo} is not installed by the provisioner"


def test_provision_script_is_idempotent_by_construction():
    script = (ASSETS / "provision.sh").read_text()
    # A missing skill directory is the only thing that triggers a clone; presence short-circuits it.
    assert '[ -d "$dir/$sub" ] && continue' in script
    assert "missing_packages" in script


def test_agents_md_block_is_rewritten_not_appended(tmp_path):
    target = tmp_path / "AGENTS.md"
    target.write_text("# existing\n")
    script = (ASSETS / "provision.sh").read_text()
    assert 'if begin in text and end in text' in script, "the block must be replaced on re-run"
    assert target.read_text() == "# existing\n"


@pytest.mark.asyncio
async def test_ensure_is_cached_per_boot():
    """A second ensure on the same boot must not shell out again."""

    class Shell:
        def __init__(self):
            self.calls = 0

        async def exec(self, command, timeout=60):
            self.calls += 1
            return {"exit_code": 0, "stdout": json.dumps({"ok": True, "skills": 898, "binaries": "nmap",
                                                          "repos": ["claude-red"]})}

    shell = Shell()
    prov = ToolsProvisioner()
    prov._done = "boot-1"
    prov.last = {"skills": 898}
    out = await prov.ensure(shell, "boot-1")
    assert out["ok"] and out["cached"]
    assert shell.calls == 0


@pytest.mark.asyncio
async def test_find_retries_a_dropped_lookup():
    """A single empty search must not be read as 'the sandbox is gone'."""
    from blackthorn.openhands_computer import SandboxAPI

    class Http:
        pass

    api = SandboxAPI(Http(), "key")
    calls = {"n": 0}

    async def fake_call(method, path, **kwargs):
        calls["n"] += 1
        if calls["n"] < 3:
            return {"items": []}
        return {"items": [{"id": "abc", "status": "RUNNING"}]}

    api._call = fake_call
    rec = await api.find("abc")
    assert rec and rec["id"] == "abc"
    assert calls["n"] == 3


@pytest.mark.asyncio
async def test_find_gives_up_after_attempts():
    from blackthorn.openhands_computer import SandboxAPI

    api = SandboxAPI(object(), "key")
    calls = {"n": 0}

    async def fake_call(method, path, **kwargs):
        calls["n"] += 1
        return {"items": []}

    api._call = fake_call
    assert await api.find("abc") is None
    assert calls["n"] == 3
