#!/usr/bin/env python3
"""The last hop of the chain: a local SOCKS5 front whose traffic leaves through Tor, optionally
followed by an explicitly trusted proxy. Public proxy lists are disabled by default because they
can intercept TLS; a proxy must pass strict IP-echo and certificate checks before it is used.
Without a verified proxy, the same front carries traffic directly through Tor.

    client -> exit_hop (127.0.0.1:8120) -> Tor SOCKS (9050) -> Proton tunnel -> [trusted proxy] -> site

Why it is built this way. The owner asked for ``Proton -> Tor -> WARP``. WARP cannot follow Tor:
Tor answers SOCKS5 ``UDP ASSOCIATE`` with ``rep=0x07`` (TCP only) and WARP's transports are UDP only
— measured, see ``blackthorn/warp.py``. A *proxy* hop can follow Tor, because it is TCP, so this is
the same architecture with an available last hop: the exit belongs to the proxy operator.

What this process does:

* ``serve``   — a SOCKS5 server for the machine's own tools. Each connection is dialed to Tor, then
  an explicitly trusted proxy, when one passed verification, is asked for the real destination.
* ``refresh`` — probes explicitly configured exits **through the live Tor circuit**. Public lists
  require the explicit ``BT_ALLOW_PUBLIC_EXITS=1`` opt-in and the same strict TLS checks.
* ``rotate``  — move to the next verified exit proxy. A rotation that keeps the same exit address is
  reported as no change, never as a rotation.
* ``status``  — what the chain currently is, in JSON, for the privacy layer and the dashboard.

If no proxy verifies, ``serve`` keeps working as a plain Tor front and says so: a broken or
intercepting hop must never take the machine's internet away or weaken TLS.
"""

from __future__ import annotations

import argparse
import json
import os
import queue
import random
import socket
import struct
import sys
import threading
import time
import uuid
from typing import Any, Dict, List, Optional, Tuple

STATE_DEFAULT = "/workspace/privacy/exit_hop.json"
# Pool files written before strict TLS admission are not trusted. They are discarded once and
# rebuilt by probe(); this prevents an intercepting proxy from being used before its first recheck.
POOL_POLICY = 3
# A proxy can answer the IP-echo correctly and still terminate TLS for another site. Check the
# handshake against independent destinations before admitting it or keeping it in the pool.
TLS_CHECK_HOSTS = ("github.com", "www.google.com")
# Public lists are not a trust boundary for HTTPS. They are off unless the owner explicitly opts in;
# the strict probes above still apply if they do. This also prevents a large, slow proxy sweep from
# competing with the machine's own Tor circuits.
PUBLIC_LISTS_ENV = "BT_ALLOW_PUBLIC_EXITS"


def public_lists_enabled() -> bool:
    return os.environ.get(PUBLIC_LISTS_ENV, "").strip().lower() in ("1", "true", "yes", "on")


# An owner-supplied exit, comma separated: "host:port:kind" or "socks5://host:port". A paid or
# self-hosted proxy is stable where a public list is not, so these are probed first, kept at the
# front of the pool, and never thrown away by a single failure.
EXIT_ENV = "BT_EXIT_PROXIES"
# The echo is fetched over TLS on purpose. Nearly everything this machine does is HTTPS, and a
# proxy that answers on port 80 but not 443 is not an exit: measured live, the first pool filled
# with proxies that passed an :80 probe and silently dropped every :443 connection, so the hop
# answered plain HTTP and nothing else.
# Budgets. A hop must not make the machine look offline while it hunts for a working exit: free
# proxies die constantly, and a client that waits 25 s for a dead proxy has already given up.
DIAL_TIMEOUT = 5.0
ANSWER_TIMEOUT = 6.0
ATTEMPTS = 2
# How long an exit may stay silent before the next one is tried *beside* it. The attempts used to run
# one after the other, so a proxy that had gone quiet cost the client its whole budget: measured live,
# 3 requests in 16 took 11.1 s on a chain whose normal answer is 1.1 s, right under the 12 s limit of
# the liveness probe. A healthy answer arrives in about a second, so two seconds of silence is already
# unusual, and the first exit to answer wins.
HEDGE_AFTER = 2.0
# The last resort is the Tor exit itself, and a slow circuit deserves more patience than a free proxy.
TOR_TIMEOUT = 20.0
# A circuit that is stuck half built stays stuck, while a new one normally answers in a second. So the
# Tor exit is asked again on a circuit of its own instead of being waited for: measured live, single
# requests hung 24 s on one bad circuit while the next request took 1.2 s.
TOR_HEDGE_AFTER = 4.0
# An exit is admitted by the same measure it is used by. The probe allowed eight seconds per step and
# the race gives an exit two, so the pool filled with proxies that passed the test and then lost every
# race: each request paid four seconds for them and left through Tor anyway.
MAX_LATENCY_MS = 2500
# When every exit has just failed, the next connections go straight to the Tor exit until upkeep has
# seen one of them answer in time again. Each repeat within ten minutes doubles the rest.
REST_S = 120.0
REST_MAX_S = 900.0
OVERALL_TIMEOUT = 45.0
# A program that waits for the server to speak first (ssh, smtp, ftp) says nothing. Waiting longer
# than this for its first bytes only delays the banner it is waiting for.
FIRST_BYTES_WAIT = 1.0
# After one side has finished sending, the other may still be answering; it is not kept for ever.
HALF_CLOSED_IDLE = 120.0
# One failure moves a proxy to the back of the pool, two in a row remove it.
MAX_STRIKES = 2
ECHO_HOST, ECHO_PORT = "api.ipify.org", 443
ECHO_PATH = "/"
LISTS = {
    "socks5": (
        "https://raw.githubusercontent.com/TheSpeedX/PROXY-List/master/socks5.txt",
        "https://raw.githubusercontent.com/monosans/proxy-list/main/proxies/socks5.txt",
    ),
    "http": (
        "https://raw.githubusercontent.com/TheSpeedX/PROXY-List/master/http.txt",
        "https://raw.githubusercontent.com/monosans/proxy-list/main/proxies/http.txt",
    ),
}
MAX_CANDIDATES = 100
# A quick pass gets the first exit soon; the deep pass fills the pool behind it.
QUICK_LIMIT = 40
# Every candidate is a different destination, and Tor isolates circuits by destination, so a worker is
# a circuit under construction. Forty of them, restarted every ninety seconds because free proxies die
# faster than the pool filled, is what overloaded Tor itself: "Guard ... is failing a very large amount
# of circuits", "waiting for circuit", and name lookups that timed out for everything else. Twelve
# still did it, only later: half a minute into a sweep, page loads through Tor went from 1 s to 4, 12
# and 17 s and one died at 45 s. A sweep is background work; it may be slow, the internet may not.
QUICK_WORKERS = 4
DEEP_WORKERS = 4
# A candidate waits until no client has asked for anything this long, but never longer than the cap.
YIELD_TO_CLIENTS_S = 3.0
YIELD_CAP_S = 20.0
MIN_POOL = 3
MAX_POOL = 12
# The least time between two sweeps of the public lists: short when nothing is left, long when the
# machine already has exits to use. A sweep that finds nothing doubles its own wait.
SWEEP_GAP_EMPTY = 90.0
SWEEP_GAP_LOW = 600.0
SWEEP_GAP_MAX = 1800.0
PROBE_TIMEOUT = 8.0
# Free public proxies die within the hour, so the pool is re-probed well before it is empty.
REFRESH_AFTER_S = 3600
# The serving loop re-probes the lists in the background. Tests turn it off: a thread that outlives
# the interpreter must not try to open sockets during shutdown.
REFRESH_ENABLED = True


def log(*args: Any) -> None:
    print(time.strftime("[%H:%M:%S]"), *args, flush=True)


# --------------------------------------------------------------------------- socks plumbing
def recvn(sock: socket.socket, n: int) -> bytes:
    buf = b""
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise OSError("connection closed")
        buf += chunk
    return buf


def read_socks5_request(client: socket.socket) -> Tuple[str, int]:
    """Accept a no-auth SOCKS5 CONNECT from a local program and return its destination."""
    ver, nmethods = recvn(client, 2)
    if ver != 5:
        raise OSError("not socks5")
    recvn(client, nmethods)
    client.sendall(b"\x05\x00")
    head = recvn(client, 4)
    if head[1] != 1:
        raise OSError(f"only CONNECT is supported (cmd={head[1]})")
    atyp = head[3]
    if atyp == 1:
        host = socket.inet_ntoa(recvn(client, 4))
    elif atyp == 3:
        host = recvn(client, recvn(client, 1)[0]).decode()
    elif atyp == 4:
        host = socket.inet_ntop(socket.AF_INET6, recvn(client, 16))
    else:
        raise OSError("bad address type")
    port = struct.unpack("!H", recvn(client, 2))[0]
    return host, port


def dial_tor(tor: Tuple[str, int], host: str, port: int, timeout: float = DIAL_TIMEOUT,
             circuit: str = "") -> socket.socket:
    """Ask Tor to open a TCP stream to ``host:port`` (the proxy, never the final destination).

    ``circuit`` is a label sent as SOCKS credentials: Tor keeps streams with different credentials on
    different circuits, which is how a caller gets a new one without disturbing any other.
    """
    sock = socket.create_connection(tor, timeout=timeout)
    if circuit:
        label = circuit.encode()[:200]
        sock.sendall(b"\x05\x01\x02")
        if sock.recv(2) != b"\x05\x02":
            sock.close()
            raise OSError("tor refused the greeting")
        sock.sendall(b"\x01" + bytes([len(label)]) + label + b"\x01x")
        if recvn(sock, 2)[1] != 0:
            sock.close()
            raise OSError("tor refused the circuit label")
    else:
        sock.sendall(b"\x05\x01\x00")
        if sock.recv(2) != b"\x05\x00":
            sock.close()
            raise OSError("tor refused the greeting")
    # A hostname goes to Tor as a name so Tor resolves it (the local resolver is Tor's DNSPort, but
    # asking the SOCKS port for the name is the behaviour a browser has, and it keeps one resolution
    # path). An address, which is what the exit proxies are, goes as an address.
    try:
        socket.inet_aton(host)
        addr = b"\x01" + socket.inet_aton(host)
    except OSError:
        name = host.encode()
        addr = b"\x03" + bytes([len(name)]) + name
    sock.sendall(b"\x05\x01\x00" + addr + struct.pack("!H", port))
    rep = recvn(sock, 4)
    if rep[1] != 0:
        sock.close()
        raise OSError(f"tor could not reach the exit proxy (rep={rep[1]})")
    atyp = rep[3]
    recvn(sock, 4 if atyp == 1 else 16 if atyp == 4 else recvn(sock, 1)[0])
    recvn(sock, 2)
    return sock


def proxy_connect(sock: socket.socket, kind: str, host: str, port: int) -> None:
    """Complete the second handshake: the proxy is asked for the real destination."""
    if kind == "socks5":
        sock.sendall(b"\x05\x01\x00")
        if sock.recv(2) != b"\x05\x00":
            raise OSError("exit proxy refused the greeting")
        name = host.encode()
        sock.sendall(b"\x05\x01\x00\x03" + bytes([len(name)]) + name + struct.pack("!H", port))
        rep = recvn(sock, 4)
        if rep[1] != 0:
            raise OSError(f"exit proxy refused the destination (rep={rep[1]})")
        atyp = rep[3]
        recvn(sock, 4 if atyp == 1 else 16 if atyp == 4 else recvn(sock, 1)[0])
        recvn(sock, 2)
        return
    sock.sendall(f"CONNECT {host}:{port} HTTP/1.1\r\nHost: {host}:{port}\r\n\r\n".encode())
    head = b""
    while b"\r\n\r\n" not in head:
        chunk = sock.recv(256)
        if not chunk:
            raise OSError("exit proxy closed during CONNECT")
        head += chunk
    if b" 200" not in head.split(b"\r\n")[0]:
        raise OSError("exit proxy refused CONNECT")


def pump(src: socket.socket, dst: socket.socket) -> None:
    """Copy one direction until it ends, then pass on that end and nothing more.

    The end of one direction is not the end of the connection: a client that has sent its whole
    request may close its sending side and still be waiting for the answer. Shutting both directions
    down at the first end-of-file cut such answers off.
    """
    clean = False
    try:
        while True:
            data = src.recv(65536)
            if not data:
                clean = True
                break
            dst.sendall(data)
    except OSError:
        pass
    try:
        if clean:
            dst.shutdown(socket.SHUT_WR)
            # The other direction may finish what it is sending, but not idle for ever.
            dst.settimeout(HALF_CLOSED_IDLE)
        else:
            for s in (src, dst):
                try:
                    s.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
    except OSError:
        pass


def relay(client: socket.socket, upstream: socket.socket) -> None:
    """Carry both directions until both have ended.

    The handshake timeouts are removed first. They used to stay on the Tor fallback path, so any
    connection that was quiet for five seconds - a model thinking, a long poll, a server-sent event
    stream - was cut in the middle.
    """
    for sock in (client, upstream):
        sock.settimeout(None)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        except OSError:
            pass
    other = threading.Thread(target=pump, args=(client, upstream), daemon=True)
    other.start()
    pump(upstream, client)
    other.join()
    for sock in (client, upstream):
        try:
            sock.close()
        except OSError:
            pass


# --------------------------------------------------------------------------- what may be sent twice
SAFE_METHODS = (b"GET ", b"HEAD ", b"OPTIONS ")


def tls_hello_missing(data: bytes) -> int:
    """How many bytes of a TLS ClientHello are still to come (0 when complete or not TLS)."""
    if len(data) < 5 or data[0] != 0x16 or data[1] != 3:
        return 0
    return max(0, 5 + struct.unpack("!H", data[3:5])[0] - len(data))


def replayable(data: bytes) -> bool:
    """May these first bytes be sent to a second exit while the first one has not answered?

    A TLS ClientHello may: it starts a handshake and nothing else, and a second one starts another.
    A plain HTTP GET may. A plain HTTP POST may not - the first exit can have delivered it and merely
    been slow to say so - and neither may bytes of an unknown protocol.
    """
    if len(data) > 5 and data[0] == 0x16 and data[1] == 3:
        # Anything after the first record is early data: a request already in flight.
        return len(data) <= 5 + struct.unpack("!H", data[3:5])[0]
    return data.startswith(SAFE_METHODS) or data.startswith(b"SSH-")


# --------------------------------------------------------------------------- pool
class Pool:
    def __init__(self, state_path: str):
        self.path = state_path
        self.lock = threading.Lock()
        self.entries: List[Dict[str, Any]] = []
        self.index = 0
        self.updated = 0.0
        # Set when a connection had to fall back to the Tor exit: the pool is depleted or rotten,
        # and the refresher must not wait for its timer.
        self.need_refresh = False
        self._last_sweep = 0.0
        self._empty_sweeps = 0
        self._save_lock = threading.Lock()
        # Set while the exits are not used because all of them had just failed.
        self.resting = False
        self._rested_at = 0.0
        self._woke_at = 0.0
        self._rests = 0
        self.load()

    def rest(self) -> None:
        """Every exit failed the same request: stop paying for them until one is seen working."""
        with self.lock:
            if self.resting or not self.entries or any(e.get("pinned") for e in self.entries):
                return              # an exit the owner chose is always tried first
            now = time.time()
            self._rests = self._rests + 1 if now - self._woke_at < 600 else 1
            self.resting, self._rested_at = True, now
        log(f"no exit proxy answered in time; using the tor exit for at least {self.rest_length():.0f}s")
        self.save()

    def rest_length(self) -> float:
        return min(REST_MAX_S, REST_S * (2 ** max(0, self._rests - 1)))

    def wake(self) -> None:
        with self.lock:
            if not self.resting:
                return
            self.resting, self._woke_at = False, time.time()
        log("an exit proxy answers in time again; using it")
        self.save()

    def load(self) -> None:
        try:
            with open(self.path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
            entries = data.get("entries") or []
            # A pool saved by the old, IP-echo-only admission policy may contain a proxy that
            # intercepts TLS. Do not route even one connection through it before a fresh probe.
            if int(data.get("tls_policy") or 0) < POOL_POLICY:
                entries = []
            else:
                if data.get("public_exits") and not public_lists_enabled():
                    entries = [e for e in entries if e.get("pinned")]
                entries = [e for e in entries if e.get("tls_verified") is not False]
            self.entries = [e for e in entries if e.get("host") and e.get("port")]
            self.updated = float(data.get("updated") or 0)
            self.resting = bool(data.get("resting"))
            # The index is part of the state: a rotation that is not written down is reported as
            # "still the old exit" while every new connection uses the new one.
            try:
                self.index = int(data.get("index") or 0) % max(1, len(self.entries))
            except Exception:  # noqa: BLE001
                self.index = 0
        except Exception:
            self.entries, self.updated = [], 0.0

    def save(self) -> None:
        try:
            os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
            # One private staging name per write: two connections that dropped a proxy at the same
            # moment shared one, and the slower rename failed with FileNotFoundError.
            tmp = f"{self.path}.{os.getpid()}.{threading.get_ident()}.tmp"
            with self._save_lock:
                with open(tmp, "w", encoding="utf-8") as handle:
                    json.dump({"updated": self.updated, "index": self.index, "resting": self.resting,
                               "tls_policy": POOL_POLICY, "public_exits": public_lists_enabled(),
                               "entries": self.entries}, handle)
                os.replace(tmp, self.path)
            # The hop may run as root while the panel and the shell read this file as the agent
            # user; a 0600 pool reads as "no proxies verified" from a plain shell.
            os.chmod(self.path, 0o644)
        except Exception as exc:  # noqa: BLE001 - the pool is a convenience, never a hard dependency
            log("state write failed:", type(exc).__name__)

    def _reload_if_changed(self) -> None:
        """Pick up a pool written by another process (``exit_hop.py refresh``, a rotate)."""
        now = time.time()
        if now - getattr(self, "_checked_at", 0.0) < 15:
            return
        self._checked_at = now
        try:
            mtime = os.path.getmtime(self.path)
        except OSError:
            return
        if mtime <= getattr(self, "_loaded_mtime", 0.0):
            return
        entries, updated, index = self.entries, self.updated, self.index
        self.load()
        self._loaded_mtime = mtime
        if not self.entries:
            self.entries, self.updated, self.index = entries, updated, index
            return
        if ([e.get("exit_ip") for e in self.entries] != [e.get("exit_ip") for e in entries]
                or self.index != index):
            # A rotate run from the shell (or by privacy.sh) writes the new index here. Without
            # adopting it the CLI says "rotated" while this process keeps using the old exit -
            # measured live: status said 118.69.117.165 and the world still saw 27.112.79.97.
            current = (self.entries[self.index % len(self.entries)] or {}).get("exit_ip")
            log(f"pool reloaded from disk: {len(self.entries)} verified exit(s), next {current}")

    def current(self) -> Optional[Dict[str, Any]]:
        self._reload_if_changed()
        with self.lock:
            entries = [e for e in self.entries if e.get("tls_verified") is not False]
            if not entries:
                return None
            return entries[self.index % len(entries)]

    def rotate(self) -> Optional[Dict[str, Any]]:
        with self.lock:
            entries = [e for e in self.entries if e.get("tls_verified") is not False]
            if len(entries) < 2:
                return entries[0] if entries else None
            entry = entries[(self.index + 1) % len(entries)]
            # Keep the persisted index tied to the full pool, including any failed pinned entry
            # that is retained for a later revalidation but is not currently routable.
            self.index = self.entries.index(entry)
        self.save()
        return entry

    def choices(self, count: int) -> List[Dict[str, Any]]:
        """The usable exit in use and the ones that would follow it, without repeating any."""
        self._reload_if_changed()
        with self.lock:
            entries = [e for e in self.entries if e.get("tls_verified") is not False]
            total = 0 if self.resting else len(entries)
            return [entries[(self.index + i) % total] for i in range(min(count, total))]

    def strike(self, entry: Dict[str, Any]) -> None:
        """Count one failure: the exit goes to the back of the pool, and out of it the second time.

        One slow answer is normal for a free proxy and is not a reason to forget it, but it is a
        reason to stop choosing it first.
        """
        now = time.time()
        if now - float(entry.get("struck_at") or 0) < 10:
            return          # a page opens thirty connections at once; one hiccup is one failure
        strikes = int(entry.get("strikes") or 0) + 1
        entry["strikes"], entry["struck_at"] = strikes, now
        if strikes >= MAX_STRIKES or entry.get("pinned"):
            self.drop(entry)
            return
        with self.lock:
            if entry not in self.entries:
                return
            position = self.entries.index(entry)
            self.entries.append(self.entries.pop(position))
            if position < self.index:
                self.index -= 1
            self.index %= max(1, len(self.entries))
        self.save()

    def merge(self, found: List[Dict[str, Any]], front: Optional[List[Dict[str, Any]]] = None) -> None:
        """Add newly verified exits behind the ones already in use.

        A refill used to replace the whole pool, so every sweep changed the address the world sees
        and threw away exits that were working.
        """
        front = front or []
        with self.lock:
            current = self.entries[self.index % len(self.entries)] if self.entries else None
            fresh = {(e["host"], e["port"]): e for e in list(front) + list(found)}
            merged: List[Dict[str, Any]] = []
            seen = set()
            # Exits that are resting have just failed; new ones that answered in time go before them.
            rested = self.resting and bool(found)
            for entry in list(front) + (list(found) + self.entries if rested else self.entries + list(found)):
                key = (entry["host"], entry["port"])
                if key in seen:
                    continue
                seen.add(key)
                merged.append(fresh.get(key, entry))
            self.entries = merged[:max(MAX_POOL, len(front))]
            self.index = 0
            if current is not None and not front and not rested:
                key = (current["host"], current["port"])
                self.index = next((i for i, e in enumerate(self.entries)
                                   if (e["host"], e["port"]) == key), 0)
            self.updated = time.time()
        self.save()
        if rested:
            self.wake()

    def drop(self, entry: Dict[str, Any]) -> None:
        if entry.get("pinned"):
            # The owner's exit stays in the pool even when it fails: it is rotated away from, not
            # deleted, and the next connection tries it again.
            with self.lock:
                if len(self.entries) > 1:
                    self.index = (self.index + 1) % len(self.entries)
            self.save()
            return
        with self.lock:
            gone = [i for i, e in enumerate(self.entries)
                    if e["host"] == entry.get("host") and e["port"] == entry.get("port")]
            self.entries = [e for i, e in enumerate(self.entries) if i not in gone]
            self.index -= sum(1 for i in gone if i < self.index)
            if self.index >= len(self.entries):
                self.index = 0
        self.save()


def http_get(url: str, tor: Tuple[str, int], timeout: float = 45.0) -> str:
    """Fetch a list through Tor.

    The hop runs as root, and root is deliberately not redirected by the firewall, so a plain
    urlopen() from here leaves the machine with no route at all (measured live: "probing 0
    candidates"). Tor's SOCKS port is on loopback, which root may always reach, and Tor itself
    dials out inside the Proton tunnel - so the list comes in the same way the probes go out.
    """
    import ssl
    from urllib.parse import urlsplit

    parts = urlsplit(url)
    host = parts.hostname or ""
    port = parts.port or (443 if parts.scheme == "https" else 80)
    path = parts.path + (f"?{parts.query}" if parts.query else "")
    sock = dial_tor(tor, host, port, timeout=timeout)
    try:
        if parts.scheme == "https":
            context = ssl.create_default_context()
            sock = context.wrap_socket(sock, server_hostname=host)
        sock.sendall(f"GET {path} HTTP/1.1\r\nHost: {host}\r\nConnection: close\r\n"
                     f"User-Agent: blackthorn-exit-hop\r\n\r\n".encode())
        chunks, total = [], 0
        while total < 4_000_000:
            chunk = sock.recv(65536)
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
    finally:
        try:
            sock.close()
        except OSError:
            pass
    raw = b"".join(chunks)
    head, _, body = raw.partition(b"\r\n\r\n")
    if b" 200" not in head.split(b"\r\n")[0] and b" 302" not in head.split(b"\r\n")[0]:
        raise OSError(f"list fetch answered {head.split(b' ')[1][:8] if b' ' in head else b'?'}")
    chunked = b"transfer-encoding: chunked" in head.lower()
    if not chunked:
        return body.decode("utf-8", "ignore")
    out, rest = b"", body
    while rest:
        line, _, rest = rest.partition(b"\r\n")
        try:
            size = int(line.strip() or b"0", 16)
        except ValueError:
            break
        if size == 0:
            break
        out += rest[:size]
        rest = rest[size + 2:]
    return out.decode("utf-8", "ignore")


def _tls_handshake(kind: str, proxy_host: str, proxy_port: int, tor: Tuple[str, int],
                   destination: str) -> socket.socket:
    """Open a verified TLS connection through one candidate, or close and raise."""
    import ssl

    sock = dial_tor(tor, proxy_host, proxy_port, timeout=PROBE_TIMEOUT)
    try:
        proxy_connect(sock, kind, destination, 443)
        sock.settimeout(PROBE_TIMEOUT)
        return ssl.create_default_context().wrap_socket(sock, server_hostname=destination)
    except Exception:
        try:
            sock.close()
        except OSError:
            pass
        raise


def probe(kind: str, host: str, port: int, tor: Tuple[str, int], *, strict: bool = True) -> Optional[Dict[str, Any]]:
    """Is this candidate usable *from a Tor exit*, and what address does it give us?

    The IP echo alone is not enough: an intercepting proxy can return a plausible address there
    while presenting its own certificate for GitHub or Google. Strict probes therefore require a
    real IP response and verified TLS handshakes to independent HTTPS destinations. A failed
    candidate is simply not admitted; the serving loop uses its Tor fallback.
    """
    sock = None
    started = time.time()
    try:
        sock = dial_tor(tor, host, port, timeout=PROBE_TIMEOUT)
        proxy_connect(sock, kind, ECHO_HOST, ECHO_PORT)
        import ssl

        sock = ssl.create_default_context().wrap_socket(sock, server_hostname=ECHO_HOST)
        sock.settimeout(PROBE_TIMEOUT)
        sock.sendall(f"GET {ECHO_PATH} HTTP/1.1\r\nHost: {ECHO_HOST}\r\nConnection: close\r\n"
                     f"User-Agent: blackthorn-exit-hop\r\n\r\n".encode())
        data = b""
        while len(data) < 4096:
            chunk = sock.recv(4096)
            if not chunk:
                break
            data += chunk
        head, separator, body = data.partition(b"\r\n\r\n")
        if not separator or b" 200" not in head.split(b"\r\n", 1)[0]:
            return None
        # "OK", HTML, and other short bodies are not IP-echo proofs. In particular, never admit a
        # proxy because it happened to answer the probe with a three-byte status body.
        import ipaddress

        try:
            ipaddress.ip_address(body.decode("ascii").strip())
        except (ValueError, UnicodeDecodeError):
            return None
        latency_ms = int((time.time() - started) * 1000)
        try:
            sock.close()
        except OSError:
            pass
        sock = None
        if strict:
            for destination in TLS_CHECK_HOSTS:
                checked = _tls_handshake(kind, host, port, tor, destination)
                checked.close()
        return {"kind": kind, "host": host, "port": port, "exit_ip": body.decode("ascii").strip(),
                "verified_at": int(time.time()), "latency_ms": latency_ms,
                "tls_verified": bool(strict)}
    except Exception:  # noqa: BLE001 - a dead or intercepting candidate is the normal case
        return None
    finally:
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
    return None


_last_client = 0.0


def client_activity() -> None:
    global _last_client
    _last_client = time.time()


def yield_to_clients() -> None:
    """Hold one background probe back while the machine's own requests are being served."""
    until = time.time() + YIELD_CAP_S
    while time.time() - _last_client < YIELD_TO_CLIENTS_S and time.time() < until:
        time.sleep(0.25)


def in_time(result: Optional[Dict[str, Any]]) -> bool:
    return bool(result) and int(result.get("latency_ms") or 0) <= MAX_LATENCY_MS


def admit(kind: str, host: str, port: int, tor: Tuple[str, int]) -> Optional[Dict[str, Any]]:
    """Does this candidate work, and does it work fast enough to be used?

    The first exchange pays for a new circuit, so it only shows that the candidate works. The second
    one is what a client would get.
    """
    yield_to_clients()
    # The first exchange pays for a new circuit and measures the client-visible latency. The second
    # one is the strict admission check: IP echo plus verified TLS to independent destinations.
    if not probe(kind, host, port, tor, strict=False):
        return None
    result = probe(kind, host, port, tor)
    return result if in_time(result) else None


def tor_alive(tor: Tuple[str, int]) -> bool:
    """Can Tor itself reach the echo right now? Asked before a proxy is blamed for a silence.

    When the tunnel under Tor is being replaced, or a circuit is slow to build, every proxy fails at
    once. Dropping them for that emptied the pool on every hiccup and set off another sweep.
    """
    try:
        dial_tor(tor, ECHO_HOST, ECHO_PORT, timeout=PROBE_TIMEOUT).close()
        return True
    except Exception:  # noqa: BLE001
        return False


def configured_exits() -> List[Tuple[str, str, int]]:
    """The exits the owner configured, parsed from ``BT_EXIT_PROXIES``."""
    import os as _os

    out: List[Tuple[str, str, int]] = []
    for item in (_os.environ.get(EXIT_ENV) or "").replace(";", ",").split(","):
        item = item.strip()
        if not item:
            continue
        kind = "socks5"
        if "://" in item:
            kind, item = item.split("://", 1)
            kind = "http" if kind.lower().startswith("http") else "socks5"
        parts = item.split(":")
        if len(parts) < 2:
            continue
        host, port = parts[0], parts[1]
        if len(parts) > 2:
            kind = "http" if parts[2].lower().startswith("http") else "socks5"
        if port.isdigit() and host:
            out.append((kind, host, int(port)))
    return out


def load_candidates(tor: Tuple[str, int], limit: int) -> List[Tuple[str, str, int]]:
    """Candidate ``(kind, host, port)`` tuples from the public lists, when explicitly enabled."""
    if not public_lists_enabled():
        return []
    import concurrent.futures as futures

    candidates: List[Tuple[str, str, int]] = []
    seen = set()

    def fetch(url: str) -> Tuple[str, str]:
        # Through Tor and nothing else. A direct request came first here: under the kill switch it
        # only burned its forty-second timeout, and without one it would have shown the machine's own
        # address to the list's host.
        for _ in range(2):
            try:
                text = http_get(url, tor)
            except Exception:  # noqa: BLE001 - the second try gets a fresh stream
                continue
            if text:
                return url, text
        log("could not fetch", url)
        return url, ""

    # The four lists are fetched in parallel. Sequentially, each of them could burn its whole
    # timeout before the first probe ran, which put the first verified exit five minutes away.
    urls_all = [(kind, url) for kind, urls in LISTS.items() for url in urls]
    with futures.ThreadPoolExecutor(max_workers=len(urls_all)) as pool_fetch:
        fetched = list(pool_fetch.map(lambda pair: (pair[0], *fetch(pair[1])), urls_all))
    for kind, _url, text in fetched:
        # A random sample, not the top of the file: a sweep that re-tests the same dead lines every
        # time never finds what the last one missed.
        lines = text.splitlines()
        random.shuffle(lines)
        for line in lines[:limit]:
            line = line.strip()
            if line.count(":") != 1:
                continue
            host, _, port = line.partition(":")
            if not port.isdigit() or line in seen:
                continue
            seen.add(line)
            candidates.append((kind, host, int(port)))
    return candidates


def refresh(pool: Pool, tor: Tuple[str, int], limit: int = MAX_CANDIDATES,
            workers: int = DEEP_WORKERS, want: int = 8) -> List[Dict[str, Any]]:
    import concurrent.futures as futures

    pool._last_sweep = time.time()
    candidates = load_candidates(tor, limit)
    log(f"probing {len(candidates)} candidates through tor")
    found: List[Dict[str, Any]] = []
    executor = futures.ThreadPoolExecutor(max_workers=workers)
    try:
        jobs = {executor.submit(admit, kind, host, port, tor): (kind, host, port)
                for kind, host, port in candidates}
        for job in futures.as_completed(jobs, timeout=900):
            try:
                result = job.result()
            except Exception:
                continue
            if result:
                found.append(result)
                log("verified exit", result["host"], result["port"], "->", result["exit_ip"])
                # Publish as soon as anything is verified: a sweep of hundreds of candidates takes
                # minutes, and until the pool is non-empty the machine exits at a Tor exit. The
                # first good proxy is worth having immediately, the rest can arrive behind it.
                if len(pool.entries) < MIN_POOL:
                    pool.merge([result])
                if len(found) >= want:
                    break
    except futures.TimeoutError:
        log(f"the sweep ran out of time with {len(found)} exit(s)")
    finally:
        # The candidates not yet started are dropped with the sweep. Leaving the pool's own exit to
        # wait for them kept a hundred more circuits coming after the answer was already known.
        executor.shutdown(wait=False, cancel_futures=True)
    pinned: List[Dict[str, Any]] = []
    for kind, host, port in configured_exits():
        verified = probe(kind, host, port, tor)
        if verified:
            verified["pinned"] = True
            pinned.append(verified)
        else:
            # A pinned exit that does not answer is still kept: it is the owner's, and a transient
            # failure is not a reason to forget it.
            pinned.append({"kind": kind, "host": host, "port": port, "exit_ip": "",
                           "verified_at": 0, "pinned": True, "tls_verified": False})
    if pinned or found:
        # Fastest first among the new ones; what was already in use stays in front of them.
        pool.merge(sorted(found, key=lambda e: int(e.get("latency_ms") or 0)), front=pinned)
    pool._empty_sweeps = 0 if found else pool._empty_sweeps + 1
    return found


def sweep_due(pool: Pool) -> bool:
    """Is it time to look for more exits? Need decides whether, the gap decides how often."""
    wanted = (pool.need_refresh or len(pool.entries) < MIN_POOL
              or time.time() - pool.updated > REFRESH_AFTER_S)
    if not wanted:
        return False
    gap = SWEEP_GAP_LOW if pool.entries else SWEEP_GAP_EMPTY
    gap = min(SWEEP_GAP_MAX, gap * (2 ** min(4, pool._empty_sweeps)))
    return time.time() - pool._last_sweep >= gap


def refresher_tick(pool: Pool, tor: Tuple[str, int]) -> str:
    """One pass of pool upkeep: refill when due, otherwise re-verify what is already there."""
    if sweep_due(pool):
        pool.need_refresh = False
        refresh(pool, tor, limit=QUICK_LIMIT, workers=QUICK_WORKERS, want=MIN_POOL)
        return "refresh"
    if time.time() - getattr(pool, "_checked_current", 0.0) > 45:
        # The exit in use is the one that matters. Re-probing it every 45 s means a dead exit is
        # replaced before a client has to pay for the retry, which is what keeps a three-hop chain
        # inside a normal HTTP timeout.
        pool._checked_current = time.time()
        if not pool.resting:
            validate_current(pool, tor)
        elif time.time() - pool._rested_at >= pool.rest_length() and validate_current(pool, tor):
            pool.wake()
        if len(pool.entries) < MIN_POOL:
            pool.need_refresh = True
    if time.time() - getattr(pool, "_checked_exits", 0.0) > 600:
        # Free proxies die within the hour. Re-verify the pool so a rotation does not hand the
        # machine a corpse, and so the pool describes reality rather than a list scanned long ago.
        pool._checked_exits = time.time()
        verify_pool(pool, tor)
        return "verify"
    return "idle"


def validate_current(pool: Pool, tor: Tuple[str, int]) -> Optional[Dict[str, Any]]:
    """Re-probe the exit the hop is using, and move on if it stopped answering."""
    entry = pool.current()
    if not entry:
        return None
    for _ in range(2):
        if in_time(probe(str(entry.get("kind") or "socks5"), entry["host"], int(entry["port"]), tor)):
            entry["strikes"] = 0
            return entry
    if not tor_alive(tor):
        log("tor did not answer either; keeping exit", entry.get("host"))
        return entry
    log("exit", entry.get("host"), "stopped answering; rotating away from it")
    pool.drop(entry)
    # What follows it has not been measured now, so a resting pool is not woken by it.
    return None if pool.resting else pool.current()


def verify_pool(pool: Pool, tor: Tuple[str, int]) -> None:
    """Re-probe the entries already in the pool and drop the ones that stopped answering."""
    import concurrent.futures as futures

    with pool.lock:
        entries = list(pool.entries)
    if not entries:
        return
    if not tor_alive(tor):
        log("tor is not answering; the pool is left as it is")
        return
    keep: List[Dict[str, Any]] = []
    gone: List[Dict[str, Any]] = []
    with futures.ThreadPoolExecutor(max_workers=min(8, len(entries))) as executor:
        jobs = {executor.submit(probe, e.get("kind", "socks5"), e["host"], int(e["port"]), tor): e
                for e in entries}
        for job in futures.as_completed(jobs, timeout=180):
            entry = jobs[job]
            try:
                result = job.result()
            except Exception:  # noqa: BLE001
                result = None
            if in_time(result):
                keep.append(result)
            else:
                gone.append(entry)
                log("exit", entry.get("host"), "stopped answering; dropped")
    for entry in gone:
        pool.drop(entry)
    if len(keep) < MIN_POOL:
        pool.need_refresh = True


# --------------------------------------------------------------------------- server
def _bootstrap(pool: "Pool", tor: Tuple[str, int]) -> None:
    """Fill an empty pool, off the accept path: a quick pass first, then a deep one."""
    if pool.entries:
        return
    try:
        refresh(pool, tor, limit=QUICK_LIMIT, workers=QUICK_WORKERS, want=MIN_POOL)
    except Exception as exc:  # noqa: BLE001 - an empty pool degrades to a Tor exit, it never fails
        log("quick pool refresh failed:", type(exc).__name__)
    if len(pool.entries) >= MIN_POOL:
        return
    try:
        refresh(pool, tor)
    except Exception as exc:  # noqa: BLE001
        log("deep pool refresh failed:", type(exc).__name__)


def serve(listen: Tuple[str, int], tor: Tuple[str, int], pool: Pool) -> int:
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        server.bind(listen)
    except OSError as exc:
        # One hop per machine. A second apply must not fight the first for the port.
        log(f"cannot listen on {listen[0]}:{listen[1]} ({exc}); another hop is already serving")
        return 0
    server.listen(128)
    log(f"exit hop listening on {listen[0]}:{listen[1]} via tor {tor[0]}:{tor[1]}")
    # The listener comes up first and the pool fills behind it: a slow or dead proxy list must never
    # hold the machine's internet hostage while candidates are being probed.
    threading.Thread(target=_bootstrap, args=(pool, tor), daemon=True).start()

    def open_upstream(entry: Optional[Dict[str, Any]], host: str, port: int,
                      circuit: str = "") -> socket.socket:
        """Dial Tor, then (when a proxy is in the pool) the proxy, then the destination."""
        if entry is None:
            return dial_tor(tor, host, port, timeout=TOR_TIMEOUT, circuit=circuit)
        sock = dial_tor(tor, entry["host"], int(entry["port"]))
        try:
            proxy_connect(sock, str(entry.get("kind") or "socks5"), host, port)
        except Exception:
            sock.close()
            raise
        return sock

    def race(host: str, port: int, first: bytes) -> Tuple[Optional[socket.socket], bytes]:
        """Send ``first`` through the exit in use, and beside it through the next when that is slow.

        Returns the connection that answered and its first bytes. An exit is blamed only when another
        one answered the same request: when nothing answers, the destination or the tunnel is down,
        and that is not the proxies' doing.
        """
        client_activity()
        plan: List[Optional[Dict[str, Any]]] = list(pool.choices(ATTEMPTS))
        proxies = len(plan)
        # The Tor exit itself: always there, never dropped. Twice, the second time on a new circuit.
        plan += [None, None]
        answers: "queue.Queue[Tuple[int, Optional[socket.socket], bytes, str]]" = queue.Queue()
        settled = threading.Event()
        deadline = time.time() + OVERALL_TIMEOUT

        def attempt(number: int, entry: Optional[Dict[str, Any]]) -> None:
            sock = None
            try:
                sock = open_upstream(entry, host, port, circuit=f"hop-{uuid.uuid4().hex}" if number > proxies else "")
                if settled.is_set():
                    raise OSError("another exit answered first")
                sock.sendall(first)
                sock.settimeout(max(1.0, deadline - time.time()))
                head = sock.recv(65536)
                if not head:
                    raise OSError("accepted the connection and closed it without answering")
                if settled.is_set():
                    raise OSError("another exit answered first")
                answers.put((number, sock, head, ""))
            except Exception as exc:  # noqa: BLE001 - reported to the race, never raised
                if sock is not None:
                    try:
                        sock.close()
                    except OSError:
                        pass
                answers.put((number, None, b"", str(exc) or type(exc).__name__))

        started = 0
        failed: Dict[int, str] = {}
        winner: Optional[Tuple[int, socket.socket, bytes]] = None
        while time.time() < deadline and len(failed) < len(plan):
            if started > len(failed):           # something is running: give it its head start
                wait = max(0.1, deadline - time.time())
                if started < len(plan):
                    wait = HEDGE_AFTER if started <= proxies else TOR_HEDGE_AFTER
                try:
                    number, sock, head, why = answers.get(timeout=wait)
                    if sock is not None:
                        winner = (number, sock, head)
                        break
                    failed[number] = why
                except queue.Empty:
                    pass
            if started < len(plan):
                threading.Thread(target=attempt, args=(started, plan[started]), daemon=True).start()
                started += 1
        settled.set()

        def discard_late() -> None:
            """An attempt that answers after the race is over must not leave its socket open."""
            for _ in range(started - len(failed) - (1 if winner else 0)):
                try:
                    late = answers.get(timeout=OVERALL_TIMEOUT)
                except queue.Empty:
                    return
                if late[1] is not None:
                    try:
                        late[1].close()
                    except OSError:
                        pass

        threading.Thread(target=discard_late, daemon=True).start()
        if winner is None:
            return None, b""
        number, sock, head = winner
        for index in range(number):
            entry = plan[index]
            if entry is not None:
                log("exit", entry.get("host"), "failed:", failed.get(index, f"silent for {HEDGE_AFTER:.0f}s"))
                pool.strike(entry)
        chosen = plan[number]
        if chosen is None:
            if proxies:
                log("every exit proxy failed; this connection ended at the tor exit")
                pool.rest()
            pool.need_refresh = True
        elif chosen.get("strikes"):
            chosen["strikes"] = 0
        return sock, head

    def connect_only(host: str, port: int) -> socket.socket:
        """A connection whose first bytes may not be sent twice: only the dialing may be retried."""
        last: Exception = OSError("no exit")
        failed: List[Dict[str, Any]] = []
        client_activity()
        choices = list(pool.choices(ATTEMPTS))
        for number, entry in enumerate(choices + [None, None]):
            try:
                sock = open_upstream(entry, host, port,
                                     circuit=f"hop-{uuid.uuid4().hex}" if number > len(choices) else "")
            except Exception as exc:  # noqa: BLE001
                last = exc
                if entry is not None:
                    failed.append(entry)
                continue
            for bad in failed:
                pool.strike(bad)
            return sock
        raise last

    def handle(client: socket.socket) -> None:
        upstream = None
        told = False
        try:
            client.settimeout(30)
            host, port = read_socks5_request(client)
            # The client cannot speak until it is told the connection is open, so the check happens
            # after the reply: hold the client's first bytes, hand them to a proxy, and if that
            # proxy closes without answering, hand them to the next one. A proxy that accepts every
            # CONNECT and then drops the stream is the normal failure mode of a free list (measured
            # live: the unproxied path through the relay answered nothing at all while the proxied
            # path worked, because the relay asks for IP addresses and those proxies dropped them).
            client.sendall(b"\x05\x00\x00\x01\x00\x00\x00\x00\x00\x00")
            told = True
            client.settimeout(FIRST_BYTES_WAIT)
            first = b""
            try:
                first = client.recv(65536)
                if not first:
                    client.close()              # the client left without asking for anything
                    return
                # A handshake split over two reads is completed before it is sent anywhere: half a
                # ClientHello gets no answer from any exit, and the wait would be blamed on the proxy.
                client.settimeout(10)
                while tls_hello_missing(first):
                    more = client.recv(65536)
                    if not more:
                        break
                    first += more
            except socket.timeout:
                pass
            client.settimeout(None)

            if first and replayable(first):
                upstream, head = race(host, port, first)
                if upstream is None:
                    raise OSError(f"no exit could reach {host}:{port}")
                client.sendall(head)
            else:
                # Either the server speaks first, or the bytes are a request that must not be
                # delivered twice.
                upstream = connect_only(host, port)
                if first:
                    upstream.sendall(first)
            relay(client, upstream)
        except Exception as exc:  # noqa: BLE001 - one bad client must not stop the front
            if not told:
                try:
                    client.sendall(b"\x05\x01\x00\x01\x00\x00\x00\x00\x00\x00")
                except OSError:
                    pass
            # Once the client has been told the connection is open, the only honest failure left is
            # to close it. A SOCKS error here arrives as data and reads as "wrong version number".
            if "connection closed" not in str(exc):
                log("client failed:", type(exc).__name__, str(exc)[:120])
            for sock in (client, upstream):
                try:
                    if sock is not None:
                        sock.close()
                except OSError:
                    pass

    def refresher() -> None:
        while REFRESH_ENABLED:
            time.sleep(15)
            if not REFRESH_ENABLED:
                return
            try:
                refresher_tick(pool, tor)
            except Exception as exc:  # noqa: BLE001 - the pool is repaired, never fatal
                log("pool upkeep failed:", type(exc).__name__)

    threading.Thread(target=refresher, daemon=True).start()
    while True:
        try:
            client, _ = server.accept()
        except OSError:
            continue
        threading.Thread(target=handle, args=(client,), daemon=True).start()


def status(pool: Pool) -> Dict[str, Any]:
    current = None if pool.resting else pool.current()
    usable = [e for e in pool.entries if e.get("tls_verified") is not False]
    return {
        "ok": True, "mode": "tor+proxy" if current else "tor", "resting": pool.resting,
        "exit_layer": "proxy" if current else "tor",
        "current": current or {},
        "pool": len(usable),
        "pool_updated": int(pool.updated),
        "note": ("the last hop is the proxy above: sites see its address, not the machine's, not the "
                 "Proton uplink and not a Tor exit" if current else
                 "no proxy answers in time right now: the chain ends at the Tor exit"),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="exit hop: Tor then a proxy")
    parser.add_argument("cmd", choices=("serve", "refresh", "rotate", "status"))
    parser.add_argument("--listen", default="127.0.0.1:8120")
    parser.add_argument("--tor", default="127.0.0.1:9050")
    parser.add_argument("--state", default=STATE_DEFAULT)
    parser.add_argument("--limit", type=int, default=MAX_CANDIDATES)
    args = parser.parse_args()
    host, _, port = args.listen.rpartition(":")
    listen = (host or "127.0.0.1", int(port))
    thost, _, tport = args.tor.rpartition(":")
    tor = (thost or "127.0.0.1", int(tport))
    pool = Pool(args.state)

    if args.cmd == "serve":
        return serve(listen, tor, pool)
    if args.cmd == "refresh":
        found = refresh(pool, tor, args.limit)
        print(json.dumps({**status(pool), "found": len(found)}))
        return 0 if found else 1
    if args.cmd == "rotate":
        before = pool.current() or {}
        after = pool.rotate() or {}
        print(json.dumps({"ok": True, "before": before, "after": after,
                          "changed": bool(before and after and before.get("exit_ip") != after.get("exit_ip"))}))
        return 0
    print(json.dumps(status(pool)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
