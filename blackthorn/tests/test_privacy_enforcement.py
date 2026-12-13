"""The computer is not ready until privacy is verified, and a failed gate refuses work.

These tests exercise the new contract directly: a status file alone is not proof, a proof from an
earlier boot is not proof, and a probe that did not pass keeps the computer blocked.
"""

from __future__ import annotations

import asyncio
import json
import time

import pytest

from blackthorn.openhands_computer import OpenHandsComputer, OpenHandsError
from blackthorn.privacy import PrivacyManager


class Shell:
    def __init__(self, responses=None):
        self.responses = responses or {}
        self.commands = []

    async def exec(self, command, timeout=300):
        self.commands.append(command)
        for needle, result in self.responses.items():
            if needle in command:
                return result
        return {"stdout": "", "stderr": "", "exit_code": 0}


def _manager(**kw):
    return PrivacyManager(proton_private_key="k" * 44, proton_peer_public_key="p" * 44,
                          proton_endpoint="149.22.82.55:51820", mode="vpn", **kw)


def _status_shell(*, boot="boot-1", report_boot="boot-1", verify=None, profile_id=None,
                  mode="vpn", tor_role=None):
    responses = {
        "/proc/sys/kernel/random/boot_id": {"stdout": boot + "\n", "exit_code": 0},
        "status.json": {"stdout": json.dumps({
            "ok": True, "mode": mode, "tor_role": tor_role or ("exit" if mode == "vpn+tor" else "dns"),
            "kill_switch": True,
            "wireproxy": "up", "tor": "up", "privoxy": "down", "exit_ip": "149.22.82.57",
            "tor_exit_ip": "192.42.116.47", "dns": "127.0.0.1:5353", "boot_id": report_boot,
            "profile_sha": "sha-1",
            "profile_id": profile_id if profile_id is not None else
            (_tor_manager() if mode == "vpn+tor" else _manager()).profile_id(),
        }), "exit_code": 0},
        "disable_ipv6": {"stdout": "ipv6=1\nkatzenpost=0\nbridges=0\n", "exit_code": 0},
    }
    if verify is not None:
        responses["verify.json"] = {"stdout": json.dumps(verify), "exit_code": 0}
    return Shell(responses)


def test_status_is_not_applied_when_the_report_is_from_an_earlier_boot():
    state = asyncio.run(_manager().status(_status_shell(report_boot="old-boot")))
    assert state["applied"] is False
    assert state["stale"] is True
    assert state["ready"] is False


def test_ready_needs_a_passing_verification_for_this_boot():
    fresh = {"passed": True, "at": int(time.time()), "boot_id": "boot-1", "profile_sha": "sha-1",
             "direct_egress": "blocked", "ipv6_egress": "blocked",
             "kill_switch_failover": "held", "dns_resolver_ip": "45.66.33.33"}
    state = asyncio.run(_manager().status(_status_shell(verify=fresh)))
    assert state["applied"] is True
    assert state["verified"] is True
    assert state["ready"] is True


def test_a_failed_probe_keeps_the_computer_blocked():
    failed = {"passed": False, "at": int(time.time()), "boot_id": "boot-1", "profile_sha": "sha-1",
              "direct_egress": "34.28.69.126", "kill_switch_failover": "LEAKED"}
    state = asyncio.run(_manager().status(_status_shell(verify=failed)))
    assert state["applied"] is True
    assert state["verified"] is False
    assert state["ready"] is False


def test_a_verification_from_another_boot_is_not_trusted():
    other = {"passed": True, "at": int(time.time()), "boot_id": "old-boot", "profile_sha": "sha-1"}
    state = asyncio.run(_manager().status(_status_shell(verify=other)))
    assert state["verified"] is False
    assert state["ready"] is False


def test_a_stale_verification_is_not_trusted():
    old = {"passed": True, "at": int(time.time()) - 4000, "boot_id": "boot-1", "profile_sha": "sha-1"}
    state = asyncio.run(_manager().status(_status_shell(verify=old)))
    assert state["verified"] is False
    assert state["ready"] is False


def test_a_verification_for_another_profile_is_not_trusted():
    other = {"passed": True, "at": int(time.time()), "boot_id": "boot-1", "profile_sha": "old-profile"}
    state = asyncio.run(_manager().status(_status_shell(verify=other)))
    assert state["verified"] is False
    assert state["ready"] is False
    assert state["verification"]["same_profile"] is False


def test_a_verification_for_another_configured_profile_is_not_trusted():
    fresh = {"passed": True, "at": int(time.time()), "boot_id": "boot-1", "profile_sha": "sha-1"}
    state = asyncio.run(_manager().status(_status_shell(verify=fresh, profile_id="a-different-profile")))
    assert state["profile_matches"] is False
    assert state["verified"] is False
    assert state["ready"] is False


def test_enforce_refuses_when_recovery_does_not_produce_a_pass(monkeypatch):
    pm = _manager()

    async def not_ready(_shell):
        return {"applied": True, "ok": True, "ready": False, "verified": False,
                "error": "the leak probe did not pass"}

    async def failed_verify(_shell):
        return {"ok": False, "error": "direct egress was reachable"}

    async def ensure_failed(_shell):
        return {"applied": True, "ok": True, "ready": False, "error": "still failing"}

    monkeypatch.setattr(pm, "status", not_ready)
    monkeypatch.setattr(pm, "verify", failed_verify)
    monkeypatch.setattr(pm, "ensure", ensure_failed)
    result = asyncio.run(pm.enforce(Shell()))
    assert result["ok"] is False
    assert "still failing" in result["reason"]


def test_enforce_recovers_when_apply_and_verify_pass(monkeypatch):
    pm = _manager()

    async def not_ready(_shell):
        return {"applied": True, "ok": False, "ready": False, "error": "layer down"}

    async def ensure_ok(_shell):
        return {"applied": True, "ok": True, "ready": True, "verified": True}

    monkeypatch.setattr(pm, "status", not_ready)
    monkeypatch.setattr(pm, "ensure", ensure_ok)
    result = asyncio.run(pm.enforce(Shell()))
    assert result["ok"] is True
    assert result["reason"] == "recovered and verified"


class _Gate:
    def __init__(self, ok: bool):
        self.ok = ok
        self.calls = 0

    async def enforce(self, _shell):
        self.calls += 1
        return {"ok": self.ok, "reason": "verified" if self.ok else "probe failed", "state": {}}


class _Ledger:
    async def open_interval(self, *_a, **_k):
        return None

    async def close_interval(self):
        return None


def _computer(gate: _Gate) -> OpenHandsComputer:
    c = object.__new__(OpenHandsComputer)
    c.privacy = gate
    c.tools = None
    c.checkpoint = None
    c.ledger = _Ledger()
    c._state, c._error, c._sandbox_id, c._created_at = "OFF", "", "sb-1", 0.0
    c._restored, c._boot, c._shell = False, "", None
    c._privacy_required = True
    c._privacy_ready = False
    c._privacy_reason = "not checked"
    c._privacy_checked_at = 0.0
    c._privacy_state = {}
    c._sandbox = {}
    c._lock = asyncio.Lock()

    async def attach(_rec, _timeout):
        c._shell = Shell()

    async def after_start():
        await c._ensure_privacy_gate()

    async def save():
        return None

    async def browser():
        return {"ok": True}

    c._attach = attach
    c._after_start = after_start
    c._save_state = save
    c.provision_browser = browser
    c.note_activity = lambda *_a, **_k: None

    async def resolve(_timeout):
        return {"id": "sb-1", "status": "RUNNING"}

    c._resolve = resolve
    c._agent_url = lambda _rec: "https://agent.invalid"
    return c


def test_ensure_running_keeps_local_computer_available_when_the_gate_failed():
    gate = _Gate(False)
    c = _computer(gate)
    out = asyncio.run(c.ensure_running(timeout=1))
    assert out["ok"] is True
    assert out["local_ready"] is True
    assert out["privacy_ready"] is False
    assert out["external_blocked"] is True
    assert c._state == "ON"


def test_a_new_api_key_does_not_bypass_the_external_gate():
    for key in ("sk-oh-existing", "sk-oh-newly-added"):
        c = _computer(_Gate(False))
        c.api = type("API", (), {"key": key})()
        out = asyncio.run(c.ensure_running(timeout=1))
        assert out["ok"] is True
        assert out["external_blocked"] is True
        assert c._state == "ON"


def test_ensure_running_becomes_ready_only_after_the_gate_passes():
    c = _computer(_Gate(True))
    out = asyncio.run(c.ensure_running(timeout=1))
    assert out["ok"] is True
    assert out["privacy_verified"] is True
    assert c._state == "ON"


def test_status_rechecks_a_remembered_ready_with_the_full_gate():
    gate = _Gate(False)
    c = _computer(gate)
    c._state, c._shell, c._privacy_ready, c._privacy_checked_at = "ON", Shell(), True, 0.0
    c._inflight, c._runs, c._last_activity = 0, 0, time.time()
    c.idle_stop_s, c.workspace, c._last_reason = 300, "/workspace", ""
    out = asyncio.run(c.status())
    assert gate.calls == 1
    assert out["privacy_verified"] is False
    assert out["state"] == "ON"
    assert out["blocked"] is False
    assert out["external_blocked"] is True
    assert out["privacy_reason"] != "verified"


def test_local_shell_still_runs_while_the_external_gate_is_closed():
    gate = _Gate(False)
    c = _computer(gate)
    c._state, c._shell, c._privacy_ready = "ON", Shell(), False
    c._inflight, c._last_activity, c._last_reason, c._runs = 0, time.time(), "", 0
    seen = {}

    async def dispatch(path, payload, timeout):
        seen["path"] = path
        return {"ok": True, "output": "hi", "exit_code": 0}

    c._dispatch = dispatch
    out = asyncio.run(c.call("/computer/exec", {"command": "echo hi"}))
    assert out["ok"] is True
    assert seen["path"] == "/computer/exec"


def test_external_fetch_is_refused_while_the_external_gate_is_closed():
    gate = _Gate(False)
    c = _computer(gate)
    c._state, c._shell, c._privacy_ready = "ON", Shell(), False
    c._inflight, c._last_activity, c._last_reason, c._runs = 0, time.time(), "", 0

    async def dispatch(*_a, **_k):  # pragma: no cover - must never be reached
        raise AssertionError("an external fetch ran while privacy was unverified")

    c._dispatch = dispatch
    with pytest.raises(OpenHandsError) as exc:
        asyncio.run(c.call("/computer/fetch_url", {"url": "https://example.com"}))
    assert exc.value.code == "privacy_blocked"
    assert c._state == "ON"


def test_a_second_ensure_waits_for_the_apply_in_progress_and_reuses_its_result():
    """One apply at a time: a tool or a status poll that arrives mid-apply never restarts the tunnel."""
    pm = _manager()
    seen = {"inflight": 0, "overlaps": 0, "applies": 0}

    async def slow_apply(_shell):
        seen["inflight"] += 1
        seen["overlaps"] = max(seen["overlaps"], seen["inflight"] - 1)
        seen["applies"] += 1
        await asyncio.sleep(0.05)
        seen["inflight"] -= 1
        return {"ready": True, "applied": True, "ok": True, "verified": True}

    pm._ensure = slow_apply
    async def two_callers():
        return await asyncio.gather(pm.ensure(Shell()), pm.ensure(Shell()))
    first, second = asyncio.run(two_callers())
    assert seen["applies"] == 1 and seen["overlaps"] == 0, seen
    assert first["ready"] is True and second["ready"] is True and second.get("reused") is True


def test_a_freshly_applied_layer_is_given_time_to_come_up(monkeypatch):
    """The leak probe is repeated while a just-applied tunnel is still bootstrapping."""
    pm = _manager()
    calls = {"verify": 0, "sleeps": []}

    async def failing_twice(_shell):
        calls["verify"] += 1
        if calls["verify"] <= 2:
            return {"ok": False, "error": "dns did not answer yet"}
        return {"ok": True, "passed": True}

    async def no_wait(seconds):
        calls["sleeps"].append(seconds)

    monkeypatch.setattr(pm, "verify", failing_twice)
    monkeypatch.setattr("blackthorn.privacy.asyncio.sleep", no_wait)
    result = asyncio.run(pm._verify_while_settling(Shell(), budget=120))
    assert result["ok"] is True and result["attempts"] == 3, result
    assert len(calls["sleeps"]) == 2 and all(4 <= s <= 20 for s in calls["sleeps"]), calls["sleeps"]

    calls["verify"] = 100  # never passes from here
    async def never_passes(_shell):
        return {"ok": False, "error": "direct egress reachable"}

    monkeypatch.setattr(pm, "verify", never_passes)
    exhausted = asyncio.run(pm._verify_while_settling(Shell(), budget=0))
    assert exhausted["ok"] is False and "direct egress" in exhausted["error"]


class _SerialGate(_Gate):
    """Like the real layer: a second enforcement started beside the first does not pass."""

    def __init__(self):
        super().__init__(True)
        self.inflight, self.overlaps = 0, 0

    async def enforce(self, _shell):
        self.calls += 1
        self.overlaps = max(self.overlaps, self.inflight)
        self.inflight += 1
        try:
            await asyncio.sleep(0.05)
            ok = self.overlaps == 0
            return {"ok": ok, "reason": "verified" if ok else "privacy probe failed: layer restarting", "state": {}}
        finally:
            self.inflight -= 1

    async def probe(self, _shell):
        return {"ok": True}


def test_a_network_tool_that_arrives_during_start_waits_for_the_start_and_its_privacy_gate():
    """The computer turns on by itself for the agent, and the tool runs only once privacy passed."""
    gate = _SerialGate()
    c = _computer(gate)
    c._inflight, c._last_activity, c._last_reason, c._runs = 0, time.time(), "", 0
    attached = asyncio.Event()

    async def after_start():
        attached.set()
        await asyncio.sleep(0.05)  # the starting task's own gate is still running
        await c._ensure_privacy_gate()

    c._after_start = after_start
    seen = {}

    async def dispatch(path, payload, timeout):
        seen.update(state=c._state, ready=c._privacy_ready)
        return {"ok": True, "path": path}

    c._dispatch = dispatch

    async def scenario():
        starting = asyncio.ensure_future(c.ensure_running())
        await attached.wait()
        assert c._state == "STARTING" and c._shell is not None and not c._privacy_ready
        return await c.call("/computer/fetch_url", {"url": "https://example.com"})

    result = asyncio.run(scenario())
    assert result["ok"] is True, "the call waits for the start instead of being refused"
    assert seen == {"state": "ON", "ready": True}, seen
    assert gate.overlaps == 0, "no second enforcement beside the one the start is running"


def _tor_manager():
    return PrivacyManager(proton_private_key="k" * 44, proton_peer_public_key="p" * 44,
                          proton_endpoint="149.22.82.55:51820", mode="vpn+tor")


def test_a_vpn_plus_tor_layer_without_a_tor_proof_is_not_verified():
    """A pass without the exit address is not proof that the exit is Tor.

    The report that made this test necessary had ``passed: true`` and nothing else: no
    ``tor_confirmed``, no ``tor_exit_ip``. Read as a pass, it presented a Proton-only path as a
    Tor exit. The gate has to refuse that.
    """
    blind = {"passed": True, "at": int(time.time()), "boot_id": "boot-1", "profile_sha": "sha-1",
             "mode": "vpn+tor", "direct_egress": "blocked"}
    state = asyncio.run(_tor_manager().status(_status_shell(verify=blind, mode="vpn+tor")))
    assert state["applied"] is True
    assert state["verified"] is False
    assert state["ready"] is False
    assert state["external_exit_confirmed"] is False
    assert state["verification"]["exit_proof"]["ok"] is False
    assert "tor_exit_ip" in state["verification"]["why"]


def test_a_vpn_plus_tor_layer_with_a_tor_proof_reports_the_tor_exit_as_the_exit():
    proof = {"passed": True, "at": int(time.time()), "boot_id": "boot-1", "profile_sha": "sha-1",
             "mode": "vpn+tor", "direct_egress": "blocked", "vpn_exit_ip": "149.22.82.57",
             "tor_exit_ip": "185.220.101.26", "tor_confirmed": True,
             "proxy_bypass": "tor", "proxy_bypass_exit_ip": "185.220.101.96",
             "dns_resolver_ip": "185.220.100.130", "dns_tunneled": True,
             "ipv6_egress": "blocked", "kill_switch": True, "kill_switch_failover": "held"}
    state = asyncio.run(_tor_manager().status(_status_shell(verify=proof, mode="vpn+tor")))
    assert state["verified"] is True
    assert state["external_exit_ip"] == "185.220.101.26"
    assert state["external_exit_kind"] == "tor"
    assert state["external_exit_confirmed"] is True
    # The Proton address is the uplink, never the external exit.
    assert state["vpn_uplink_ip"] == "149.22.82.57"
    assert state["probes"]["proxy_bypass"] == "tor"
    assert state["tor_exit_ip"] == "185.220.101.26"


def test_a_vpn_plus_tor_layer_whose_unproxied_path_leaks_the_vpn_is_not_verified():
    leak = {"passed": True, "at": int(time.time()), "boot_id": "boot-1", "profile_sha": "sha-1",
            "mode": "vpn+tor", "tor_exit_ip": "185.220.101.26", "tor_confirmed": True,
            "proxy_bypass": "leaked", "proxy_bypass_exit_ip": "149.22.82.57"}
    state = asyncio.run(_tor_manager().status(_status_shell(verify=leak, mode="vpn+tor")))
    assert state["verified"] is False
    assert "proxy_bypass" in state["verification"]["why"]


def test_vpn_mode_reports_the_vpn_address_as_the_exit():
    fresh = {"passed": True, "at": int(time.time()), "boot_id": "boot-1", "profile_sha": "sha-1",
             "direct_egress": "blocked", "tor_exit_ip": "192.42.116.47", "tor_confirmed": False}
    state = asyncio.run(_manager().status(_status_shell(verify=fresh)))
    assert state["external_exit_ip"] == "149.22.82.57"
    assert state["external_exit_kind"] == "vpn"
    assert state["vpn_uplink_ip"] == ""
