"""Tor is the exit for everything the computer sends.

The layer has two modes: ``vpn`` (Proton WireGuard exit, Tor answers DNS only) and ``vpn+tor``
(a Tor circuit carried over the tunnel, so the exit a site sees is a Tor exit). The default is
``vpn+tor``: every outbound connection leaves through Tor.
"""

from __future__ import annotations


def test_the_default_exit_is_tor():
    from blackthorn import privacy

    assert privacy.DEFAULT_MODE == "vpn+tor"
    assert privacy.MODES == ("vpn", "vpn+tor")


def test_the_manager_defaults_to_the_tor_exit():
    from blackthorn.privacy import PrivacyManager

    layer = PrivacyManager(proton_private_key="k", proton_peer_public_key="p",
                           proton_endpoint="1.2.3.4:51820")
    assert layer.mode == "vpn+tor"


def test_the_deployment_can_choose_and_says_which():
    from blackthorn.privacy import PrivacyManager

    assert PrivacyManager(proton_endpoint="1.2.3.4:51820", mode="vpn").mode == "vpn"
    # an unknown value must not silently become "no protection"
    assert PrivacyManager(proton_endpoint="1.2.3.4:51820", mode="tor-only").mode == "vpn"


def _services(monkeypatch, **env):
    """The real app wiring: the privacy layer is built with the computer."""
    from blackthorn.app import build_services
    from blackthorn.config import Settings

    monkeypatch.setenv("OPENHANDS_API_KEY", "test-key")     # without it there is no computer at all
    for name, value in env.items():
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)
    return build_services(Settings())


def test_the_running_service_is_wired_to_the_tor_exit(monkeypatch):
    services = _services(monkeypatch, BLACKTHORN_PRIVACY_MODE=None)
    assert services.computer.privacy.mode == "vpn+tor"


async def test_the_environment_can_override_the_exit(monkeypatch):
    """A deployment that needs a plain VPN exit (a site that refuses Tor) says so in the env."""
    services = _services(monkeypatch, BLACKTHORN_PRIVACY_MODE="vpn")
    assert services.computer.privacy.mode == "vpn"


# --------------------------------------------------------------------- what the gate accepts
class _Shell:
    """Answers exec calls from a dict of command-substring -> result."""

    def __init__(self, responses):
        self.responses = responses
        self.commands = []

    async def exec(self, command, timeout=300):
        self.commands.append(command)
        for needle, result in self.responses.items():
            if needle in command:
                return result
        return {"stdout": "", "stderr": "", "exit_code": 0}


def _shell(mac_state: str, mac: str = "02:00:00:00:00:01"):
    import json
    import time

    from .test_privacy_robustness import _manager

    boot = "boot-1"
    verify = {"passed": True, "boot_id": boot, "at": int(time.time()), "tunnel": True,
              "dns_local": True, "kill_switch": True, "direct_blocked": True, "v6_blocked": True}
    identity = {"mac": mac, "mac_state": mac_state, "hostname": "host", "machine_id": "id"}
    return _manager(), _Shell({
        "/proc/sys/kernel/random/boot_id": {"stdout": boot + "\n", "exit_code": 0},
        "verify.json": {"stdout": json.dumps(verify), "exit_code": 0},
        "identity.json": {"stdout": json.dumps(identity), "exit_code": 0},
        "policy.sh verify": {"stdout": json.dumps({"compliant": True}), "exit_code": 0},
        "privacy.sh verify": {"stdout": "", "exit_code": 0},
    })


def test_traffic_through_tor_satisfies_the_gate():
    """The exit, the resolver and the kill switch are what the network gate is about."""
    import asyncio

    manager, shell = _shell("02:aa:bb:cc:dd:ee", mac="02:aa:bb:cc:dd:ee")
    data = asyncio.run(manager.verify(shell))
    assert data["ok"] is True, data.get("error")
    assert data["identity"]["randomized"] is True


def test_a_platform_with_no_interface_to_rename_is_a_reported_limitation():
    """The shell sees only loopback: nothing can be renamed, and nothing is leaked by that."""
    import asyncio

    manager, shell = _shell("skipped: no interface visible to this shell")
    data = asyncio.run(manager.verify(shell))
    assert data["ok"] is True, data.get("error")
    assert any("MAC randomization is not available" in w for w in data.get("warnings") or [])
    assert data["identity"]["limitation"]


def test_a_refusal_on_a_visible_interface_still_fails_the_gate():
    """A real interface that would not change keeps the computer blocked, as before."""
    import asyncio

    manager, shell = _shell("refused by this kernel")
    data = asyncio.run(manager.verify(shell))
    assert data["ok"] is False
    assert "MAC" in data["error"]


def test_a_sandbox_that_remembers_another_mode_is_told_the_new_one():
    """The script persists the mode, so a plain apply would keep the old exit for ever."""
    import asyncio
    import json

    from .test_privacy_robustness import _manager

    manager = _manager()
    manager.mode = "vpn+tor"
    shell = _Shell({
        "status.json": {"stdout": json.dumps({"mode": "vpn", "applied": True}), "exit_code": 0},
        "privacy.sh mode vpn+tor": {"stdout": json.dumps({"ok": True}), "exit_code": 0},
    })

    async def stop_after_switch(*_a, **_k):
        raise RuntimeError("stop here")

    manager._verify_while_settling = stop_after_switch
    try:
        asyncio.run(manager._ensure(shell))
    except RuntimeError:
        pass
    assert any("mode vpn+tor" in c for c in shell.commands), shell.commands
