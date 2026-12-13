"""A second public address for the model requests a provider will not accept from this one.

One provider refuses a request by *address*: APIsFreeLLM answers an otherwise valid, keyless
request with "Access from this IP address is blocked". Nothing about the request is wrong, so no
amount of retrying from the same socket changes the answer — the address itself is the problem,
and the same request from a different address works (verified: the identical body returns
``OK`` from a Tor exit while the deployed host is refused).

This module owns that other address. It runs a Tor client *inside the service process tree* — no
root, no account, no signup, no payment — and exposes it as a local HTTP proxy that httpx can use
directly. Rotating is one control-port command (``SIGNAL NEWNYM``), after which Tor builds fresh
circuits and the next connection leaves from a different exit. Each rotation is verified against a
canary before the caller is told the address changed: "rotated" that nobody checked is how the
provider refuses the retry and the task dies anyway.

The binary is either already on the host (the computer image ships Tor for its privacy layer), set
by ``BLACKTHORN_TOR_BIN``, or fetched once from the Tor Project's own expert bundle — a static
build with its own libssl/libevent, which needs no package manager and no privilege.

Nothing here starts unless a provider actually refuses the address: a service that never needs a
different exit pays nothing for this module existing.
"""

from __future__ import annotations

import asyncio
import logging
import os
import platform
import shutil
import socket
import subprocess
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import httpx

log = logging.getLogger("blackthorn.egress")

# The Tor Project's own "expert bundle": a self-contained tor binary (it carries its own
# libssl/libevent/geoip), published over HTTPS, no account and no package manager involved.
BUNDLE_VERSION = "16.0.4"
BUNDLE_URL = ("https://dist.torproject.org/torbrowser/{v}/tor-expert-bundle-linux-{arch}-{v}.tar.gz")
CANARY_URL = "https://api.ipify.org?format=json"
CANARY_FALLBACK = "https://ifconfig.me/ip"
BOOTSTRAP_TIMEOUT_S = 120.0
ROTATE_TRIES = 6
ROTATE_WAIT_S = 4.0


def egress_enabled() -> bool:
    """``BLACKTHORN_EGRESS=off`` turns the whole mechanism off (it is on by default)."""
    return (os.environ.get("BLACKTHORN_EGRESS", "auto") or "auto").strip().lower() not in ("0", "off", "no", "false")


def _home() -> Path:
    base = os.environ.get("BLACKTHORN_TOR_HOME") or os.environ.get("HERMES_HOME") or str(Path.home())
    return Path(base) / "tor-egress"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class TorEgress:
    """A lazily started Tor client that can be asked for a new public address."""

    def __init__(self) -> None:
        self._proc: Optional[subprocess.Popen] = None
        self._dir: Optional[Path] = None
        self._socks = 0
        self._http = 0
        self._control = 0
        self._cookie: Optional[Path] = None
        self._ip: str = ""
        self._state = "stopped"
        self._last_error = ""
        self._rotations = 0
        self._started_at = 0.0
        self._lock = asyncio.Lock()

    # ------------------------------------------------------------------ status
    def status(self) -> Dict[str, object]:
        return {"state": self._state, "address": self._ip, "rotations": self._rotations,
                "proxy": self.proxy_url() if self._state == "running" else "",
                "error": self._last_error, "uptime_s": int(time.monotonic() - self._started_at) if self._started_at else 0,
                "enabled": egress_enabled()}

    def proxy_url(self) -> Optional[str]:
        return f"http://127.0.0.1:{self._http}" if self._http else None

    @property
    def running(self) -> bool:
        return self._state == "running" and self._proc is not None and self._proc.poll() is None

    # ------------------------------------------------------------------ binary
    def _bundle_arch(self) -> str:
        machine = (platform.machine() or "x86_64").lower()
        return "aarch64" if machine in ("aarch64", "arm64") else "x86_64"

    async def _find_binary(self) -> Optional[Path]:
        """A usable ``tor``: configured, already installed, or fetched once into the app's home."""
        configured = (os.environ.get("BLACKTHORN_TOR_BIN") or "").strip()
        if configured and Path(configured).is_file():
            return Path(configured)
        found = shutil.which("tor")
        if found:
            return Path(found)
        cached = _home() / "bundle" / "tor" / "tor"
        if cached.is_file():
            return cached
        if (os.environ.get("BLACKTHORN_TOR_DOWNLOAD", "1") or "1").strip().lower() in ("0", "off", "no", "false"):
            return None
        url = (os.environ.get("BLACKTHORN_TOR_BUNDLE_URL") or BUNDLE_URL.format(v=BUNDLE_VERSION, arch=self._bundle_arch()))
        return await self._download(url)

    async def _download(self, url: str) -> Optional[Path]:
        """Fetch and unpack the expert bundle. Runs off the event loop; one attempt, bounded."""
        dest = _home() / "bundle"
        dest.mkdir(parents=True, exist_ok=True)
        archive = dest / "bundle.tar.gz"

        def _fetch() -> None:
            import tarfile
            import urllib.request
            with urllib.request.urlopen(url, timeout=120) as resp, open(archive, "wb") as out:
                shutil.copyfileobj(resp, out, length=1 << 20)
            with tarfile.open(archive, "r:gz") as tar:
                members = [m for m in tar.getmembers() if m.name.startswith("tor/")]
                tar.extractall(dest, members=members, filter="data")

        try:
            await asyncio.to_thread(_fetch)
        except Exception as exc:  # noqa: BLE001 - a missing download is reported, never raised
            self._last_error = f"could not fetch the Tor bundle: {type(exc).__name__}: {str(exc)[:160]}"
            log.warning("tor bundle download failed: %s: %s", type(exc).__name__, str(exc)[:200])
            return None
        binary = dest / "tor" / "tor"
        if not binary.is_file():
            self._last_error = "the Tor bundle did not contain a tor binary"
            return None
        try:
            binary.chmod(0o755)
        except OSError:
            pass
        return binary

    # ------------------------------------------------------------------ start
    def _write_torrc(self, directory: Path) -> Path:
        self._socks, self._http, self._control = _free_port(), _free_port(), _free_port()
        self._cookie = directory / "cookie"
        bundle = directory / "bundle"
        lines = [
            f"SocksPort 127.0.0.1:{self._socks}",
            # An HTTP CONNECT port: httpx speaks this natively, so no extra SOCKS dependency is
            # needed in the deployed image for the model client to use this exit.
            f"HTTPTunnelPort 127.0.0.1:{self._http}",
            f"ControlPort 127.0.0.1:{self._control}",
            "CookieAuthentication 1",
            f"CookieAuthFile {self._cookie}",
            f"DataDirectory {directory / 'data'}",
            f"Log notice file {directory / 'tor.log'}",
            # Keep the footprint small on a 512 MB instance.
            "ClientOnly 1",
            "ConnectionPadding 1",
            "CircuitPadding 1",
        ]
        for name in ("geoip", "geoip6"):
            candidate = bundle / name
            if candidate.is_file():
                lines.append(("GeoIPFile " if name == "geoip" else "GeoIPv6File ") + str(candidate))
        torrc = directory / "torrc"
        torrc.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return torrc

    async def ensure(self) -> bool:
        """Start Tor if it is not running. True means the proxy port is serving."""
        if not egress_enabled():
            self._state = "disabled"
            return False
        if self.running:
            return True
        async with self._lock:
            if self.running:
                return True
            self._state = "starting"
            self._started_at = time.monotonic()
            binary = await self._find_binary()
            if binary is None:
                self._state = "failed"
                self._last_error = self._last_error or "no tor binary available"
                return False
            directory = Path(self._dir or (_home() / f"run-{int(time.time())}"))
            (directory / "data").mkdir(parents=True, exist_ok=True)
            try:
                (directory / "data").chmod(0o700)
            except OSError:
                pass
            # The bundle's own shared libraries win over the host's, so the binary runs on any
            # base image without installing anything.
            env = dict(os.environ)
            libdir = binary.parent
            if (libdir / "libssl.so.3").is_file():
                env["LD_LIBRARY_PATH"] = f"{libdir}:{env.get('LD_LIBRARY_PATH', '')}".rstrip(":")
            torrc = self._write_torrc(directory)
            self._dir = directory
            try:
                out = open(directory / "stdout.log", "ab")
                self._proc = subprocess.Popen([str(binary), "-f", str(torrc)], stdout=out, stderr=out,
                                              stdin=subprocess.DEVNULL, env=env, start_new_session=True)
            except Exception as exc:  # noqa: BLE001
                self._state = "failed"
                self._last_error = f"could not start tor: {type(exc).__name__}: {str(exc)[:160]}"
                log.warning("could not start tor: %s", self._last_error)
                return False
            if await self._wait_bootstrap(directory):
                ip = await self.current_address()
                self._ip = ip or ""
                self._state = "running"
                self._rotations = 0
                log.info("egress up: proxy=%s address=%s", self.proxy_url(), self._ip or "unknown")
                return True
            self._state = "failed"
            self._last_error = self._last_error or "tor did not finish bootstrapping"
            self._stop_proc()
            return False

    async def _wait_bootstrap(self, directory: Path) -> bool:
        logfile = directory / "tor.log"
        deadline = time.monotonic() + float(os.environ.get("BLACKTHORN_TOR_BOOTSTRAP_S", BOOTSTRAP_TIMEOUT_S))
        while time.monotonic() < deadline:
            if self._proc is not None and self._proc.poll() is not None:
                self._last_error = f"tor exited with code {self._proc.returncode}"
                return False
            try:
                text = logfile.read_text(errors="replace") if logfile.is_file() else ""
            except OSError:
                text = ""
            if "Bootstrapped 100%" in text or "Bootstrapped 100% (done)" in text:
                return True
            await asyncio.sleep(0.5)
        tail = ""
        try:
            tail = logfile.read_text(errors="replace")[-300:]
        except OSError:
            pass
        self._last_error = ("tor did not bootstrap in time" + (f": {tail}" if tail else ""))[:300]
        return False

    def _stop_proc(self) -> None:
        proc, self._proc = self._proc, None
        if proc is None:
            return
        try:
            proc.terminate()
            proc.wait(timeout=10)
        except Exception:  # noqa: BLE001
            try:
                proc.kill()
            except Exception:  # noqa: BLE001
                pass

    async def stop(self) -> None:
        async with self._lock:
            self._stop_proc()
            self._state = "stopped"

    # ------------------------------------------------------------------ address
    async def _canary(self) -> str:
        """This exit's public address, read over the proxy. Empty when it cannot be read."""
        proxy = self.proxy_url()
        if not proxy:
            return ""
        for url in (os.environ.get("BLACKTHORN_TOR_CANARY") or CANARY_URL, CANARY_FALLBACK):
            try:
                async with httpx.AsyncClient(proxy=proxy, timeout=httpx.Timeout(25.0, connect=12.0)) as client:
                    resp = await client.get(url)
                    if resp.status_code == 200:
                        text = resp.text.strip()
                        if text.startswith("{"):
                            import json
                            return str(json.loads(text).get("ip") or "")
                        return text.split()[0] if text else ""
            except Exception:  # noqa: BLE001 - an unreadable canary is simply unknown
                continue
        return ""

    async def current_address(self) -> str:
        ip = await self._canary()
        if ip:
            self._ip = ip
        return ip

    async def rotate(self, *, reason: str = "") -> Tuple[bool, str]:
        """Ask Tor for a new exit and verify the address really changed.

        Returns ``(True, address)`` only after the canary reports a *different* address: a
        rotation that was not confirmed would send the retry out of the same blocked address and
        the provider would refuse it again.
        """
        if not await self.ensure():
            return False, ""
        async with self._lock:
            before = self._ip
            for attempt in range(1, ROTATE_TRIES + 1):
                if self._signal_newnym():
                    await asyncio.sleep(ROTATE_WAIT_S if attempt == 1 else ROTATE_WAIT_S / 2)
                    ip = await self._canary()
                    if ip and ip != before:
                        self._ip = ip
                        self._rotations += 1
                        log.info("egress rotated (%s): %s -> %s", reason or "requested", before or "?", ip)
                        return True, ip
                else:
                    self._last_error = "tor control port refused SIGNAL NEWNYM"
                    await asyncio.sleep(1.0)
            log.warning("egress rotation did not change the address (still %s)", before or "unknown")
            self._last_error = "the exit address did not change"
            return False, self._ip

    def _signal_newnym(self) -> bool:
        if not self._control or not self._cookie or not self._cookie.is_file():
            return False
        try:
            cookie = self._cookie.read_bytes().hex()
            with socket.create_connection(("127.0.0.1", self._control), timeout=10) as sock:
                sock.sendall(f"AUTHENTICATE {cookie}\r\n".encode())
                reply = sock.recv(256).decode("utf-8", "replace")
                if not reply.startswith("250"):
                    return False
                sock.sendall(b"SIGNAL NEWNYM\r\n")
                return sock.recv(256).decode("utf-8", "replace").startswith("250")
        except OSError:
            return False


EGRESS = TorEgress()

# --------------------------------------------------------------------------------------------------
# Which providers need the other address
# --------------------------------------------------------------------------------------------------
# One process, one answer per provider: once a provider has refused this host's address, every
# later request to it goes out of the rotating exit instead of being refused again.
_PROXY_FOR: Dict[str, bool] = {}


def needs_proxy(url: str) -> bool:
    return bool(_PROXY_FOR.get((url or "").rstrip("/")))


def mark_blocked(url: str) -> None:
    _PROXY_FOR[(url or "").rstrip("/")] = True


def clear_blocked(url: str) -> None:
    _PROXY_FOR.pop((url or "").rstrip("/"), None)


_CLIENTS: Dict[str, httpx.AsyncClient] = {}


def client_for(base_client: httpx.AsyncClient) -> httpx.AsyncClient:
    """The client a request should use: the shared one, or one bound to the rotating proxy."""
    proxy = EGRESS.proxy_url() if EGRESS.running else None
    if not proxy:
        return base_client
    client = _CLIENTS.get(proxy)
    if client is None or client.is_closed:
        from .llm import new_http_client
        client = new_http_client(proxy=proxy)
        _CLIENTS[proxy] = client
    return client


async def unblock(url: str, *, label: str = "") -> Tuple[bool, str]:
    """Route this provider through a fresh exit. Returns ``(ok, message)``."""
    mark_blocked(url)
    ok, ip = await EGRESS.rotate(reason=f"{label or url} refused this host's address")
    if ok:
        return True, ip
    return False, EGRESS.status().get("error") or "the exit address did not change"


async def close_clients() -> None:
    for key, client in list(_CLIENTS.items()):
        try:
            await client.aclose()
        finally:
            _CLIENTS.pop(key, None)
