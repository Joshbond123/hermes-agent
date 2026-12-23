"""The relay that carries the agent runtime's own TLS connections through the tunnel, and the
firewall rule that sends them there."""
from __future__ import annotations

import asyncio
import importlib.util
import socket
import pathlib
import struct

import pytest

ASSET = pathlib.Path(__file__).resolve().parents[1] / "computer_assets" / "privacy"
spec = importlib.util.spec_from_file_location("tunnel_proxy", ASSET / "tunnel_proxy.py")
tunnel_proxy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tunnel_proxy)

PRIVACY_SH = (ASSET / "privacy.sh").read_text()

# /proc/net/tcp prints an address as a little-endian word: 104.20.19.245 -> F5 13 14 68.
RUNTIME_LINE = "   0: 8B50080A:B58C F5131468:01BB 01 00000000:00000000 00:00000000 00000000 10001 0 20000 1"
ROOT_LINE = "   1: 8B50080A:B58D F5131468:01BB 01 00000000:00000000 00:00000000 00000000     0 0 20001 1"
PRIVATE_LINE = "   2: 8B50080A:B58E 8216020A:E826 01 00000000:00000000 00:00000000 00000000 10001 0 20002 1"
OTHER_PORT_LINE = "   3: 8B50080A:B58F F5131468:1F90 01 00000000:00000000 00:00000000 00000000 10001 0 20003 1"
CLOSED_LINE = "   4: 8B50080A:B590 F5131468:01BB 06 00000000:00000000 00:00000000 00000000 10001 0 20004 1"
PROC_NET_TCP = ("  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n"
                + "\n".join((RUNTIME_LINE, ROOT_LINE, PRIVATE_LINE, OTHER_PORT_LINE, CLOSED_LINE)))


def test_socks5_request_names_the_original_destination_as_an_address():
    assert tunnel_proxy.socks5_greeting() == b"\x05\x01\x00"
    assert tunnel_proxy.socks5_connect_request("104.20.19.245", 443) == b"\x05\x01\x00\x01\x68\x14\x13\xf5\x01\xbb"


def test_only_the_runtime_s_direct_public_tls_connections_are_selected():
    # The regular user's established connection to a public address on 443 is the one to move.
    # Root's (the leak check's own probe), private destinations, other ports and closed
    # connections are left alone.
    assert tunnel_proxy.direct_tls_sockets(PROC_NET_TCP) == [("104.20.19.245", 443, 10001)]


def test_original_destination_is_read_from_the_sockaddr_the_kernel_returns():
    # struct sockaddr_in: family, port (network order), address.
    raw = struct.pack("=H", 2) + struct.pack("!H", 443) + socket.inet_aton("104.20.19.245") + b"\x00" * 8

    class FakeSocket:
        def getsockopt(self, level, option, length):
            assert (level, option, length) == (socket.SOL_IP, tunnel_proxy.SO_ORIGINAL_DST, 16)
            return raw

    assert tunnel_proxy.original_destination(FakeSocket()) == ("104.20.19.245", 443)


def test_direct_tls_sockets_decodes_the_kernel_s_little_endian_address():
    assert tunnel_proxy.direct_tls_sockets(
        "header\n   0: 00000000:0000 0100007F:01BB 01 0:0 0:0 0 1000 0 1 1") == []
    assert tunnel_proxy.is_private("10.2.22.130") and tunnel_proxy.is_private("127.0.0.1")
    assert not tunnel_proxy.is_private("104.20.19.245")


async def _fake_socks(reply: bytes, seen: list):
    async def handle(reader, writer):
        seen.append(await reader.readexactly(3))
        writer.write(b"\x05\x00")
        await writer.drain()
        seen.append(await reader.readexactly(10))
        writer.write(reply)
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    return server, server.sockets[0].getsockname()[1]


async def test_handshake_sends_greeting_then_connect_and_accepts_a_granted_reply():
    seen: list = []
    server, port = await _fake_socks(b"\x05\x00\x00\x01" + b"\x00" * 6, seen)
    async with server:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        await tunnel_proxy.socks5_connect(reader, writer, "104.20.19.245", 443)
        writer.close()
    assert seen == [b"\x05\x01\x00", tunnel_proxy.socks5_connect_request("104.20.19.245", 443)]


async def test_handshake_fails_when_the_tunnel_cannot_reach_the_destination():
    seen: list = []
    server, port = await _fake_socks(b"\x05\x05\x00\x01" + b"\x00" * 6, seen)
    async with server:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        with pytest.raises(ConnectionError, match="could not reach"):
            await tunnel_proxy.socks5_connect(reader, writer, "104.20.19.245", 443)
        writer.close()


def test_firewall_redirects_only_regular_users_traffic_and_only_to_public_addresses():
    rules = PRIVACY_SH[PRIVACY_SH.index("apply_kill() {"):PRIVACY_SH.index("drop_kill() {")]
    line = next(l.strip() for l in rules.splitlines() if "redirect to :$redirect_to" in l)
    # Root is excluded so the leak check's direct probe keeps measuring the firewall itself.
    assert line.startswith("meta skuid != 0 ")
    # Every port but 53 (which the DNS rule above owns): the exit is a property of the machine,
    # not of one well-known port, so `curl --noproxy` cannot pick a different door.
    assert "tcp dport != 53 redirect to :$redirect_to" in line
    for private in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16", "127.0.0.0/8"):
        assert private in line, private
    # Where it points is the mode's decision: the tunnel proxy when the VPN is the exit, the Tor
    # relay when Tor is (the relay dials Tor's SOCKS port, so the request really leaves by Tor).
    assert 'local redirect_to="$TUNNEL_PROXY_PORT"' in rules
    assert 'redirect_to="$TOR_RELAY_PORT"' in rules
    # The two drop rules the security policy verifies are still there.
    assert "ip daddr 169.254.0.0/16 drop" in rules and "ip daddr 10.0.0.0/8 drop" in rules


def test_lifecycle_starts_the_relay_before_the_rules_and_moves_open_connections_after():
    apply = PRIVACY_SH[PRIVACY_SH.index("\napply() {"):PRIVACY_SH.index("\nheal() {")]
    assert apply.index("start_tunnel_proxy ||") < apply.index("apply_kill ||") < apply.index("reroute_runtime_tls")
    assert PRIVACY_SH.count("TUNNEL_PROXY_PORT=25346") == 1
    heal = PRIVACY_SH[PRIVACY_SH.index("\nheal() {"):PRIVACY_SH.index("\nwatch() {")]
    assert "start_tunnel_proxy || true" in heal
    assert "start_tor_relay || true" in heal, "nothing restarted the relay every unproxied program uses"
    watch = PRIVACY_SH[PRIVACY_SH.index("\nwatch() {"):]
    assert "layer_lock 0" in watch and "heal" in watch, "the watchdog must not fight an apply or a leak test"
    assert '"tunnel_proxy":"%s"' in PRIVACY_SH, "the status reports whether the relay is up"


def test_the_relay_is_shipped_to_the_computer_with_the_other_assets():
    source = (pathlib.Path(__file__).resolve().parents[1] / "privacy.py").read_text()
    assert '"tunnel_proxy.py"' in source
    assert struct.pack("!H", 443) == b"\x01\xbb"
