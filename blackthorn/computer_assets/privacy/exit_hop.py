#!/usr/bin/env python3
"""The last hop of the chain: a local SOCKS5 front whose traffic leaves through Tor *and then* a
proxy, so the address a site sees is neither the machine, nor the Proton uplink, nor a Tor exit.

    client -> exit_hop (127.0.0.1:8120) -> Tor SOCKS (9050) -> Proton tunnel -> public proxy -> site

Why it is built this way. The owner asked for ``Proton -> Tor -> WARP``. WARP cannot follow Tor:
Tor answers SOCKS5 ``UDP ASSOCIATE`` with ``rep=0x07`` (TCP only) and WARP's transports are UDP only
— measured, see ``blackthorn/warp.py``. A *proxy* hop can follow Tor, because it is TCP, so this is
the same architecture with an available last hop: the exit belongs to the proxy operator.

What this process does:

* ``serve``   — a SOCKS5 server for the machine's own tools. Each connection is dialed to Tor, then
  the Tor exit is asked to reach the chosen public proxy, then the proxy is asked for the real
  destination. The proxy never learns the machine's address (it sees a Tor exit) and the destination
  never learns the Tor exit (it sees the proxy).
* ``refresh`` — downloads the public lists, probes each candidate **through the live Tor circuit**
  and keeps only the ones that answer with an IP echo. Verification is the only admission test.
* ``rotate``  — move to the next verified exit proxy. A rotation that keeps the same exit address is
  reported as no change, never as a rotation.
* ``status``  — what the chain currently is, in JSON, for the privacy layer and the dashboard.

Public proxies come and go, so the pool is re-probed on a timer and a failed proxy is dropped on
first use. If no proxy verifies, ``serve`` keeps working as a plain Tor front and says so: a broken
hop must never take the machine's internet away.
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import struct
import sys
import threading
import time
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

STATE_DEFAULT = "/workspace/privacy/exit_hop.json"
# The echo is fetched over TLS on purpose. Nearly everything this machine does is HTTPS, and a
# proxy that answers on port 80 but not 443 is not an exit: measured live, the first pool filled
# with proxies that passed an :80 probe and silently dropped every :443 connection, so the hop
# answered plain HTTP and nothing else.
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
MAX_CANDIDATES = 200
PROBE_TIMEOUT = 12.0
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


def dial_tor(tor: Tuple[str, int], host: str, port: int, timeout: float = 25.0) -> socket.socket:
    """Ask Tor to open a TCP stream to ``host:port`` (the proxy, never the final destination)."""
    sock = socket.create_connection(tor, timeout=timeout)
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
    try:
        while True:
            data = src.recv(65536)
            if not data:
                break
            dst.sendall(data)
    except OSError:
        pass
    finally:
        for s in (src, dst):
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


# --------------------------------------------------------------------------- pool
class Pool:
    def __init__(self, state_path: str):
        self.path = state_path
        self.lock = threading.Lock()
        self.entries: List[Dict[str, Any]] = []
        self.index = 0
        self.updated = 0.0
        self.load()

    def load(self) -> None:
        try:
            with open(self.path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
            self.entries = [e for e in data.get("entries") or [] if e.get("host") and e.get("port")]
            self.updated = float(data.get("updated") or 0)
        except Exception:
            self.entries, self.updated = [], 0.0

    def save(self) -> None:
        try:
            os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as handle:
                json.dump({"updated": self.updated, "entries": self.entries}, handle)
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
        entries, updated = self.entries, self.updated
        self.load()
        self._loaded_mtime = mtime
        if not self.entries:
            self.entries, self.updated = entries, updated
        elif [e.get("exit_ip") for e in self.entries] != [e.get("exit_ip") for e in entries]:
            log(f"pool reloaded from disk: {len(self.entries)} verified exit(s), next {self.entries[0].get('host')}")

    def current(self) -> Optional[Dict[str, Any]]:
        self._reload_if_changed()
        with self.lock:
            if not self.entries:
                return None
            return self.entries[self.index % len(self.entries)]

    def rotate(self) -> Optional[Dict[str, Any]]:
        with self.lock:
            if len(self.entries) < 2:
                return self.entries[0] if self.entries else None
            self.index = (self.index + 1) % len(self.entries)
            return self.entries[self.index]

    def drop(self, entry: Dict[str, Any]) -> None:
        with self.lock:
            self.entries = [e for e in self.entries if not (e["host"] == entry.get("host") and e["port"] == entry.get("port"))]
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


def probe(kind: str, host: str, port: int, tor: Tuple[str, int]) -> Optional[Dict[str, Any]]:
    """Is this candidate usable *from a Tor exit*, and what address does it give us?"""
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
        sock.close()
        body = data.split(b"\r\n\r\n", 1)[-1].strip()
        if body and len(body) < 40:
            return {"kind": kind, "host": host, "port": port, "exit_ip": body.decode().strip(),
                    "verified_at": int(time.time())}
    except Exception:  # noqa: BLE001 - a dead candidate is the normal case
        return None
    return None


def refresh(pool: Pool, tor: Tuple[str, int], limit: int = MAX_CANDIDATES) -> List[Dict[str, Any]]:
    import concurrent.futures as futures

    candidates: List[Tuple[str, str, int]] = []
    seen = set()
    for kind, urls in LISTS.items():
        for url in urls:
            text = ""
            for attempt in (lambda: urllib.request.urlopen(url, timeout=40).read().decode("utf-8", "ignore"),
                            lambda: http_get(url, tor)):
                try:
                    text = attempt()
                except Exception:
                    continue
                if text:
                    break
            if not text:
                log("could not fetch", url)
                continue
            for line in text.splitlines()[:limit]:
                line = line.strip()
                if line.count(":") != 1:
                    continue
                host, _, port = line.partition(":")
                if not port.isdigit() or line in seen:
                    continue
                seen.add(line)
                candidates.append((kind, host, int(port)))
    log(f"probing {len(candidates)} candidates through tor")
    found: List[Dict[str, Any]] = []
    with futures.ThreadPoolExecutor(max_workers=20) as executor:
        jobs = {executor.submit(probe, kind, host, port, tor): (kind, host, port)
                for kind, host, port in candidates}
        for job in futures.as_completed(jobs, timeout=600):
            try:
                result = job.result()
            except Exception:
                continue
            if result:
                found.append(result)
                log("verified exit", result["host"], result["port"], "->", result["exit_ip"])
                if len(found) >= 8:
                    break
    if found:
        with pool.lock:
            pool.entries = found
            pool.index = 0
            pool.updated = time.time()
        pool.save()
    return found


# --------------------------------------------------------------------------- server
def _bootstrap(pool: "Pool", tor: Tuple[str, int]) -> None:
    """Fill an empty pool once, off the accept path."""
    if pool.entries:
        return
    try:
        refresh(pool, tor)
    except Exception as exc:  # noqa: BLE001 - an empty pool degrades to a Tor exit, it never fails
        log("initial pool refresh failed:", type(exc).__name__)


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

    def handle(client: socket.socket) -> None:
        upstream = None
        try:
            host, port = read_socks5_request(client)
            tried = 0
            last: Optional[Exception] = None
            while tried < 3:
                entry = pool.current()
                tried += 1
                try:
                    if entry is None:
                        upstream = dial_tor(tor, host, port)
                        log("no exit proxy verified: this connection ended at the tor exit")
                    else:
                        upstream = dial_tor(tor, entry["host"], int(entry["port"]))
                        proxy_connect(upstream, str(entry.get("kind") or "socks5"), host, port)
                    break
                except Exception as exc:  # noqa: BLE001
                    last = exc
                    if upstream is not None:
                        upstream.close()
                        upstream = None
                    if entry is not None:
                        log("exit", entry.get("host"), "failed:", exc)
                        pool.drop(entry)
                    continue
            if upstream is None:
                # Every verified proxy refused this connection. A hop exists to keep the chain
                # working, so the last resort is the Tor exit - still not the Proton address - and
                # the status says the last hop was Tor for exactly as long as the pool is empty.
                log("every exit proxy failed; this connection ended at the tor exit")
                upstream = dial_tor(tor, host, port)
            client.sendall(b"\x05\x00\x00\x01\x00\x00\x00\x00\x00\x00")
            threading.Thread(target=pump, args=(client, upstream), daemon=True).start()
            pump(upstream, client)
        except Exception as exc:  # noqa: BLE001 - one bad client must not stop the front
            try:
                client.sendall(b"\x05\x01\x00\x01\x00\x00\x00\x00\x00\x00")
            except OSError:
                pass
            if "connection closed" not in str(exc):
                log("client failed:", type(exc).__name__, str(exc)[:120])
            try:
                client.close()
            except OSError:
                pass

    def refresher() -> None:
        while REFRESH_ENABLED:
            time.sleep(60)
            if not REFRESH_ENABLED:
                return
            if len(pool.entries) < 3 or time.time() - pool.updated > REFRESH_AFTER_S:
                try:
                    refresh(pool, tor)
                except Exception as exc:  # noqa: BLE001
                    log("pool refresh failed:", type(exc).__name__)

    threading.Thread(target=refresher, daemon=True).start()
    while True:
        try:
            client, _ = server.accept()
        except OSError:
            continue
        threading.Thread(target=handle, args=(client,), daemon=True).start()


def status(pool: Pool) -> Dict[str, Any]:
    current = pool.current()
    return {
        "ok": True, "mode": "tor+proxy" if current else "tor",
        "exit_layer": "proxy" if current else "tor",
        "current": current or {},
        "pool": len(pool.entries),
        "pool_updated": int(pool.updated),
        "note": ("the last hop is the proxy above: sites see its address, not the machine's, not the "
                 "Proton uplink and not a Tor exit" if current else
                 "no proxy verified right now: the chain ends at the Tor exit"),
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
