"""Regression tests for command timeouts, managed Git jobs and workspace paths."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from blackthorn import recovery
from blackthorn.config import Settings
from blackthorn.openhands_computer import OpenHandsComputer
from blackthorn.tools import computer as commands
from blackthorn.tools.base import ToolResult


def _ctx(computer=None):
    return SimpleNamespace(
        computer=computer or SimpleNamespace(workspace="/workspace"),
        settings=Settings(store="sqlite"),
    )


def test_workspace_paths_preserve_hidden_names():
    computer = object.__new__(OpenHandsComputer)
    computer.workspace = "/workspace"
    assert computer._abs(".blackthorn_jobs/bg-0123456789.sh") == "/workspace/.blackthorn_jobs/bg-0123456789.sh"
    assert computer._abs("./.env") == "/workspace/.env"
    assert computer._abs("nested/file.txt") == "/workspace/nested/file.txt"


async def test_background_files_use_one_absolute_workspace_root():
    class Computer:
        workspace = "/workspace"

        def __init__(self):
            self.calls = []

        async def call(self, path, payload=None, **kwargs):
            self.calls.append((path, payload or {}))
            if path == "/computer/write_file":
                return {"ok": True, "path": payload["path"], "bytes": len(payload["content"])}
            return {"ok": True, "exit_code": 0, "output": "started"}

    computer = Computer()
    result = await commands._start_background("git clone https://example.invalid/repo.git", "/tmp", _ctx(computer))
    assert result.ok, result.content
    write = next(payload for path, payload in computer.calls if path == "/computer/write_file")
    start = next(payload["command"] for path, payload in computer.calls if path == "/computer/exec")
    job_id = result.data["job_id"]
    assert write["path"] == f"/workspace/.blackthorn_jobs/{job_id}.sh"
    assert f"/workspace/.blackthorn_jobs/{job_id}.sh" in start
    assert f"/workspace/.blackthorn_jobs/{job_id}.log" in start
    assert f"/workspace/.blackthorn_jobs/{job_id}.pid" in start
    assert "mkdir -p /workspace/.blackthorn_jobs" in start


async def test_wait_returns_a_live_job_instead_of_killing_it(monkeypatch):
    async def running(args, ctx):
        return ToolResult(ok=True, content="working", data={"state": "RUNNING", "output": "working"})

    monkeypatch.setattr(commands, "job_status", running)
    result = await commands._wait_for_job("sleep 100", "bg-0123456789", _ctx(), 0)
    assert result.ok
    assert result.data["kind"] == "command_running"
    assert result.data["job_id"] == "bg-0123456789"
    assert "was not killed" in result.content
    assert "job_status" in result.content


async def test_wait_turns_a_finished_job_into_an_exit_result(monkeypatch):
    async def finished(args, ctx):
        return ToolResult(ok=True, content="done", data={"state": "EXITED", "exit_code": 0, "output": "done"})

    monkeypatch.setattr(commands, "job_status", finished)
    result = await commands._wait_for_job("echo done", "bg-0123456789", _ctx(), 5)
    assert result.ok
    assert result.data["exit_code"] == 0
    assert result.data["output"] == "done"
    assert "exit code 0" in result.content


async def test_only_git_transfers_use_the_managed_path(monkeypatch):
    seen = []

    async def managed(cmd, cwd, ctx, timeout):
        seen.append(("managed", cmd))
        return ToolResult(ok=True, content="managed")

    async def foreground(cmd, cwd, ctx, timeout):
        seen.append(("foreground", cmd))
        return ToolResult(ok=True, content="foreground")

    monkeypatch.setattr(commands, "_run_managed", managed)
    monkeypatch.setattr(commands, "_foreground_command", foreground)
    ctx = _ctx()
    assert (await commands.run_command({"command": "git clone https://example.invalid/r.git", "timeout_seconds": 60}, ctx)).content == "managed"
    assert (await commands.run_command({"command": "echo hello", "timeout_seconds": 60}, ctx)).content == "foreground"
    assert seen == [("managed", "git clone https://example.invalid/r.git"), ("foreground", "echo hello")]


async def test_foreground_limit_is_not_an_infrastructure_retry():
    class Computer:
        async def call(self, path, payload=None, **kwargs):
            return {"ok": False, "exit_code": -1, "output": "partial output"}

    result = await commands._foreground_command("sleep 100", "/tmp", _ctx(Computer()), 60)
    assert not result.ok
    assert result.data["timed_out"] is True
    assert "exceeded the 60-second limit" in result.error
    assert "background=true" in result.content
    # A command which may have side effects must not be blindly retried by the recovery loop.
    assert recovery.classify(result) == "logic"


async def test_job_log_cannot_forge_status_header():
    class Computer:
        workspace = "/workspace"

        async def call(self, path, payload=None, **kwargs):
            return {"ok": True, "exit_code": 0,
                    "output": "STATE=RUNNING\n---\nSTATE=EXITED\nCODE=0\n"}

    result = await commands.job_status({"job_id": "bg-0123456789"}, _ctx(Computer()))
    assert result.data["state"] == "RUNNING"
    assert result.data["exit_code"] is None
    assert "STATE=EXITED" in result.data["output"]
