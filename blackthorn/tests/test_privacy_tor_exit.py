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
