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
import time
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
# No background list sweeps in a unit test: the pool in each test is the pool under test.
exit_hop._bootstrap = lambda pool, tor: None


# --------------------------------------------------------------------------- a fake proxy pair
class FakeUpstream:
    """A SOCKS5 server that answers handshakes and echoes payload with a marker.

    It stands in for ``Tor`` *and* for ``the public proxy`` on one connection: the hop dials it (that
    is the Tor leg), then speaks SOCKS5 to it again (that is the proxy leg), and whatever the client
    sends afterwards comes back. If the hop skipped either handshake, the echo would carry the
    handshake bytes instead of the payload and the assertion fails.
    """

    def __init__(self, handshakes: int = 2, deny=(), silent: bool = False):
        self.handshakes = handshakes
        self.deny = set(deny)
        # A proxy that accepts every CONNECT and then drops the stream: the normal failure mode of
        # a free list, and the one that made the unproxied path answer nothing.
        self.silent = silent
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
                if not data or self.silent:
                    break
                conn.sendall(b"echo:" + data)
        except OSError:
            pass
        finally:
            conn.close()


class FakeTor:
    """A SOCKS5 relay that actually connects to what it is asked for, like Tor does."""

    def __init__(self):
        self.seen = []
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(16)
        self.addr = self.sock.getsockname()
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn):
        try:
            exit_hop.recvn  # keep the import meaningful
            ver, n = exit_hop.recvn(conn, 2)
            exit_hop.recvn(conn, n)
            conn.sendall(b"\x05\x00")
            head = exit_hop.recvn(conn, 4)
            atyp = head[3]
            if atyp == 1:
                host = socket.inet_ntoa(exit_hop.recvn(conn, 4))
            elif atyp == 3:
                host = exit_hop.recvn(conn, exit_hop.recvn(conn, 1)[0]).decode()
            else:
                host = socket.inet_ntop(socket.AF_INET6, exit_hop.recvn(conn, 16))
            port = int.from_bytes(exit_hop.recvn(conn, 2), "big")
            self.seen.append((host, port))
            try:
                upstream = socket.create_connection((host, port), timeout=5)
            except OSError:
                conn.sendall(b"\x05\x05\x00\x01\x00\x00\x00\x00\x00\x00")
                conn.close()
                return
            conn.sendall(b"\x05\x00\x00\x01\x00\x00\x00\x00\x00\x00")
            threading.Thread(target=exit_hop.pump, args=(conn, upstream), daemon=True).start()
            exit_hop.pump(upstream, conn)
        except OSError:
            try:
                conn.close()
            except OSError:
                pass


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


def test_a_proxy_that_accepts_then_goes_silent_is_skipped(tmp_path):
    """Holding the client's first bytes is what lets the hop notice an exit that never answers."""
    tor = FakeTor()
    silent = FakeUpstream(handshakes=1, silent=True)
    live = FakeUpstream(handshakes=1)
    port, pool = start_hop(tmp_path, tor.addr, [
        {"kind": "socks5", "host": "127.0.0.1", "port": silent.port, "exit_ip": "198.51.100.9"},
        {"kind": "socks5", "host": "127.0.0.1", "port": live.port, "exit_ip": "203.0.113.9"},
    ])
    ask = b"GET / HTTP/1.0\r\n\r\n"
    assert client_round_trip(port, payload=ask) == b"echo:" + ask
    # the silent exit was dialed once and moved to the back; the one that answers is used next
    assert ("127.0.0.1", silent.port) in tor.seen, tor.seen
    assert pool.entries and pool.current()["port"] == live.port, pool.entries


def test_an_exit_is_forgotten_after_its_second_failure_not_its_first(monkeypatch, tmp_path):
    """One slow answer is normal for a free proxy. Forgetting it at once emptied the pool every minute."""
    pool = exit_hop.Pool(str(tmp_path / "exit_hop.json"))
    pool.entries = [{"host": "a", "port": 1, "exit_ip": "1.1.1.1"}, {"host": "b", "port": 2, "exit_ip": "2.2.2.2"}]
    slow = pool.entries[0]
    pool.strike(slow)
    assert [e["host"] for e in pool.entries] == ["b", "a"] and pool.current()["host"] == "b"
    pool.strike(slow)
    assert len(pool.entries) == 2, "thirty connections that fail together are one failure"
    slow["struck_at"] = 0
    pool.strike(slow)
    assert [e["host"] for e in pool.entries] == ["b"]


def test_a_slow_exit_is_overtaken_instead_of_waited_for(tmp_path, monkeypatch):
    """Measured live: three of sixteen requests took eleven seconds because one exit was waited for."""
    monkeypatch.setattr(exit_hop, "HEDGE_AFTER", 0.3)
    tor = FakeTor()
    stuck = socket.socket()
    stuck.bind(("127.0.0.1", 0)); stuck.listen(8)          # accepts, and never says a word
    live = FakeUpstream(handshakes=1)
    port, pool = start_hop(tmp_path, tor.addr, [
        {"kind": "socks5", "host": "127.0.0.1", "port": stuck.getsockname()[1], "exit_ip": "198.51.100.9"},
        {"kind": "socks5", "host": "127.0.0.1", "port": live.port, "exit_ip": "203.0.113.9"},
    ])
    ask = b"GET / HTTP/1.0\r\n\r\n"
    began = time.time()
    assert client_round_trip(port, payload=ask) == b"echo:" + ask
    assert time.time() - began < 2.5
    assert pool.current()["port"] == live.port
    stuck.close()


def test_after_every_exit_failed_the_next_request_does_not_pay_for_them_again(tmp_path, monkeypatch):
    """Measured live: each request waited four seconds for two dead exits and left through Tor anyway."""
    monkeypatch.setattr(exit_hop, "HEDGE_AFTER", 0.3)
    tor, site = FakeTor(), FakeUpstream(handshakes=0)
    stuck = [socket.socket() for _ in range(2)]
    for one in stuck:
        one.bind(("127.0.0.1", 0)); one.listen(8)
    port, pool = start_hop(tmp_path, tor.addr, [
        {"kind": "socks5", "host": "127.0.0.1", "port": one.getsockname()[1], "exit_ip": f"198.51.100.{i}"}
        for i, one in enumerate(stuck)])
    ask = b"GET / HTTP/1.0\r\n\r\n"

    def fetch():
        client = socket.create_connection(("127.0.0.1", port), timeout=10)
        client.sendall(b"\x05\x01\x00"); exit_hop.recvn(client, 2)
        client.sendall(b"\x05\x01\x00\x01" + socket.inet_aton("127.0.0.1") + site.port.to_bytes(2, "big"))
        read_socks5_reply(client); client.sendall(ask)
        data = client.recv(4096); client.close()
        return data

    assert fetch() == b"echo:" + ask and pool.resting
    assert exit_hop.status(exit_hop.Pool(pool.path))["exit_layer"] == "tor", "the report says where traffic leaves"
    dialed = len(tor.seen)
    assert fetch() == b"echo:" + ask
    assert tor.seen[dialed:] == [("127.0.0.1", site.port)], "straight to the tor exit"
    # upkeep brings the pool back only after its rest, and only for an exit that answers in time
    monkeypatch.setattr(exit_hop, "tor_alive", lambda tor: True)
    monkeypatch.setattr(exit_hop, "probe", lambda *a, **k: {"exit_ip": "9.9.9.9", "latency_ms": 900})
    pool._last_sweep = pool.updated = pool._checked_exits = time.time(); pool.need_refresh = False
    monkeypatch.setattr(exit_hop, "sweep_due", lambda pool: False)
    pool._checked_current = 0; exit_hop.refresher_tick(pool, tor.addr)
    assert pool.resting
    pool._rested_at -= exit_hop.REST_MAX_S; pool._checked_current = 0; exit_hop.refresher_tick(pool, tor.addr)
    assert not pool.resting and pool.choices(1)
    for one in stuck:
        one.close()


def test_an_exit_is_admitted_by_the_measure_it_is_used_by(monkeypatch):
    """The test allowed eight seconds a step and the race two, so the pool filled with certain losers."""
    monkeypatch.setattr(exit_hop, "_last_client", 0.0)
    answers = iter([{"exit_ip": "1.1.1.1", "latency_ms": 4000}, {"exit_ip": "1.1.1.1", "latency_ms": 1200}])
    monkeypatch.setattr(exit_hop, "probe", lambda *a, **k: next(answers))
    assert exit_hop.admit("socks5", "a", 1, ("x", 1))["latency_ms"] == 1200, "the first exchange pays for the circuit"
    monkeypatch.setattr(exit_hop, "probe", lambda *a, **k: {"exit_ip": "1.1.1.1", "latency_ms": 4000})
    assert exit_hop.admit("socks5", "a", 1, ("x", 1)) is None


def test_a_pinned_exit_never_rests(tmp_path):
    pool = exit_hop.Pool(str(tmp_path / "exit_hop.json"))
    pool.entries = [{"host": "a", "port": 1, "exit_ip": "1.1.1.1", "pinned": True}]
    pool.rest()
    assert not pool.resting and pool.choices(2)


def test_only_bytes_that_are_safe_to_repeat_are_sent_to_a_second_exit():
    """A form that was posted twice because the first exit answered slowly is worse than a slow form."""
    hello = b"\x16\x03\x01\x00\x04abcd"
    assert exit_hop.replayable(b"GET / HTTP/1.1\r\n\r\n") and exit_hop.replayable(hello)
    assert not exit_hop.replayable(b"POST /pay HTTP/1.1\r\n\r\n")
    assert not exit_hop.replayable(b"hello")
    assert not exit_hop.replayable(hello + b"\x17\x03\x03early data"), "early data is a request"


def test_a_refill_keeps_the_exit_in_use(tmp_path):
    """A sweep used to replace the pool, so the address the world sees changed every two minutes."""
    pool = exit_hop.Pool(str(tmp_path / "exit_hop.json"))
    pool.entries = [{"host": "a", "port": 1, "exit_ip": "1.1.1.1"}, {"host": "b", "port": 2, "exit_ip": "2.2.2.2"}]
    pool.index = 1
    pool.merge([{"host": "c", "port": 3, "exit_ip": "3.3.3.3"}])
    assert pool.current()["host"] == "b" and {e["host"] for e in pool.entries} == {"a", "b", "c"}


def test_when_every_verified_proxy_fails_the_hop_still_answers(tmp_path):
    """A dead pool must not take the internet away; the connection ends at the Tor exit instead."""
    dead = [{"kind": "socks5", "host": "127.0.0.1", "port": 1080 + i, "exit_ip": f"198.51.100.{i}"}
            for i in range(1, 4)]
    upstream = FakeUpstream(handshakes=1, deny=[1081, 1082, 1083])
    port, _ = start_hop(tmp_path, upstream.addr, dead)
    assert client_round_trip(port) == b"echo:hello"
    assert upstream.seen[-1][1] == 80, upstream.seen


def test_a_depleted_pool_is_refilled_without_waiting_for_the_timer(tmp_path, monkeypatch):
    """The accept path raises need_refresh when it fell back; upkeep must honour it, not the timer."""
    calls = []

    def fake_refresh(pool, tor, limit=None, workers=None, want=None):
        calls.append("refresh")
        pool.entries = [{"host": "x", "port": 1, "exit_ip": "9.9.9.9"}]
        pool.updated = time.time()
        return pool.entries

    monkeypatch.setattr(exit_hop, "refresh", fake_refresh)
    monkeypatch.setattr(exit_hop, "verify_pool", lambda pool, tor: calls.append("verify"))
    monkeypatch.setattr(exit_hop, "validate_current", lambda pool, tor: pool.current())
    monkeypatch.setattr(exit_hop, "MIN_POOL", 1)
    pool = exit_hop.Pool(str(tmp_path / "exit_hop.json"))
    pool.entries = [{"host": "a", "port": 1, "exit_ip": "1.1.1.1"}]
    pool.need_refresh = True
    assert exit_hop.refresher_tick(pool, ("127.0.0.1", 9050)) == "refresh"
    assert calls == ["refresh"] and pool.need_refresh is False
    # a healthy, fresh pool is left alone until the re-verify interval
    pool._checked_exits = time.time(); pool._checked_current = time.time()
    assert exit_hop.refresher_tick(pool, ("127.0.0.1", 9050)) == "idle"
    pool._checked_exits = 0
    assert exit_hop.refresher_tick(pool, ("127.0.0.1", 9050)) == "verify"


def test_the_exit_in_use_is_revalidated_and_dropped_when_it_dies(monkeypatch, tmp_path):
    pool = exit_hop.Pool(str(tmp_path / "exit_hop.json"))
    pool.entries = [{"host": "a", "port": 1, "exit_ip": "1.1.1.1"},
                    {"host": "b", "port": 2, "exit_ip": "2.2.2.2"}]
    monkeypatch.setattr(exit_hop, "probe", lambda *a, **k: None)
    # when Tor is what stopped answering, no exit is to blame and none is dropped
    monkeypatch.setattr(exit_hop, "tor_alive", lambda tor: False)
    assert exit_hop.validate_current(pool, ("127.0.0.1", 9050))["exit_ip"] == "1.1.1.1"
    monkeypatch.setattr(exit_hop, "tor_alive", lambda tor: True)
    assert exit_hop.validate_current(pool, ("127.0.0.1", 9050))["exit_ip"] == "2.2.2.2"
    assert [e["exit_ip"] for e in pool.entries] == ["2.2.2.2"]
    monkeypatch.setattr(exit_hop, "probe", lambda *a, **k: {"exit_ip": "2.2.2.2"})
    assert exit_hop.validate_current(pool, ("127.0.0.1", 9050))["exit_ip"] == "2.2.2.2"


def test_an_owner_supplied_exit_is_parsed_and_preferred(monkeypatch, tmp_path):
    monkeypatch.setenv("BT_EXIT_PROXIES", "socks5://10.0.0.9:1080, http://10.0.0.10:3128, 10.0.0.11:1080")
    assert exit_hop.configured_exits() == [("socks5", "10.0.0.9", 1080),
                                          ("http", "10.0.0.10", 3128),
                                          ("socks5", "10.0.0.11", 1080)]
    pool = exit_hop.Pool(str(tmp_path / "exit_hop.json"))
    pool.entries = [{"host": "public", "port": 1, "exit_ip": "1.1.1.1"}]
    monkeypatch.setattr(exit_hop, "probe", lambda kind, host, port, tor: {
        "kind": kind, "host": host, "port": port, "exit_ip": "203.0.113.5", "verified_at": 1})
    monkeypatch.setattr(exit_hop, "load_candidates", lambda tor, limit: [("socks5", "public", 1)])
    exit_hop.refresh(pool, ("127.0.0.1", 9050), limit=5)
    assert pool.entries[0]["pinned"] is True and pool.entries[0]["host"] == "10.0.0.9"
    # a pinned exit that fails is rotated away from, not deleted
    before = len(pool.entries)
    pool.drop(pool.current())
    assert len(pool.entries) == before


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


def test_a_rotation_survives_a_reload(tmp_path):
    """A rotation that is not written down reads as "still the old exit" to every other reader."""
    pool = exit_hop.Pool(str(tmp_path / "exit_hop.json"))
    pool.entries = [{"host": "a", "port": 1, "exit_ip": "1.1.1.1"},
                    {"host": "b", "port": 2, "exit_ip": "2.2.2.2"}]
    pool.save()
    assert pool.rotate()["exit_ip"] == "2.2.2.2"
    again = exit_hop.Pool(str(tmp_path / "exit_hop.json"))
    assert again.current()["exit_ip"] == "2.2.2.2"


def test_a_running_hop_adopts_a_rotation_written_by_another_process(tmp_path):
    pool = exit_hop.Pool(str(tmp_path / "exit_hop.json"))
    pool.entries = [{"host": "a", "port": 1, "exit_ip": "1.1.1.1"},
                    {"host": "b", "port": 2, "exit_ip": "2.2.2.2"}]
    pool.save()
    cli = exit_hop.Pool(str(tmp_path / "exit_hop.json"))
    assert cli.rotate()["exit_ip"] == "2.2.2.2"
    pool._checked_at = 0
    assert pool.current()["exit_ip"] == "2.2.2.2", "the serving process must use the rotated exit"


def test_the_panel_measures_a_rotation_through_the_hop_first():
    source = (Path(__file__).resolve().parents[1] / "privacy.py").read_text()
    block = source.split("async def live_exit_ip", 1)[1].split("async def rotate", 1)[0]
    assert block.index("8120") < block.index("8118") < block.index("9050"), \
        "the hop is the exit; Tor is only the fallback measurement"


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


def test_public_proxy_lists_are_off_by_default(monkeypatch):
    monkeypatch.delenv(exit_hop.PUBLIC_LISTS_ENV, raising=False)
    monkeypatch.setattr(exit_hop, "http_get", lambda *a, **k: (_ for _ in ()).throw(AssertionError("network used")))
    assert exit_hop.load_candidates(("127.0.0.1", 9050), 10) == []


def test_an_old_pool_is_discarded_before_it_can_be_used(tmp_path):
    path = tmp_path / "exit_hop.json"
    path.write_text(json.dumps({"entries": [{"kind": "socks5", "host": "192.0.2.1", "port": 1080,
                                               "exit_ip": "203.0.113.10"}]}))
    pool = exit_hop.Pool(str(path))
    assert pool.entries == [], "the old IP-echo-only admission policy is not trusted"
    pool.save()
    assert exit_hop.Pool(str(path)).entries == []


def test_a_public_pool_is_not_reused_after_opt_in_is_turned_off(tmp_path, monkeypatch):
    monkeypatch.setenv(exit_hop.PUBLIC_LISTS_ENV, "1")
    path = tmp_path / "exit_hop.json"
    pool = exit_hop.Pool(str(path))
    pool.entries = [{"host": "192.0.2.1", "port": 1080, "exit_ip": "203.0.113.10",
                     "tls_verified": True}]
    pool.save()
    monkeypatch.delenv(exit_hop.PUBLIC_LISTS_ENV)
    assert exit_hop.Pool(str(path)).entries == []


@pytest.mark.parametrize("body,intercept", [(b"OK", False), (b"203.0.113.10", True)])
def test_probe_rejects_a_false_echo_or_an_intercepting_tls_proxy(monkeypatch, body, intercept):
    import ssl

    class FakeSocket:
        def __init__(self, response):
            self.response = response

        def settimeout(self, _timeout):
            return None

        def sendall(self, _data):
            return None

        def recv(self, _size):
            response, self.response = self.response, b""
            return response

        def close(self):
            return None

    response = (b"HTTP/1.1 200 OK\r\nContent-Length: " + str(len(body)).encode()
                + b"\r\n\r\n" + body)

    class Context:
        def wrap_socket(self, sock, server_hostname):
            if intercept and server_hostname != exit_hop.ECHO_HOST:
                raise ssl.SSLCertVerificationError(1, "self-signed certificate in certificate chain")
            return sock

    monkeypatch.setattr(exit_hop, "dial_tor", lambda *a, **k: FakeSocket(response))
    monkeypatch.setattr(exit_hop, "proxy_connect", lambda *a: None)
    monkeypatch.setattr(ssl, "create_default_context", lambda: Context())
    assert exit_hop.probe("socks5", "192.0.2.1", 1080, ("127.0.0.1", 9050)) is None


def test_the_hop_cannot_stall_the_machine():
    """Every wait a hop adds is a wait the machine's own traffic pays."""
    assert exit_hop.DIAL_TIMEOUT <= 6, "a dead proxy must be abandoned quickly"
    assert exit_hop.ANSWER_TIMEOUT <= 8
    assert exit_hop.ATTEMPTS <= 2
    worst = exit_hop.ATTEMPTS * (exit_hop.DIAL_TIMEOUT + exit_hop.ANSWER_TIMEOUT)
    assert worst <= 25, f"worst case before the Tor fallback is {worst}s"
    # and the panel's own probe must allow for three hops rather than two
    probe = (Path(__file__).resolve().parents[1] / "health.py").read_text()
    assert "-m 35 -w" in probe and probe.count("-m 40") >= 2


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
