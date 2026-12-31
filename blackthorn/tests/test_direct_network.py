"""Direct networking, the manual privacy choice, sandbox root, and idle power behavior."""

from __future__ import annotations

import asyncio
import json
import time

import httpx
import pytest

from blackthorn.openhands_computer import DIRECT_PREFIX, OpenHandsComputer, OpenHandsError, SandboxShell
from blackthorn.privacy import PrivacyManager


class Shell:
    def __init__(self):
        self.commands = []
        self.stale = False
        self.direct = False

    async def exec(self, command, timeout=60, **_kwargs):
        # Match SandboxShell's single transport-level direct prefix.
        if self.direct:
            command = DIRECT_PREFIX + command
        self.commands.append(command)
        return {"exit_code": 0, "stdout": "ok", "stderr": "", "output": "ok"}


class Privacy:
    configured = True
    mode = "vpn+tor"

    def __init__(self):
        self.off_calls = 0
        self.probe_calls = 0

    async def off(self, _shell):
        self.off_calls += 1
        return {"ok": True, "stopped": True}

    async def probe(self, _shell):
        self.probe_calls += 1
        raise AssertionError("direct mode must not run a privacy probe")

    async def enforce(self, _shell):
        raise AssertionError("direct mode must not enforce privacy")

    def summary(self):
        return {"configured": True, "mode": self.mode}


class Store:
    def __init__(self, values=None):
        self.values = dict(values or {})

    async def get_setting(self, key):
        return self.values.get(key)

    async def set_setting(self, key, value):
        self.values[key] = value


def attached(privacy=None, store=None):
    computer = OpenHandsComputer(None, None, privacy=privacy, store=store)
    computer._shell = Shell()
    computer._state = "ON"
    computer._boot = "boot-1"
    computer._privacy_off_boot = "boot-1"  # dispatch tests do not need cleanup
    return computer


async def test_direct_commands_do_not_use_a_proxy_or_a_network_namespace():
    privacy = Privacy()
    computer = attached(privacy)
    await computer.call("/computer/exec", {"command": "curl https://dl.google.com/", "timeout_seconds": 10})
    command = computer._shell.commands[-1]
    assert command.count("unset HTTP_PROXY") == 1
    assert "NO_PROXY" in command and "no_proxy" in command
    assert "unshare -n" not in command
    assert "/workspace/privacy/proxy.env" not in command
    assert privacy.probe_calls == 0


async def test_direct_gate_cleans_the_old_layer_once_per_boot():
    privacy = Privacy()
    computer = attached(privacy)
    computer._privacy_off_boot = ""
    assert await computer._ensure_privacy_gate() is True
    assert await computer._ensure_privacy_gate() is True
    assert privacy.off_calls == 1
    state = await computer.privacy_status()
    assert state["mode"] == "direct"
    assert state["privacy_required"] is False
    assert state["external_ready"] is True
    assert state["verified"] is False


async def test_saved_privacy_choice_reloads_and_direct_choice_is_persistent():
    store = Store({"blackthorn_privacy_preference": json.dumps({"enabled": True, "mode": "vpn"})})
    privacy = Privacy()
    computer = OpenHandsComputer(None, None, privacy=privacy, store=store)
    await computer._load_privacy_preference()
    assert computer._privacy_required is True
    assert computer._privacy_ready is False
    assert privacy.mode == "vpn"

    computer._shell = None
    computer._state = "OFF"
    state = await computer.set_privacy_mode("direct")
    assert state["mode"] == "direct"
    saved = json.loads(store.values["blackthorn_privacy_preference"])
    assert saved["enabled"] is False
    assert computer._privacy_required is False


async def test_root_rule_is_installed_once_and_verified_with_sudo():
    computer = OpenHandsComputer(None, None)
    computer._shell = Shell()
    computer._boot = "boot-1"
    assert await computer._ensure_root_access() is True
    commands = list(computer._shell.commands)
    assert any("99-blackthorn-agent" in command and "NOPASSWD: ALL" in command for command in commands)
    assert any("sudo -n true" in command for command in commands)
    assert await computer._ensure_root_access() is True
    assert computer._shell.commands == commands
    assert computer._root_ready is True


async def test_idle_stop_preserves_direct_mode_for_the_next_command():
    class API:
        def __init__(self):
            self.paused = []

        async def pause(self, sandbox_id):
            self.paused.append(sandbox_id)
            return {}

    store = Store()
    computer = OpenHandsComputer(None, API(), store=store)
    computer._sandbox_id = "sandbox-1"
    computer._shell = Shell()
    computer._state = "ON"
    computer._boot = "boot-1"
    computer._last_activity = time.time()
    result = await computer.stop(reason="idle")
    assert result["stopped"] is True
    assert computer._state == "OFF"
    assert computer._privacy_required is False
    assert computer._privacy_ready is True
    assert computer.api.paused == ["sandbox-1"]


async def test_failed_direct_cleanup_is_retried_until_it_succeeds():
    class FlakyPrivacy(Privacy):
        async def off(self, _shell):
            self.off_calls += 1
            return {"ok": self.off_calls > 1, "stopped": self.off_calls > 1,
                    "error": "" if self.off_calls > 1 else "kill switch remains"}

    privacy = FlakyPrivacy()
    computer = attached(privacy)
    computer._privacy_off_boot = ""
    assert await computer._ensure_privacy_gate() is True
    assert computer._privacy_off_boot == ""
    assert "cleanup incomplete" in computer._privacy_reason
    assert "cleanup incomplete" in (await computer.privacy_status())["privacy_reason"]
    assert await computer._ensure_privacy_gate() is True
    assert computer._privacy_off_boot == "boot-1"
    assert privacy.off_calls == 2
    assert computer._error == ""
    assert computer._privacy_reason == "direct network; privacy is off"


async def test_sandbox_shell_applies_direct_prefix_to_internal_commands():
    requests = []

    def answer(request):
        requests.append(json.loads(request.content))
        return httpx.Response(200, json={"exit_code": 0, "stdout": "ok", "stderr": ""})

    async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
        shell = SandboxShell(client, "https://agent.invalid", "session")
        shell.direct = True
        await shell.exec("curl https://dl.google.com/")
        shell.direct = False
        await shell.exec("echo protected")

    assert requests[0]["command"].startswith(DIRECT_PREFIX)
    assert "unset HTTP_PROXY" in requests[0]["command"]
    assert requests[1]["command"] == "echo protected"


async def test_privacy_off_uploads_the_lifecycle_script_to_its_remote_directory(monkeypatch):
    manager = PrivacyManager(remote_dir="/custom/privacy")
    uploads = []

    async def digests(_shell, _names):
        return {}

    async def put(_shell, path, text, *, mode=0o644):
        uploads.append((path, text, mode))

    async def run(_shell, *args, timeout=300):
        assert args == ("off",)
        return {"ok": True, "output": "stopped", "error": ""}

    monkeypatch.setattr(manager, "_remote_digests", digests)
    monkeypatch.setattr(manager, "_put", put)
    monkeypatch.setattr(manager, "_run", run)
    result = await manager.off(object())
    assert result["ok"] is True and result["stopped"] is True
    assert uploads[0][0] == "/custom/privacy/privacy.sh"
    assert "ipv6_on" in uploads[0][1]


async def test_direct_leak_test_is_explicitly_not_applicable():
    computer = attached(Privacy())
    result = await computer.privacy_verify()
    assert result["skipped"] is True
    assert result["direct_network"] is True
    assert result["ok"] is False


async def test_direct_startup_does_not_claim_a_privacy_verification():
    computer = attached(Privacy())

    async def no_browser():
        return {"ok": True}

    computer.provision_browser = no_browser
    result = await computer.ensure_running()
    assert result["privacy_ready"] is True
    assert result["privacy_verified"] is False
    assert result["external_ready"] is True


@pytest.mark.asyncio
async def test_failed_direct_cleanup_blocks_only_external_network():
    computer = attached(Privacy())
    computer._privacy_off_result = {"ok": False, "error": "old firewall remains"}
    computer._runs = 0
    await computer.call("/computer/exec", {"command": "printf local-only", "network": False})
    computer._privacy_off_result = {"ok": False, "error": "old firewall remains"}
    with pytest.raises(OpenHandsError) as caught:
        await computer.call("/computer/fetch_url", {"url": "https://example.com"})
    assert caught.value.code == "network_cleanup_failed"
    reapplied = await computer.reapply_privacy()
    assert reapplied["ok"] is False and reapplied["ready"] is False


def test_direct_mode_is_the_constructor_default(monkeypatch):
    monkeypatch.delenv("BLACKTHORN_PRIVACY_REQUIRED", raising=False)
    monkeypatch.delenv("BLACKTHORN_PRIVACY_DEFAULT", raising=False)
    computer = OpenHandsComputer(None, None)
    assert computer._privacy_required is False
    assert computer._privacy_ready is True
