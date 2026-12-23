"""The privacy chain, the WARP answer and the dashboard must be measured, never assumed."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from blackthorn.health import HealthDashboard  # noqa: E402
from blackthorn.warp import WarpLayer  # noqa: E402


class Shell:
    """A sandbox shell that answers with a dict of stdout keyed by a marker in the command."""

    def __init__(self, answers):
        self.answers = answers
        self.commands = []

    async def exec(self, command, timeout=60):
        self.commands.append(command)
        for marker, out in self.answers.items():
            if marker in command:
                return {"exit_code": 0, "stdout": out}
        return {"exit_code": 0, "stdout": ""}


@pytest.mark.asyncio
async def test_warp_is_reported_blocked_with_evidence_not_guessed():
    shell = Shell({"tor_udp=": "tor_udp=rep=0x07\ndirect_udp=blocked:Operation not permitted\n"
                              "profile=present\nwireproxy=present\nkill_switch=on\n"})
    out = await WarpLayer().probe(shell)
    assert out["state"] == "blocked"
    assert out["verified"] is False, "an unverified WARP must never read as verified"
    assert "0x07" in out["evidence"]["tor_socks5_udp_associate"]
    assert "Proton" in out["prerequisite"]


@pytest.mark.asyncio
async def test_warp_is_not_used_when_direct_udp_would_work_but_leaks():
    shell = Shell({"tor_udp=": "tor_udp=rep=0x07\ndirect_udp=allowed\nprofile=present\nkill_switch=off\n"})
    out = await WarpLayer().probe(shell)
    assert out["state"] == "not used"
    assert "leak" in out["reason"]


@pytest.mark.asyncio
async def test_warp_probe_survives_an_unreachable_computer():
    class Broken:
        async def exec(self, command, timeout=60):
            raise RuntimeError("sandbox down")

    out = await WarpLayer().probe(Broken())
    assert out["ok"] is False and out["state"] == "unknown"


FACTS = (
    "exec=bt-1700000000-42\n"
    "python=3.13.5\nnode=v24.22.3\npip=pip 26.2.2\n"
    "dns=ok\nhttps=200\nexit_ip=192.42.116.45\ndirect_exit=192.42.116.45\nv6=000\n"
    "tor={\"IsTor\":true,\"IP\":\"192.42.116.45\"}\n"
    "nuclei=Nuclei Engine Version: v3.11.1\nbins=3\nledger={\"apt\": [\"nmap\"]}\n"
)


@pytest.mark.asyncio
async def test_dashboard_rows_are_proofs_not_config_reads():
    power = type("P", (), {"_shell": Shell({"echo \"exec=": FACTS}), "privacy": None})()
    services = type("S", (), {"power": power})()
    report = await HealthDashboard(services).report()
    rows = {row["component"]: row for row in report["rows"]}
    assert rows["computer execution"]["state"] == "verified"
    assert rows["sandbox internet"]["state"] == "verified"
    assert rows["tor circuit"]["state"] == "verified"
    assert rows["nuclei"]["state"] == "verified"
    # The unproxied request left from the same address as the chain exit: that is the proof that
    # nothing bypassed the relay, and it must be stated as such rather than as a leak.
    assert rows["privacy route"]["state"] == "verified"
    assert "ipv6" in " ".join(rows).lower()


@pytest.mark.asyncio
async def test_a_failed_probe_is_failed_not_green():
    facts = FACTS.replace("https=200", "https=000").replace("nuclei=Nuclei Engine Version: v3.11.1",
                                                             "nuclei=missing")
    power = type("P", (), {"_shell": Shell({"echo \"exec=": facts}), "privacy": None})()
    services = type("S", (), {"power": power})()
    rows = {r["component"]: r for r in (await HealthDashboard(services).report())["rows"]}
    assert rows["sandbox internet"]["state"] == "failed"
    assert rows["nuclei"]["state"] == "failed"


@pytest.mark.asyncio
async def test_the_dashboard_says_unknown_without_a_computer():
    power = type("P", (), {"_shell": None, "privacy": None})()
    services = type("S", (), {"power": power})()
    rows = (await HealthDashboard(services).report())["rows"]
    assert rows[0]["state"] == "unknown"


@pytest.mark.asyncio
async def test_rotation_reports_the_truth_including_no_change():
    """A fixed WireGuard peer cannot change its address; saying "rotated" would be a lie."""
    from blackthorn.privacy import PrivacyManager

    class Store:
        def __init__(self):
            self.saved = {}

        async def get_setting(self, key):
            return self.saved.get(key, "")

        async def set_setting(self, key, value):
            self.saved[key] = value

    manager = PrivacyManager(store=Store())
    states = [{"external_exit_ip": "1.1.1.1", "mode": "vpn", "verified": True, "ready": True}]
    calls = {"n": 0}

    async def fake_status(shell):
        state = states[min(calls["n"], len(states) - 1)]
        calls["n"] += 1
        holy = dict(state)
        holy["external_exit_ip"] = state["external_exit_ip"]
        return holy

    manager.status = fake_status  # type: ignore[assignment]

    async def fake_run(shell, *args, timeout=300):
        return {"ok": True, "output": "rotated"}

    manager._run = fake_run  # type: ignore[assignment]

    import blackthorn.privacy as mod

    async def no_sleep(*_a, **_k):
        return None

    clock = {"n": 0}

    def fake_time():
        clock["n"] += 1
        # the loop polls for 90 s of wall clock; jump past it so the test does not wait
        return 1000.0 + (0.0 if clock["n"] < 4 else 10_000.0)

    real_sleep, real_time = mod.asyncio.sleep, mod.time.time
    mod.asyncio.sleep = no_sleep
    mod.time.time = fake_time
    try:
        out = await manager.rotate(object(), reason="test")
    finally:
        mod.asyncio.sleep, mod.time.time = real_sleep, real_time
    assert out["changed"] is False
    assert "does not" in out["note"] and "vpn+tor" in out["note"]
    history = await manager.rotation_history()
    assert history and history[-1]["changed"] is False


@pytest.mark.asyncio
async def test_a_rotated_session_key_is_healed_instead_of_failing_the_call():
    """Measured live: after a sandbox reboot the app kept answering 401 with the old key while a
    fresh client ran commands fine - the machine was up and the app never looked again."""
    from blackthorn.openhands_computer import OpenHandsComputer, OpenHandsError

    class Api:
        def __init__(self):
            self.finds = 0

        async def find(self, sid):
            self.finds += 1
            return {"id": sid, "session_api_key": "new-key",
                    "exposed_urls": [{"name": "AGENT_SERVER", "url": "https://agent.example"}]}

    class FakeShell:
        def __init__(self, http, url, key):
            self.url, self.key = url, key

        async def alive(self, timeout=15.0):
            if self.key != "new-key":
                raise OpenHandsError("session_key_stale", "The sandbox rejected its session key")
            return {"ok": True}

    computer = object.__new__(OpenHandsComputer)
    computer._sandbox_id, computer._sandbox = "sb-1", {}
    computer._shell, computer._netns_ok = FakeShell(None, "u", "old-key"), True
    import httpx
    import blackthorn.openhands_computer as mod

    computer.http, computer.api = httpx.AsyncClient(), Api()
    real_shell, mod.SandboxShell = mod.SandboxShell, FakeShell
    try:
        assert await computer._refresh_shell_key() is True
    finally:
        mod.SandboxShell = real_shell
    assert computer._shell.key == "new-key"
    mod.SandboxShell = FakeShell
    computer._shell = FakeShell(None, "u", "new-key")

    calls = {"n": 0}

    async def flaky():
        calls["n"] += 1
        if calls["n"] == 1:
            raise OpenHandsError("session_key_stale", "The sandbox rejected its session key")
        return "done"

    try:
        assert await computer._with_fresh_key(flaky) == "done"
        assert calls["n"] == 2
    finally:
        mod.SandboxShell = real_shell
        await computer.http.aclose()


@pytest.mark.asyncio
async def test_rotation_asks_again_when_the_first_newnym_keeps_the_same_exit():
    """Measured live: `newnym: true` and the address stayed 185.220.100.254 for 90 s."""
    from blackthorn.privacy import PrivacyManager

    class Store:
        async def get_setting(self, key):
            return ""

        async def set_setting(self, key, value):
            pass

    manager = PrivacyManager(store=Store())
    seen = {"n": 0}

    async def fake_status(shell):
        seen["n"] += 1
        # the same address through the whole first attempt, a new one during the second
        ip = "1.1.1.1" if seen["n"] <= 20 else "2.2.2.2"
        return {"external_exit_ip": ip, "mode": "vpn+tor", "verified": True, "ready": True}

    manager.status = fake_status  # type: ignore[assignment]
    calls = {"n": 0}

    async def fake_run(shell, *args, timeout=300):
        calls["n"] += 1
        return {"ok": True, "output": '{"ok":true,"newnym":true}'}

    manager._run = fake_run  # type: ignore[assignment]

    import blackthorn.privacy as mod

    async def no_sleep(*_a, **_k):
        return None

    clock = {"n": 0}

    def fake_time():
        clock["n"] += 1
        return 1000.0 + clock["n"] * 3.0        # ~15 polls per 45 s attempt

    real_sleep, real_time = mod.asyncio.sleep, mod.time.time
    mod.asyncio.sleep, mod.time.time = no_sleep, fake_time
    try:
        out = await manager.rotate(object(), reason="test")
    finally:
        mod.asyncio.sleep, mod.time.time = real_sleep, real_time
    assert calls["n"] >= 2, "a rotation that did not move must try again before reporting"
    assert out["changed"] is True


@pytest.mark.asyncio
async def test_rotation_measures_the_live_address_not_the_stored_status():
    """Three rotations reported the same address because nothing refreshed the stored status file."""
    from blackthorn.privacy import PrivacyManager

    class Store:
        async def get_setting(self, key):
            return ""

        async def set_setting(self, key, value):
            pass

    class Shell:
        def __init__(self):
            self.probes = 0

        async def exec(self, command, timeout=60):
            if "api.ipify.org" in command:
                self.probes += 1
                return {"exit_code": 0, "stdout": "9.9.9.9" if self.probes == 1 else "8.8.8.8"}
            return {"exit_code": 0, "stdout": ""}

    manager = PrivacyManager(store=Store())
    shell = Shell()

    async def stale_status(_shell):
        return {"external_exit_ip": "0.0.0.0", "mode": "vpn+tor", "verified": True, "ready": True}

    manager.status = stale_status  # type: ignore[assignment]

    async def fake_run(*_a, **_k):
        return {"ok": True, "output": '{"ok":true,"newnym":true}'}

    manager._run = fake_run  # type: ignore[assignment]
    import blackthorn.privacy as mod

    async def no_sleep(*_a, **_k):
        return None

    real_sleep = mod.asyncio.sleep
    mod.asyncio.sleep = no_sleep
    try:
        out = await manager.rotate(shell, reason="test")
    finally:
        mod.asyncio.sleep = real_sleep
    assert out["before"] == "9.9.9.9" and out["after"] == "8.8.8.8"
    assert out["changed"] is True


@pytest.mark.asyncio
async def test_a_listening_proxy_with_a_dead_tunnel_is_not_healthy():
    """The owner's bug: 8118 was listening, no request passed, and every command failed exit 6/7."""
    from blackthorn.privacy import PrivacyManager

    class Shell:
        def __init__(self, answer=""):
            self.answer = answer

        async def exec(self, command, timeout=60):
            if "privacy.sh probe" in command:
                return {"exit_code": 0, "stdout": "ok"}
            if "api.ipify.org" in command:
                return {"exit_code": 0, "stdout": self.answer}
            return {"exit_code": 0, "stdout": ""}

    manager = PrivacyManager()
    dead = await manager.probe(Shell(""))
    assert dead["ok"] is False and "no request passed" in dead["detail"]
    alive = await manager.probe(Shell("192.42.116.5\n"))
    assert alive["ok"] is True and "192.42.116.5" in alive["detail"]


@pytest.mark.asyncio
async def test_the_exec_prefix_does_not_export_a_proxy_that_is_not_listening():
    """Measured: HTTP_PROXY=http://127.0.0.1:8118 pointed at nothing after a resume."""
    import subprocess
    from blackthorn.privacy import PrivacyManager

    prefix = PrivacyManager.env_prefix()
    assert "/dev/tcp/127.0.0.1/8118" in prefix, "the prefix must test the proxy before exporting it"
    assert "is not listening" in prefix, "and it must say what is wrong when it is down"
    # it is still valid shell that runs the rest of the command
    res = subprocess.run(["bash", "-c", prefix + "echo BODY_RAN"], capture_output=True, text=True)
    assert res.returncode == 0 and "BODY_RAN" in res.stdout
    # A command that worked says nothing: the notice used to be the last line of every output, and a
    # file transfer that read that line as a byte count failed on it.
    assert "[blackthorn]" not in res.stderr + res.stdout
    res = subprocess.run(["bash", "-c", prefix + "echo BODY_RAN; exit 7"], capture_output=True, text=True)
    assert res.returncode == 7 and res.stdout == "BODY_RAN\n"
    assert "[blackthorn] the privacy chain is down" in res.stderr


async def test_a_command_in_the_closed_gate_is_told_that_the_gate_is_closed():
    """An empty namespace has no loopback, so the ordinary prefix always blamed the chain."""
    import subprocess
    from blackthorn.privacy import PrivacyManager

    prefix = PrivacyManager.offline_prefix("system DNS does not resolve $(touch /tmp/pwned) 'x'")
    good = subprocess.run(["bash", "-c", prefix + "echo 42"], capture_output=True, text=True)
    assert (good.returncode, good.stdout, good.stderr) == (0, "42\n", "")
    bad = subprocess.run(["bash", "-c", prefix + "exit 6"], capture_output=True, text=True)
    assert bad.returncode == 6 and "without a network" in bad.stderr
    assert "system DNS does not resolve" in bad.stderr and "chain is down" not in bad.stderr


class _LinkShell:
    """A machine whose chain is broken until ``privacy.sh repair`` runs."""

    def __init__(self, detail="system DNS does not resolve", repairable=True):
        self.detail, self.repairable, self.up, self.commands = detail, repairable, False, []

    async def exec(self, cmd, timeout=30):
        self.commands.append(cmd)
        if "privacy.sh repair" in cmd:
            self.up = self.repairable
        if "privacy.sh probe" in cmd or "privacy.sh repair" in cmd:
            return {"exit_code": 0 if self.up else 1, "stdout": "ok" if self.up else self.detail, "output": self.detail}
        if "api.ipify.org" in cmd:
            return {"exit_code": 0, "stdout": "203.0.113.5" if self.up else ""}
        return {"exit_code": 0, "stdout": ""}


async def test_one_slow_answer_is_repaired_before_the_gate_closes():
    """Measured live: one failed lookup closed the gate, and the re-apply it started broke the next."""
    from blackthorn.privacy import PrivacyManager

    layer = PrivacyManager(mode="vpn+tor")
    shell = _LinkShell()
    result = await layer.check(shell)
    assert result["ok"] and result["repaired"], result
    assert not [c for c in shell.commands if "privacy.sh apply" in c or "privacy.sh verify" in c]
    # a repair that does not help is still a closed gate
    assert not (await layer.check(_LinkShell(repairable=False)))["ok"]


async def test_a_missing_kernel_rule_is_never_repaired_quietly():
    from blackthorn.privacy import PrivacyManager

    for detail in ("kill switch absent from the kernel", "status is from another boot", "quarantined by the control plane"):
        shell = _LinkShell(detail)
        assert not (await PrivacyManager(mode="vpn+tor").check(shell))["ok"]
        assert not [c for c in shell.commands if "repair" in c], detail
