"""A status report must never be able to undo a successful apply.

The field bug: ``grep -c`` and ``pgrep -c`` print ``0`` and exit non-zero, so ``|| echo 0``
appended a second zero. ``int("0 0")`` raised ``ValueError`` inside ``_components``, which
``status`` called, which ``ensure`` called *after* the layer was applied. The application saw
an exception, logged "privacy apply failed", and re-applied forever — leaving the machine
direct-egress whenever the loop was not mid-apply.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from blackthorn.privacy import PrivacyManager, _int


class FakeShell:
    """Answers exec calls from a dict of command-substring -> result."""

    def __init__(self, responses=None, default=None):
        self.responses = responses or {}
        self.default = default or {"stdout": "", "stderr": "", "exit_code": 0}
        self.commands = []

    async def exec(self, command, timeout=300):
        self.commands.append(command)
        for needle, result in self.responses.items():
            if needle in command:
                return result
        return self.default


def _manager():
    return PrivacyManager(proton_private_key="k" * 44, proton_peer_public_key="p" * 44,
                          proton_endpoint="149.22.82.55:51820")


@pytest.mark.parametrize("value,expected", [
    ("0 0", 0), ("", 0), (None, 0), ("3", 3), ("0", 0), ("sudo: a password is required", 0),
])
def test_int_tolerates_shell_noise(value, expected):
    assert _int(value) == expected


def test_components_survive_double_zero_from_grep_and_pgrep():
    pm = _manager()
    data = {"wireproxy": "up", "tor": "up", "exit_ip": "149.22.82.57",
            "tor_exit_ip": "192.42.116.47", "dns": "127.0.0.1:5353", "kill_switch": True}
    comps = pm._components(data, {"bridges": "0 0", "katzenpost": "0 0", "ipv6": "1"})
    by_name = {c["name"]: c["status"] for c in comps}
    assert by_name["Bridges"] == "NOT SUPPORTED"
    assert by_name["Katzenpost"] == "NOT VERIFIED"
    assert by_name["IPv6"] == "BLOCKED"


def test_status_degrades_instead_of_raising_on_garbage_probe():
    pm = _manager()
    shell = FakeShell({
        "/proc/sys/kernel/random/boot_id": {"stdout": "boot-1\n", "exit_code": 0},
        "status.json": {"stdout": json.dumps({"ok": True, "mode": "vpn+tor", "kill_switch": True,
                                              "wireproxy": "up", "tor": "up",
                                              "exit_ip": "1.2.3.4", "tor_exit_ip": "5.6.7.8",
                                              "dns": "127.0.0.1:5353", "boot_id": "boot-1"}), "exit_code": 0},
        "disable_ipv6": {"stdout": "ipv6=1\nkatzenpost=0 0\nbridges=0 0\n", "exit_code": 0},
    })
    state = asyncio.run(pm.status(shell))
    assert state["applied"] is True
    assert isinstance(state.get("components"), list)
    assert state["configured"] is True, "without it the panel says that no VPN profile exists"
    assert asyncio.run(pm.status(FakeShell()))["configured"] is True      # nothing applied yet
    assert asyncio.run(PrivacyManager().status(shell))["configured"] is False


@pytest.mark.parametrize("address,valid", [
    ("10.2.0.2/32", True), ("10.2.0.2/32, 2a07:b944::2:2/128", True), ("", True), ("not an address", False),
])
def test_the_address_line_is_accepted_the_way_proton_writes_it(address, valid):
    pm = PrivacyManager(proton_private_key="k" * 43 + "=", proton_peer_public_key="p" * 43 + "=",
                        proton_endpoint="149.22.82.55:51820", proton_address=address)
    assert pm.valid is valid, pm.profile_problems()


def test_ensure_reports_success_even_when_the_report_breaks(monkeypatch):
    pm = _manager()

    async def boom(*_a, **_k):
        raise ValueError("invalid literal for int() with base 10: '0 0'")

    async def applied(*_a, **_k):
        return {"ok": True, "exit_code": 0, "output": "", "error": ""}

    monkeypatch.setattr(pm, "_ship", applied)
    monkeypatch.setattr(pm, "_run", applied)
    monkeypatch.setattr(pm, "status", boom)
    state = asyncio.run(pm.ensure(FakeShell()))
    assert state["apply"]["ok"] is True
    assert state["ok"] is True
    assert state["report_error"] == "ValueError"
