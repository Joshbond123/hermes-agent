"""Cloudflare WARP as a layer of the computer's privacy chain: what works, measured, and what cannot.

The requested chain is ``Proton VPN -> Tor -> Cloudflare WARP -> internet``. Two of those hops are
already live and verified on every boot (Proton WireGuard as the uplink, Tor over it as the exit).
The third is not a matter of installing another client, and this module exists so the answer is
evidence rather than opinion. Measured on the deployed machine:

* ``tor_socks5_udp_associate`` - Tor's SOCKS5 port answers *"command not supported"* (``rep=0x07``)
  to ``UDP ASSOCIATE``. Tor carries TCP streams only, so nothing UDP-based can be placed *after*
  Tor, which is exactly where WARP is wanted.
* ``warp_transport`` - Cloudflare WARP is WireGuard (UDP 2408) or MASQUE (HTTP/3, QUIC over UDP).
  Both are UDP. Under the kill switch a direct UDP datagram to the WARP edge fails with ``EPERM``
  before it leaves the machine - the same rule that stops every other leak.
* ``warp_via_proton`` - WARP *can* be carried inside the Proton tunnel if it is placed before Tor,
  but that needs a WireGuard session of its own, and a second concurrent session of the same Proton
  profile is exactly what Proton does not allow: the key roams between the two clients. Measured
  twice on the live machine (``handshake=0`` while the live tunnel kept its session), and this
  repository's own README says it: starting the same profile on a second machine "can cause
  WireGuard endpoint roaming and interrupt the tunnel".

So the honest status is ``blocked`` with one missing prerequisite: a **second Proton WireGuard
profile** (or any second WireGuard peer) for the WARP hop. Nothing here fakes a green light: an
unverified WARP never appears as the exit, and this module never reports ``warp=on`` without a
``cdn-cgi/trace`` answer from Cloudflare saying so.
"""

from __future__ import annotations

import logging
from typing import Any, Dict

log = logging.getLogger("blackthorn.warp")

PROBE_DIR = "/workspace/privacy/chain"
REGISTRATION = "wgcf v2.3.1 (v2.2.28 panics against the current Cloudflare API - measured)"

_UDP_PROBE = (
    "python3 -c \"import socket;s=socket.create_connection(('127.0.0.1',9050),timeout=6);"
    "s.sendall(b'\\x05\\x01\\x00');s.recv(2);"
    "s.sendall(b'\\x05\\x03\\x00\\x01\\x00\\x00\\x00\\x00\\x00\\x00');"
    "rep=s.recv(10);print('rep=0x%02x'%rep[1] if len(rep)>1 else 'short')\""
)
_DIRECT_PROBE = (
    "python3 -c \"import socket;s=socket.socket(socket.AF_INET,socket.SOCK_DGRAM);"
    "s.sendto(b'\\x00'*32,('162.159.192.1',2408));print('allowed')\""
    " 2>&1 | tail -1"
)
PROBE = (
    "set +e\n"
    f"echo tor_udp=$({_UDP_PROBE} 2>&1 | tail -1)\n"
    f"echo direct_udp=$({_DIRECT_PROBE})\n"
    "echo profile=$(test -f /workspace/privacy/chain/warp.conf && echo present || echo absent)\n"
    "echo wireproxy=$(test -x /workspace/privacy/bin/wireproxy && echo present || echo absent)\n"
    "echo wgcf=$(test -x /workspace/privacy/bin/wgcf && echo present || echo absent)\n"
    "echo kill_switch=$(sudo -n nft list table inet blackthorn >/dev/null 2>&1 && echo on || echo off)\n"
)


class WarpLayer:
    """Measures the WARP question on a live computer and reports the honest answer."""

    def __init__(self, remote_dir: str = PROBE_DIR):
        self.remote_dir = remote_dir.rstrip("/")
        self.last: Dict[str, Any] = {}

    async def probe(self, shell: Any) -> Dict[str, Any]:
        facts: Dict[str, str] = {}
        try:
            res = await shell.exec(PROBE, timeout=120)
            for line in str(res.get("stdout") or "").splitlines():
                key, _, value = line.partition("=")
                if key.strip():
                    facts[key.strip()] = value.strip()
        except Exception as exc:  # noqa: BLE001 - an unreachable computer is a reported state
            return {"ok": False, "state": "unknown",
                    "error": f"{type(exc).__name__}: {str(exc)[:160]}"}

        tor_udp = facts.get("tor_udp", "")
        direct = facts.get("direct_udp", "")
        tor_cannot_udp = "0x07" in tor_udp
        direct_blocked = "allowed" not in direct
        if tor_cannot_udp and direct_blocked:
            state = "blocked"
            reason = ("Cloudflare WARP is UDP-only (WireGuard 2408 / MASQUE); Tor's SOCKS5 refuses "
                      "UDP ASSOCIATE and the kill switch drops direct UDP, so WARP cannot sit after "
                      "Tor. Placing it before Tor needs its own WireGuard session, which requires a "
                      "second Proton profile - the current one may not run twice (measured).")
        elif not direct_blocked:
            state = "not used"
            reason = ("direct UDP to the WARP edge is reachable, so WARP could run, but only outside "
                      "the Proton tunnel: that is a leak and it will not be used.")
        else:
            state = "unknown"
            reason = "the WARP transport state could not be measured on this machine"

        out = {
            "ok": True, "state": state, "verified": False, "exit_layer": "tor",
            "reason": reason,
            "prerequisite": ("a second Proton WireGuard profile (or any second WireGuard peer) for "
                             "the WARP hop"),
            "registration": REGISTRATION,
            "evidence": {
                "tor_socks5_udp_associate": tor_udp or "not measured",
                "direct_udp_to_warp_edge": direct or "not measured",
                "warp_profile": facts.get("profile") or "absent",
                "kill_switch": facts.get("kill_switch") or "unknown",
                "wireproxy": facts.get("wireproxy") or "absent",
            },
            "ordering": {
                "requested": "Proton VPN -> Tor -> Cloudflare WARP -> internet",
                "possible_with_one_proton_profile": "Proton VPN -> Tor -> internet",
                "why": "Tor carries TCP only; WARP is UDP only. A UDP hop cannot follow a TCP-only hop.",
            },
            "note": ("WARP is never reported as the exit here. With a second WireGuard peer the hop "
                     "goes between Proton and Tor, and this probe will only show it verified once "
                     "Cloudflare's own cdn-cgi/trace answers warp=on through it."),
        }
        self.last = out
        return out

    def summary(self) -> Dict[str, Any]:
        return dict(self.last) if self.last else {"state": "not measured", "verified": False}
