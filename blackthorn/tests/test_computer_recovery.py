"""A broken sandbox is replaced, and an installed browser is not downloaded twice.

Two reported failures this round:

1. "The sandbox is in an ERROR state and all tools are failing… it cannot recover." A sandbox the
   provider had marked ERROR was kept: its id stayed stored, every start re-read it, and every tool
   call failed against a machine that no longer existed. It is now forgotten and replaced.
2. "The Camoufox download failed and the sandbox died; make installs permanent without
   re-downloading." The browser is now stored once in the private drive and restored on the next
   machine, with a disk guard and a retry window so a failed fetch cannot fill the disk (which is
   what turns a failed download into a dead sandbox), and no half-extracted bundle is left behind.
"""

from __future__ import annotations

import base64
import json

import pytest

from blackthorn.browser_bundle import BrowserBundle
from blackthorn.computer_tools import _parse_installs
from blackthorn.openhands_computer import OpenHandsComputer


class _Store:
    def __init__(self):
        self.values = {}

    async def get_setting(self, key):
        return self.values.get(key, "")

    async def set_setting(self, key, value):
        self.values[key] = value

    async def delete_setting(self, key):
        self.values.pop(key, None)


class FakeAPI:
    """A sandbox API whose one sandbox is in the state a dead machine reports."""

    def __init__(self, status="ERROR"):
        self.status = status
        self.created = 0
        self.records = {}

    async def find(self, sid, attempts=3):
        if sid in self.records:
            return self.records[sid]
        return {"id": sid, "status": self.status, "session_api_key": "k",
                "exposed_urls": [{"name": "AGENT_SERVER", "url": "https://agent.invalid"}]}

    async def list(self):
        return []

    async def create(self):
        self.created += 1
        rec = {"id": f"new{self.created}", "status": "RUNNING", "session_api_key": "k",
               "exposed_urls": [{"name": "AGENT_SERVER", "url": "https://agent.invalid"}]}
        self.records[rec["id"]] = rec
        return rec

    async def resume(self, sid):
        self.status = "RUNNING"
        return {}

    async def pause(self, sid):
        return {}


def _computer(api):
    computer = OpenHandsComputer(None, api, store=_Store(), sandbox_id="dead0001")
    computer.note_activity = lambda *a, **k: None        # no idle clock in these tests
    return computer


async def test_a_sandbox_in_error_is_replaced_instead_of_kept(monkeypatch):
    """The reported dead end: the id of a failed machine stayed stored and every call failed."""
    api = FakeAPI(status="ERROR")
    computer = _computer(api)

    async def no_attach(rec, timeout):
        computer._shell = object()

    monkeypatch.setattr(computer, "_attach", no_attach)
    rec = await computer._resolve(30.0)
    assert rec["id"] == "new1", rec
    assert computer._sandbox_id == "new1"
    assert api.created == 1
    assert computer._replaced and computer._replaced[-1]["state"] == "ERROR"
    assert "ERROR" in computer._last_replacement


async def test_a_start_that_fails_builds_a_new_sandbox_once(monkeypatch):
    api = FakeAPI(status="RUNNING")
    computer = _computer(api)
    calls = {"n": 0}

    async def flaky_resolve(timeout):
        calls["n"] += 1
        if calls["n"] == 1:
            from blackthorn.openhands_computer import OpenHandsError
            raise OpenHandsError("start_failed", "The sandbox reported state ERROR")
        return api.records.get("new1") or await api.create()

    async def no_attach(rec, timeout):
        computer._shell = object()

    async def no_start():
        return None

    monkeypatch.setattr(computer, "_resolve", flaky_resolve)
    monkeypatch.setattr(computer, "_attach", no_attach)
    monkeypatch.setattr(computer, "_after_start", no_start)
    monkeypatch.setattr(computer, "provision_browser", no_start)
    out = await computer.ensure_running(timeout=5)
    assert out["ok"] and out["state"] == "ON"
    assert api.created == 1, "the failed start must be retried on a brand-new sandbox"
    assert computer._replaced and "start_failed" in computer._replaced[-1]["state"]


class FakeShell:
    """Records commands; answers the few the bundle code parses."""

    def __init__(self, *, size=3_000_000, binary=True):
        self.commands = []
        self.size = size
        self.binary = binary
        self.written = b""

    async def exec(self, command, timeout=60):
        self.commands.append(command)
        out = ""
        if "stat -c %s" in command:
            out = str(self.size)
        elif "tail -c +" in command:
            outf = base64.b64encode(b"z" * 1024).decode()
            return {"exit_code": 0, "stdout": outf, "output": outf}
        elif "find" in command and "camoufox-bin" in command:
            out = "/workspace/.cache/camoufox/camoufox-bin" if self.binary else ""
        elif command.startswith("printf %s") and "browser_bundle" in command:
            self.written += command.encode()
        return {"exit_code": 0, "stdout": out, "output": out}


class FakeDrive:
    def __init__(self, blob=b"", listed=None):
        self.blob = blob
        self.uploaded = None
        self.listed = listed or {}

    def list_files(self):
        return self.listed

    def download(self, path, target):
        if not self.blob:
            raise FileNotFoundError(path)
        with open(target, "wb") as fh:
            fh.write(self.blob)
        return {"path": path}

    def upload(self, source, destination):
        self.uploaded = (source, destination)
        return {"path": destination}


async def test_the_stored_browser_is_restored_instead_of_downloaded():
    drive = FakeDrive(blob=b"x" * 2_000_000, listed={"computer/browser-bundle-linux-x86_64.tar.zst": {"size": 2_000_000}})
    bundle = BrowserBundle(drive, workspace="/workspace")
    shell = FakeShell()
    assert await bundle.stored()
    result = await bundle.restore(shell)
    assert result["ok"] is True, result
    assert result["source"] == "drive"
    assert result["bytes"] == 2_000_000
    assert any("browser.tar.zst" not in c and "browser_bundle" in c for c in shell.commands)


async def test_a_failed_restore_leaves_no_half_extracted_browser():
    drive = FakeDrive(blob=b"x" * 2_000_000, listed={"computer/browser-bundle-linux-x86_64.tar.zst": {"size": 2_000_000}})
    bundle = BrowserBundle(drive, workspace="/workspace")
    shell = FakeShell(binary=False)
    result = await bundle.restore(shell)
    assert result["ok"] is False
    assert any(c.startswith("rm -rf /workspace/.cache/camoufox") for c in shell.commands), shell.commands


async def test_a_working_browser_is_stored_once():
    drive = FakeDrive(listed={})
    bundle = BrowserBundle(drive, workspace="/workspace")
    shell = FakeShell(size=2_500_000)
    result = await bundle.save(shell)
    assert result["ok"] is True, result
    assert drive.uploaded and drive.uploaded[1] == bundle.path
    assert result["bytes"] == 2_500_000


async def test_an_oversized_bundle_is_not_pushed_through_the_shell(monkeypatch):
    import blackthorn.browser_bundle as mod
    monkeypatch.setattr(mod, "MAX_BUNDLE_BYTES", 1_000_000)
    drive = FakeDrive(listed={})
    bundle = BrowserBundle(drive, workspace="/workspace")
    result = await bundle.save(FakeShell(size=5_000_000))
    assert result["ok"] is False and "over" in result["error"]
    assert drive.uploaded is None


def test_installs_are_recorded_from_the_commands_the_agent_ran():
    apt, pip = _parse_installs("sudo apt-get install -y --no-install-recommends nmap ffuf && "
                               "python3 -m pip install requests==2.31")
    assert apt == ["nmap", "ffuf"]
    assert pip == ["requests"]
    assert _parse_installs("echo hi") == ([], [])


# --------------------------------------------------------------- the browser's own guards
def _browse():
    from blackthorn.computer_assets import browse
    return browse


def test_a_download_with_no_room_is_refused_before_it_starts(monkeypatch, tmp_path):
    """A fetch that fills the disk is what takes the whole sandbox down with it."""
    browse = _browse()
    monkeypatch.setattr(browse, "_free_gb", lambda path: 0.2)
    monkeypatch.setattr(browse, "_reclaim_space", lambda cache_root, notes: 0.2)
    notes = []
    with pytest.raises(RuntimeError) as info:
        browse._ensure_space(str(tmp_path), notes)
    assert "not enough free disk" in str(info.value)
    assert "Nothing was downloaded" in str(info.value)


def test_a_failed_install_is_not_retried_on_every_call(monkeypatch, tmp_path):
    browse = _browse()
    marker = tmp_path / "browser_failed.json"
    monkeypatch.setattr(browse, "BROWSER_FAILED_MARKER", str(marker))
    browse._record_failure("camoufox browser download failed: 502")
    with pytest.raises(RuntimeError) as info:
        browse._cooldown([])
    assert "download failed" in str(info.value)
    browse._clear_failure()
    browse._cooldown([])                                    # no exception once cleared
    assert json.loads(marker.read_text() if marker.exists() else "{}") == {}


def test_the_ready_marker_is_written_only_by_the_daemon(monkeypatch, tmp_path):
    """It used to be written by the shell that started the daemon, after the daemon exited."""
    browse = _browse()
    target = tmp_path / "browser_ready"
    monkeypatch.setattr(browse, "_browser_binary", lambda root: "/workspace/.cache/camoufox/camoufox-bin")
    monkeypatch.setattr(browse, "_camoufox_version", lambda: "0.6.0")
    monkeypatch.setenv("BLACKTHORN_BROWSER_READY", str(target))
    notes = []
    browse._write_ready_marker(notes)
    assert target.exists(), notes
    assert json.loads(target.read_text())["ok"] is True


async def test_replacing_a_computer_builds_a_new_sandbox_and_restores_it(monkeypatch):
    """The owner's cure for a wedged machine, without losing the task."""
    api = FakeAPI(status="RUNNING")
    computer = _computer(api)

    async def no_attach(rec, timeout):
        computer._shell = object()

    async def no_start():
        return None

    monkeypatch.setattr(computer, "_attach", no_attach)
    monkeypatch.setattr(computer, "_after_start", no_start)
    monkeypatch.setattr(computer, "provision_browser", no_start)
    out = await computer.replace(reason="test")
    assert out["ok"] and out["replaced"] == "dead0001"
    assert computer._sandbox_id == "new1"
    assert computer._replaced[-1]["state"].startswith("replaced")


async def test_a_refused_drive_is_reported_instead_of_looking_empty():
    """A suspended account refuses every upload; that must not look like 'nothing to save'."""
    from blackthorn.openhands_computer import CheckpointStore

    class Refusing:
        def list_files(self):
            raise RuntimeError("Sorry. Your account was suspended")

    store = CheckpointStore(Refusing())
    out = await store.verify()
    assert out["ok"] is False
    assert "suspended" in store.error


async def test_a_working_drive_verifies_clean():
    from blackthorn.openhands_computer import CheckpointStore

    store = CheckpointStore(FakeDrive(listed={"computer/workspace.tar.gz": {"size": 10}}))
    out = await store.verify()
    assert out["ok"] is True and out["files"] == 1 and store.error == ""
