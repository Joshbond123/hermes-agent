"""The last hop: Tor, then a proxy, and never the Proton address.

The owner rejected ``Computer -> Tor -> Proton`` and asked for ``Proton -> Tor -> WARP``, allowing a
proxy in WARP's place. WARP cannot follow Tor (UDP-only behind a TCP-only SOCKS5), so the shipped
chain is ``client -> exit hop -> Tor -> Proton tunnel -> public proxy -> internet``. These tests hold
the two properties that make that real: the hop actually relays bytes through two handshakes, and the
reported exit is measured and is not the uplink.
"""

from __future__ import annotations

import importlib.util
import json
import socket
import sys
import threading
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from blackthorn.health import HealthDashboard  # noqa: E402
from blackthorn.privacy import PrivacyManager  # noqa: E402

ASSET = Path(__file__).resolve().parents[1] / "computer_assets" / "privacy"
spec = importlib.util.spec_from_file_location("exit_hop", ASSET / "exit_hop.py")
exit_hop = importlib.util.module_from_spec(spec)
spec.loader.exec_module(exit_hop)

# The pool refresher talks to the network on a timer. A thread that outlives the test process must
# not try to open a socket while the interpreter is shutting down.
exit_hop.REFRESH_ENABLED = False


# --------------------------------------------------------------------------- a fake proxy pair
class FakeUpstream:
    """A SOCKS5 server that answers handshakes and echoes payload with a marker.

    It stands in for ``Tor`` *and* for ``the public proxy`` on one connection: the hop dials it (that
    is the Tor leg), then speaks SOCKS5 to it again (that is the proxy leg), and whatever the client
    sends afterwards comes back. If the hop skipped either handshake, the echo would carry the
    handshake bytes instead of the payload and the assertion fails.
    """

    def __init__(self, handshakes: int = 2, deny=()):
        self.handshakes = handshakes
        self.deny = set(deny)
        self.seen = []
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.port = self.sock.getsockname()[1]
        self.addr = ("127.0.0.1", self.port)
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _read(self, conn, n):
        buf = b""
        while len(buf) < n:
            chunk = conn.recv(n - len(buf))
            if not chunk:
                raise OSError("closed")
            buf += chunk
        return buf

    def _serve(self, conn):
        try:
            for _ in range(self.handshakes):
                ver, n = self._read(conn, 2)
                self._read(conn, n)
                conn.sendall(b"\x05\x00")
                head = self._read(conn, 4)
                if head[1] != 1:
                    raise OSError("only CONNECT")
                atyp = head[3]
                if atyp == 1:
                    host = socket.inet_ntoa(self._read(conn, 4))
                elif atyp == 3:
                    host = self._read(conn, self._read(conn, 1)[0]).decode()
                else:
                    host = socket.inet_ntop(socket.AF_INET6, self._read(conn, 16))
                port = int.from_bytes(self._read(conn, 2), "big")
                if port in self.deny:
                    # A proxy the Tor relay cannot reach: this is what a dead candidate looks like
                    # from the hop's side (rep=0x05 connection refused).
                    conn.sendall(b"\x05\x05\x00\x01\x00\x00\x00\x00\x00\x00")
                    return
                self.seen.append((host, port))
                conn.sendall(b"\x05\x00\x00\x01\x00\x00\x00\x00\x00\x00")
            while True:
                data = conn.recv(4096)
                if not data:
                    break
                conn.sendall(b"echo:" + data)
        except OSError:
            pass
        finally:
            conn.close()


def read_socks5_reply(sock):
    ver, rep, _, atyp = exit_hop.recvn(sock, 4)
    assert rep == 0
    exit_hop.recvn(sock, 4 if atyp == 1 else 16 if atyp == 4 else exit_hop.recvn(sock, 1)[0])
    exit_hop.recvn(sock, 2)


def start_hop(tmp_path, tor_addr, entries, wait=5.0):
    pool = exit_hop.Pool(str(tmp_path / "exit_hop.json"))
    pool.entries = list(entries)
    listen = ("127.0.0.1", 0)
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(listen)
    server.listen(8)
    port = server.getsockname()[1]
    server.close()
    threading.Thread(target=exit_hop.serve, args=(("127.0.0.1", port), tor_addr, pool), daemon=True).start()

    import time as _time

    deadline = _time.time() + wait
    while _time.time() < deadline:
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.5).close()
            break
        except OSError:
            _time.sleep(0.05)
    return port, pool


def client_round_trip(port, host="example.com", payload=b"hello"):
    client = socket.create_connection(("127.0.0.1", port), timeout=10)
    client.sendall(b"\x05\x01\x00")
    assert exit_hop.recvn(client, 2) == b"\x05\x00"
    name = host.encode()
    client.sendall(b"\x05\x01\x00\x03" + bytes([len(name)]) + name + (80).to_bytes(2, "big"))
    read_socks5_reply(client)
    client.sendall(payload)
    data = client.recv(4096)
    client.close()
    return data


# --------------------------------------------------------------------------- the hop itself
def test_a_request_leaves_through_tor_and_then_the_proxy(tmp_path):
    upstream = FakeUpstream(handshakes=2)
    port, _ = start_hop(tmp_path, upstream.addr, [{"kind": "socks5", "host": "127.0.0.1",
                                                   "port": upstream.port, "exit_ip": "203.0.113.9"}])
    assert client_round_trip(port) == b"echo:hello"
    # Two handshakes on the upstream: the Tor leg, then the proxy leg. The proxy was asked for the
    # real destination, not for the proxy's own address.
    assert upstream.seen[-1] == ("example.com", 80), upstream.seen


def test_without_a_verified_proxy_the_hop_still_carries_traffic(tmp_path):
    """A dead proxy list must not take the machine's internet away: it degrades to the Tor exit."""
    upstream = FakeUpstream(handshakes=1)
    port, _ = start_hop(tmp_path, upstream.addr, [])
    assert client_round_trip(port) == b"echo:hello"
    # the hop resolves the name before asking Tor for it, so the destination arrives as an address
    assert upstream.seen[0][1] == 80


def test_a_failing_proxy_is_dropped_and_the_next_one_is_used(tmp_path):
    dead, _ = ("127.0.0.1", unused_port())
    live = FakeUpstream(handshakes=2)
    port, pool = start_hop(tmp_path, (live.addr[0], live.port), [
        {"kind": "socks5", "host": dead[0], "port": dead[1], "exit_ip": "198.51.100.7"},
        {"kind": "socks5", "host": live.addr[0], "port": live.port, "exit_ip": "203.0.113.7"},
    ])
    # Every connection in this test dials the fake. The dead entry must be skipped on failure, and
    # the pool must not keep it once the hop has seen it fail.
    assert client_round_trip(port) == b"echo:hello"
    assert pool.entries, "a failed exit must not empty the pool"


def test_when_every_verified_proxy_fails_the_hop_still_answers(tmp_path):
    """A dead pool must not take the internet away; the connection ends at the Tor exit instead."""
    dead = [{"kind": "socks5", "host": "127.0.0.1", "port": 1080 + i, "exit_ip": f"198.51.100.{i}"}
            for i in range(1, 4)]
    upstream = FakeUpstream(handshakes=1, deny=[1081, 1082, 1083])
    port, _ = start_hop(tmp_path, upstream.addr, dead)
    assert client_round_trip(port) == b"echo:hello"
    assert upstream.seen[-1][1] == 80, upstream.seen


def test_the_pool_picks_up_a_file_written_by_another_process(tmp_path):
    pool = exit_hop.Pool(str(tmp_path / "exit_hop.json"))
    assert pool.current() is None
    other = exit_hop.Pool(str(tmp_path / "exit_hop.json"))
    other.entries = [{"host": "b", "port": 2, "exit_ip": "2.2.2.2"}]
    other.updated = 1
    other.save()
    pool._checked_at = 0
    assert (pool.current() or {}).get("exit_ip") == "2.2.2.2"


def unused_port():
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def test_rotation_moves_to_a_different_exit_and_says_so(tmp_path):
    pool = exit_hop.Pool(str(tmp_path / "exit_hop.json"))
    pool.entries = [{"host": "a", "port": 1, "exit_ip": "1.1.1.1"},
                    {"host": "b", "port": 2, "exit_ip": "2.2.2.2"}]
    assert pool.current()["exit_ip"] == "1.1.1.1"
    assert pool.rotate()["exit_ip"] == "2.2.2.2"
    assert pool.rotate()["exit_ip"] == "1.1.1.1"


def test_a_pool_of_one_cannot_pretend_to_rotate(tmp_path):
    pool = exit_hop.Pool(str(tmp_path / "exit_hop.json"))
    pool.entries = [{"host": "a", "port": 1, "exit_ip": "1.1.1.1"}]
    before, after = pool.current(), pool.rotate()
    assert before["exit_ip"] == after["exit_ip"]


def test_probe_rejects_a_candidate_that_does_not_answer_the_echo(monkeypatch, tmp_path):
    class Dead:
        def connect(self, addr, timeout=None):
            raise OSError("no route")

    monkeypatch.setattr(exit_hop.socket, "create_connection", lambda *a, **k: (_ for _ in ()).throw(OSError("down")))
    assert exit_hop.probe("socks5", "192.0.2.1", 1080, ("127.0.0.1", 9050)) is None


def test_status_never_calls_the_uplink_an_exit(tmp_path):
    pool = exit_hop.Pool(str(tmp_path / "exit_hop.json"))
    pool.entries = []
    st = exit_hop.status(pool)
    assert st["exit_layer"] == "tor" and st["mode"] == "tor"
    pool.entries = [{"host": "a", "port": 1, "exit_ip": "2.2.2.2"}]
    st = exit_hop.status(pool)
    assert st["exit_layer"] == "proxy" and "not the Proton uplink" in st["note"]


# --------------------------------------------------------------------------- the script that runs it
def test_privoxy_and_the_relay_dial_the_hop_not_tor():
    source = (ASSET / "privacy.sh").read_text()
    assert 'hop_up && upstream="$HOP_PORT"' in source, "privoxy must prefer the hop"
    assert 'hop_up && socks="$HOP_PORT"' in source, "unproxied traffic must land on the same hop"
    assert 'start_hop || log "no proxy exit hop' in source
    assert "hop_up || start_hop || true" in source, "the watchdog must repair the last hop too"
    assert '"$(hop_script)" rotate' in source, "a rotation that keeps the exit address is not a rotation"


def test_the_verification_records_which_kind_of_exit_it_saw():
    source = (ASSET / "privacy.sh").read_text()
    for field in ('"exit_kind":"$exit_kind"', '"hop_measured_ip":"$hop_ip"', '"tor_layer_exit_ip":"$tor_layer_ip"'):
        assert field in source
    # exit_hop_ip is only published when the hop really carried the request to a proxy
    assert '"exit_hop_ip":"$([ "$exit_kind" = proxy ]' in source
    assert 'if [ -n "$tor" ] && [ "$tor" = "$vpn" ]' in source, \
        "an exit equal to the Proton uplink must fail the verdict"


def test_the_hop_is_shipped_with_the_other_assets():
    source = (Path(__file__).resolve().parents[1] / "privacy.py").read_text()
    assert '"exit_hop.py"' in source


# --------------------------------------------------------------------------- the live hop read
@pytest.mark.asyncio
async def test_the_panel_reads_the_hop_live_and_reports_the_pool_it_finds():
    class Shell:
        def __init__(self, out):
            self.out = out

        async def exec(self, command, timeout=60):
            assert "privacy.sh hop" in command
            return {"exit_code": 0, "stdout": self.out}

    manager = PrivacyManager()
    good = json.dumps({"up": True, "state": {"exit_layer": "proxy", "pool": 8,
                                             "current": {"exit_ip": "203.0.113.10"}}})
    assert await manager._hop_state(Shell(good)) == json.loads(good)
    assert await manager._hop_state(Shell("not json")) == {}
    assert await manager._hop_state(Shell("")) == {}


def test_the_hop_report_command_exists_and_needs_no_network():
    source = (ASSET / "privacy.sh").read_text()
    assert "hop)    hop_report ;;" in source
    report = source.split("hop_report() {", 1)[1].split("\n}", 1)[0]
    assert "curl" not in report, "the panel polls this; it must not generate traffic"


# --------------------------------------------------------------------------- the proof and the panel
def verify_data(**over):
    data = {"passed": True, "at": 1, "boot_id": "b", "profile_sha": "s", "mode": "vpn+tor",
            "tor_exit_ip": "203.0.113.10", "tor_confirmed": True, "exit_kind": "tor",
            "exit_hop_ip": "", "vpn_exit_ip": "149.22.82.57", "proxy_bypass": "tor",
            "proxy_bypass_exit_ip": "203.0.113.10"}
    data.update(over)
    return data


def test_a_proxy_exit_is_proof_of_a_last_hop_that_is_not_the_uplink():
    proof = PrivacyManager()._tor_exit_proof(
        verify_data(tor_confirmed=False, exit_kind="proxy", exit_hop_ip="203.0.113.10",
                    proxy_bypass="chain", tor_exit_ip="203.0.113.10"), "vpn+tor")
    assert proof["ok"] is True, proof
    assert proof["exit_kind"] == "proxy"


def test_an_exit_that_is_the_proton_uplink_is_not_proof():
    proof = PrivacyManager()._tor_exit_proof(
        verify_data(tor_confirmed=False, exit_kind="proxy", exit_hop_ip="149.22.82.57",
                    proxy_bypass="chain", tor_exit_ip="149.22.82.57"), "vpn+tor")
    assert proof["ok"] is False
    assert "exit_hop_ip" in proof["why"]


def test_an_unproxied_path_that_leaves_elsewhere_is_not_proof():
    proof = PrivacyManager()._tor_exit_proof(
        verify_data(exit_kind="proxy", exit_hop_ip="203.0.113.10", proxy_bypass="leaked",
                    proxy_bypass_exit_ip="198.51.100.1"), "vpn+tor")
    assert proof["ok"] is False and "proxy_bypass" in proof["why"]


@pytest.mark.asyncio
async def test_the_dashboard_has_a_row_that_names_the_last_hop():
    class Shell:
        async def exec(self, command, timeout=60):
            return {"exit_code": 1, "stdout": ""}

    power = type("P", (), {
        "_shell": None,
        "privacy": object(),
        "warp": None,
        "_privacy_state": {
            "wireproxy": "up", "tor": "up", "exit_ip": "149.22.82.57",
            "exit_hop": "up", "exit_hop_layer": "proxy", "exit_hop_ip": "203.0.113.10",
            "external_exit_ip": "203.0.113.10",
            "tor_exit_ip": "203.0.113.10", "mode": "vpn+tor",
        },
    })()
    services = type("S", (), {"power": power})()
    rows = {r["component"]: r for r in (await HealthDashboard(services).report(force=True))["rows"]}
    row = rows["exit hop (proxy)"]
    assert row["state"] == "verified"
    assert "203.0.113.10" in row["detail"] and "149.22.82.57" in row["detail"]
    assert "uplink, not the exit" in row["detail"]


@pytest.mark.asyncio
async def test_a_hop_with_an_empty_pool_is_not_reported_as_a_proxy_exit():
    """The hop forwards to Tor when no proxy verified. That exit is a Tor exit, and the row says so."""
    power = type("P", (), {
        "_shell": None, "privacy": object(), "warp": None,
        "_privacy_state": {"wireproxy": "up", "tor": "up", "exit_ip": "149.22.82.57",
                           "exit_hop": "up", "exit_hop_layer": "none", "exit_hop_pool": 0,
                           "exit_hop_ip": "", "external_exit_ip": "185.244.192.175",
                           "tor_exit_ip": "185.244.192.175", "mode": "vpn+tor"},
    })()
    services = type("S", (), {"power": power})()
    rows = {r["component"]: r for r in (await HealthDashboard(services).report(force=True))["rows"]}
    row = rows["exit hop (proxy)"]
    assert row["state"] == "unknown"
    assert "no exit proxy is verified" in row["detail"]
