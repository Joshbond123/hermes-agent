#!/usr/bin/env python3
"""Camoufox browser controller for the Blackthorn computer. Runs ON THE COMPUTER.

One JSON request in, one JSON result out. The request is base64-encoded JSON so
nothing the model writes can break the shell quoting.

Actions
-------
open          navigate (default) and return title/url/status/text/links
click         click a CSS selector or text locator, then summarise the page
type          fill a field (``selector`` + ``text``); ``submit`` presses Enter
scroll        scroll the viewport (``scroll_px``, negative scrolls up)
screenshot    save a PNG (``screenshot`` path, default under browser_screenshots/)
accessibility return a bounded accessibility snapshot of the page
tabs          list open tabs (``close_tab`` to close one)
download      click/await a download and save it under the workspace
close         shut the browser down (resources are freed on every exit anyway)

Robustness contract
-------------------
* restart-once on a crashed/closed browser;
* one retry for navigation timeouts with a looser wait condition;
* every action is bounded by ``timeout_ms``;
* the browser and its context are always closed;
* browser deps are rehydrated after a sandbox replacement (``_ensure_runtime``).

CAPTCHA: the controller *detects and reports* challenges (reCAPTCHA, hCaptcha,
Cloudflare Turnstile/interstitial, generic "verify you are human" pages) and can
pause for a human or for Camoufox's stealth profile. It never claims to have
solved a challenge it did not solve.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import pathlib
import re
import subprocess
import socket
import sys
import time
import urllib.parse

ALLOWED_SCHEMES = ("http://", "https://")
DEFAULT_STORAGE = "/tmp/blackthorn_browser/storage.json"
DEFAULT_SHOT_DIR = "browser_screenshots"
MAX_TEXT = 20000
# Every action an agent may issue against the live session.
ACTIONS = {"open", "click", "type", "press", "hover", "select", "scroll", "screenshot",
           "accessibility", "tabs", "new_tab", "switch_tab", "download", "upload", "eval",
           "wait_for", "text", "html", "cookies", "back", "forward", "reload", "status",
           "close", "shutdown"}

CAPTCHA_MARKERS = (
    ("recaptcha", "iframe[src*='recaptcha']"),
    ("hcaptcha", "iframe[src*='hcaptcha']"),
    ("turnstile", "iframe[src*='challenges.cloudflare.com']"),
    ("cloudflare", "#challenge-form, #cf-challenge-running, .cf-browser-verification"),
    ("generic", "form[action*='captcha' i], input[name*='captcha' i], #captcha"),
)
CAPTCHA_TEXT = ("verify you are human", "checking your browser", "are you a robot",
                "unusual traffic", "complete the security check", "just a moment")


def out(obj: dict) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


class RequestError(Exception):
    """A refused or impossible request.

    Raised instead of calling ``sys.exit`` so a long-lived browser session survives a
    single bad request ("click without a selector") instead of dying with it.
    """

    def __init__(self, kind: str, message: str) -> None:
        super().__init__(message)
        self.kind = kind


def bad(kind: str, message: str) -> None:
    raise RequestError(kind, message)


def _json_arg(raw: str) -> dict:
    """Decode a base64 JSON argv argument, tolerating raw JSON."""
    if not raw:
        return {}
    for decoder in (base64.b64decode, lambda s: s.encode()):
        try:
            value = json.loads(decoder(raw).decode("utf-8"))
            if isinstance(value, dict):
                return value
        except Exception:  # noqa: BLE001 - try the next decoding
            continue
    return {}


def load_request() -> dict:
    raw = sys.argv[1] if len(sys.argv) > 1 else ""
    try:
        req = json.loads(base64.b64decode(raw.encode()).decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        bad("bad_request", "request must be base64-encoded JSON")
    if not isinstance(req, dict):
        bad("bad_request", "request must be a JSON object")
    verify_request(req)
    return req


def verify_request(req: dict) -> dict:
    """Reject a request that cannot be honoured, before a browser is touched."""
    action = str(req.get("action") or "open").lower()
    if action not in ACTIONS:
        bad("bad_request", f"action must be one of {sorted(ACTIONS)}")
    url = str(req.get("url") or "")
    if url and not url.startswith(ALLOWED_SCHEMES):
        bad("bad_request", "url must start with http:// or https://")
    if action == "open" and not url:
        bad("bad_request", "open requires a url")
    if action == "download" and not url:
        bad("bad_request", "download requires a url")
    return req


# ------------------------------------------------------------------ runtime
def _disk_dir(preferred: str, minimum_gb: float = 2.0) -> str:
    """Pick a directory with room for a ~1.5 GB browser download.

    A sandbox's ``/tmp`` is frequently a small tmpfs; downloading the browser there
    fails with ``No space left on device`` halfway through the fetch. Any candidate
    that does not have room is skipped in favour of one that does.
    """
    import shutil
    candidates = [preferred, os.environ.get("BLACKTHORN_BROWSER_TMP", ""),
                  "/workspace/.cache", os.path.join(os.path.expanduser("~"), ".cache"), "/var/tmp", "/tmp"]
    best, best_free = "", -1.0
    for candidate in candidates:
        if not candidate:
            continue
        try:
            os.makedirs(candidate, exist_ok=True)
            free = shutil.disk_usage(candidate).free / (1024 ** 3)
        except OSError:
            continue
        if free >= minimum_gb:
            return candidate
        if free > best_free:
            best, best_free = candidate, free
    return best or "/tmp"


def _prepare_disk(notes: list) -> str:
    """Point pip/camoufox at disk-backed scratch space and return the cache root."""
    # An explicit override always wins (operators pin the cache to a mounted volume);
    # otherwise pick whichever candidate actually has room for the browser bundle.
    cache_root = os.environ.get("BLACKTHORN_BROWSER_CACHE", "") or _disk_dir("/workspace/.cache")
    tmp_root = os.environ.get("BLACKTHORN_BROWSER_TMP", "") or _disk_dir(cache_root)
    for target in (os.path.join(tmp_root, "tmp"), os.path.join(cache_root, "pip")):
        try:
            os.makedirs(target, exist_ok=True)
        except OSError:
            continue
    os.environ["TMPDIR"] = os.path.join(tmp_root, "tmp")
    os.environ["XDG_CACHE_HOME"] = cache_root
    os.environ.setdefault("PIP_NO_INPUT", "1")
    os.environ.setdefault("PIP_DISABLE_PIP_VERSION_CHECK", "1")
    notes.append(f"browser scratch at {os.environ['TMPDIR']} (cache {cache_root})")
    return cache_root


# Firefox needs these at load time. A bare microVM image ships almost none of them, and
# the failure without them is an opaque ``XPCOMGlueLoad error`` from inside the bundle.
LINUX_LIBS = (
    "libgtk-3-0t64", "libdbus-glib-1-2", "libxt6t64", "libasound2t64", "libx11-xcb1",
    "libxtst6", "libnss3", "libnspr4", "libgbm1", "libxrandr2", "libxcomposite1",
    "libxdamage1", "libxfixes3", "libatk1.0-0t64", "libatk-bridge2.0-0t64", "libcups2t64",
    "libpango-1.0-0", "libcairo2", "libatspi2.0-0t64", "libxkbcommon0", "libdrm2",
)


def _ensure_temp_roots(cache_root: str, notes: list) -> str:
    """Create (and prove usable) the temp root Playwright will use for this launch.

    Playwright creates its profile and artefact directories with ``mkdtemp`` inside ``TMPDIR``.
    After a sandbox replacement ``/workspace/.cache`` is rehydrated lazily, and if the launch
    wins that race the browser dies with::

        BrowserType.launch: ENOENT: no such file or directory,
        mkdtemp '/workspace/.cache/tmp/playwright-artifacts-...'

    which is exactly what the operator saw. Verified with a real mkdtemp, not just a mkdir, and
    it falls back to a directory that genuinely works rather than one that merely exists.
    """
    import tempfile
    candidates = [os.environ.get("BLACKTHORN_BROWSER_TMP") or "",
                  os.path.join(cache_root, "tmp"),
                  "/var/tmp", "/tmp"]
    for candidate in candidates:
        if not candidate:
            continue
        try:
            os.makedirs(candidate, exist_ok=True)
            with tempfile.TemporaryDirectory(prefix="bt-probe-", dir=candidate):
                pass
        except OSError:
            continue
        os.environ["TMPDIR"] = candidate
        os.environ["XDG_CACHE_HOME"] = cache_root
        if candidate != os.path.join(cache_root, "tmp"):
            notes.append(f"browser temp root fell back to {candidate}")
        return candidate
    raise RuntimeError("no writable temporary directory for the browser (tried the workspace cache, "
                       "/var/tmp and /tmp)")


def _browser_binary(cache_root: str) -> str:
    for root in (pathlib.Path(cache_root) / "camoufox",
                 pathlib.Path(os.path.expanduser("~/.cache/camoufox"))):
        if not root.exists():
            continue
        for hit in sorted(root.rglob("camoufox-bin")):
            return str(hit)
    return ""


def _libs_stamp(cache_root: str) -> pathlib.Path:
    return pathlib.Path(cache_root) / "camoufox" / ".blackthorn-libs-ok"


def _libs_verified(cache_root: str, binary: str) -> bool:
    """True when this bundle has already launched once, so the sweep can be skipped.

    Inspecting every ELF in the bundle costs a couple of seconds; a browse call must not pay
    that each time. A stamp is only written after a launch that actually worked, and it is
    deleted the moment a launch fails on libraries, so it can never hide a real breakage.
    """
    try:
        data = json.loads(_libs_stamp(cache_root).read_text() or "{}")
    except (OSError, ValueError):
        return False
    return bool(binary) and data.get("binary") == binary


def _mark_libs_verified(cache_root: str, binary: str) -> None:
    try:
        stamp = _libs_stamp(cache_root)
        stamp.parent.mkdir(parents=True, exist_ok=True)
        stamp.write_text(json.dumps({"binary": binary, "at": int(time.time())}))
    except OSError:
        pass


def _forget_libs_verified(cache_root: str) -> None:
    try:
        _libs_stamp(cache_root).unlink()
    except OSError:
        pass


def _bundle_lib_dir(binary: str) -> str:
    return str(pathlib.Path(binary).parent) if binary else ""


def _prefer_bundle_libraries(binary: str, notes: list) -> str:
    """Put the browser's own shared objects ahead of the system's.

    Firefox ships the NSS/NSPR/GTK-support libraries it was built against. Ubuntu's system NSS
    can be older (3.110 on the live computer) than the version the bundle needs (NSS_3.117), and
    the loader then resolves symbols against the system copy and refuses to start - which surfaces
    as "browser libraries still missing" even though every file is present, and cannot be fixed by
    installing more packages. The bundle's directory therefore goes first on the search path, once
    per process, before anything is launched.
    """
    directory = _bundle_lib_dir(binary)
    if not directory or not os.path.isdir(directory):
        return ""
    current = os.environ.get("LD_LIBRARY_PATH", "")
    parts = [p for p in current.split(":") if p]
    if parts[:1] == [directory]:
        return current
    os.environ["LD_LIBRARY_PATH"] = ":".join([directory] + [p for p in parts if p != directory])
    if notes is not None:
        notes.append("browser libraries are taken from the bundle before the system ones")
    return os.environ["LD_LIBRARY_PATH"]


def _elf_files(root: str, limit: int = 40) -> list:
    """The executables and shared objects inside the browser bundle."""
    out = []
    for path in pathlib.Path(root).rglob("*"):
        if len(out) >= limit:
            break
        try:
            if path.is_file() and path.stat().st_size > 4096 and os.access(path, os.X_OK):
                with path.open("rb") as fh:
                    if fh.read(4) == b"\x7fELF":
                        out.append(str(path))
        except OSError:
            continue
    return out


def _missing_libs(binary: str) -> list:
    """Shared objects the browser needs but cannot resolve.

    Checking only ``camoufox-bin`` misses the libraries its child processes and plugins
    (libnss3, libnspr4, GTK, ALSA) load when the browser actually starts, which is why a
    "launch failed" could survive an install that reported success. Every ELF in the bundle
    is inspected instead, plus the system library set Firefox requires.
    """
    if not binary:
        return []
    targets = [binary]
    root = str(pathlib.Path(binary).parent)
    targets.extend(t for t in _elf_files(root) if t != binary)
    missing = []
    for target in targets:
        try:
            proc = _run(["ldd", target], 60)
        except (OSError, subprocess.SubprocessError):
            continue
        for line in (proc.stdout or "").splitlines():
            if "not found" in line:
                name = line.split("=>")[0].strip()
                if name and name not in missing:
                    missing.append(name)
    # A library the bundle ships is never "missing" from the system's point of view; it is a
    # resolution-order problem, fixed by _prefer_bundle_libraries. Only the rest needs apt.
    bundle = _bundle_lib_dir(binary)
    return [name for name in missing
            if not (bundle and os.path.exists(os.path.join(bundle, name)))]


def _install_linux_libs(binary: str) -> tuple:
    """Install the Firefox shared-library set. Returns (ok, detail)."""
    _run(["apt-get", "update", "-qq"], 600, env={"DEBIAN_FRONTEND": "noninteractive"})
    proc = _run(["apt-get", "install", "-y", "-qq", *LINUX_LIBS], 900,
                env={"DEBIAN_FRONTEND": "noninteractive"})
    remaining = _missing_libs(binary)
    if remaining:
        return False, "browser libraries still missing: " + ", ".join(remaining[:6]) + \
                      " (" + (proc.stderr or "")[-160:] + ")"
    return True, "restored the Firefox system libraries"


def _is_bundle_damage(exc: Exception) -> bool:
    """A half-extracted or self-repairing browser install, not a page or script error.

    Camoufox's launcher re-extracts its bundle when it believes the install is
    incomplete, which can collide with an existing directory (``OSError [Errno 39]
    Directory not empty .../fonts``) and then fails *every* later call. The only
    correct recovery is to discard the bundle and fetch it again once.
    """
    text = f"{type(exc).__name__}: {exc}".lower()
    return any(marker in text for marker in (
        "camoufoxnotinstalled", "directory not empty", "errno 39", "no space left",
        "corrupted", "checksum", "not installed", "please run `camoufox fetch`",
        "xpcomglueload",
    ))


def _repair_bundle(cache_root: str) -> bool:
    """Delete a damaged bundle and download it once more. Returns True on success."""
    import shutil as _shutil
    browsers = pathlib.Path(cache_root) / "camoufox" / "browsers"
    for target in (browsers, pathlib.Path(os.path.expanduser("~/.cache/camoufox/browsers"))):
        try:
            if target.exists():
                _shutil.rmtree(target, ignore_errors=True)
        except OSError:
            pass
    try:
        proc = _run([sys.executable, "-m", "camoufox", "fetch"], 1800,
                    env={**_layer_proxy_env(), "XDG_CACHE_HOME": cache_root})
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0 and _browser_present(cache_root)


def _warm_browser(cache_root: str, notes: list) -> None:
    """Complete the expensive one-time browser start-up *before* a user action needs it.

    The first launch of a fresh bundle installs the fingerprint model and extracts the
    bundled addons, which can take minutes on a small microVM. Paying that inside the
    first ``open`` makes a normal tool call look like a timeout, so a stamped warm-up is
    done here: launch, load a blank page, close. A warm bundle costs one cheap launch.
    """
    import importlib.util
    stamp = pathlib.Path(cache_root) / "camoufox" / ".blackthorn-warm"
    if stamp.exists():
        return
    if importlib.util.find_spec("camoufox") is None:
        return
    try:
        from camoufox.sync_api import Camoufox
    except Exception as exc:  # a broken import surfaces at launch with a real message
        notes.append(f"browser warm-up skipped: {type(exc).__name__}")
        return
    for attempt in (1, 2):
        try:
            with Camoufox(headless=True, humanize=False) as browser:
                context = browser.new_context()
                page = context.new_page()
                page.goto("about:blank")
                context.close()
            break
        except Exception as exc:  # noqa: BLE001
            if attempt == 1 and _is_bundle_damage(exc):
                notes.append(f"damaged browser bundle detected ({type(exc).__name__}); refetching once")
                if _repair_bundle(cache_root):
                    notes.append("browser bundle refetched")
                    continue
            notes.append(f"browser warm-up failed: {type(exc).__name__}: {str(exc)[:120]}")
            return
    try:
        stamp.parent.mkdir(parents=True, exist_ok=True)
        stamp.write_text(str(int(time.time())))
        notes.append("browser warmed once for this sandbox")
    except OSError:
        pass


def _browser_present(cache_root: str) -> bool:
    roots = [pathlib.Path(cache_root) / "camoufox",
             pathlib.Path(os.path.expanduser("~/.cache/camoufox"))]
    for root in roots:
        if root.exists() and any(root.rglob("camoufox-bin")):
            return True
    return False


def _port_open(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), 0.4):
            return True
    except OSError:
        return False


# The privacy layer's local endpoints: a Tor SOCKS port, and HTTP proxies in front of the same
# Tor circuit (8118) or the tunnel (25345). Ports only say "something listens"; a canary decides
# whether that something can actually resolve and reach.
SOCKS_PORT = 9050
HTTP_PROXY_PORTS = (8118, 8119, 25345)
TOR_CONTROL_PORT = 9051
TOR_COOKIE_FILES = ("/workspace/privacy/tor-cookie",
                    os.path.expanduser("~/.config/tor/control_auth_cookie"),
                    "/run/tor/control.authcookie")
MAX_EXITS = 3                 # the exit, a fresh circuit on the other proxy, then no proxy
DIRECT_FALLBACK_ENV = "BROWSE_NO_DIRECT_FALLBACK"
PROBE_HOST = ("example.com", 443)
SOCKS_BOOTSTRAP_WAIT_S = 15.0
BROWSER_ENV_DROP = ("LD_PRELOAD", "LD_AUDIT")
BROWSER_PROXY_ENV = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
                     "http_proxy", "https_proxy", "all_proxy", "no_proxy")
# On a machine with the privacy layer these exist from the first apply on. There, "no proxy answers" means
# the layer is starting or being repaired: the browser waits for it and never goes out without it.
LAYER_FILES = ("/workspace/privacy/proxy.env", "/workspace/privacy/status.json")
LAYER_WAIT_S = 45.0
# Where the agent's own installs live; only /workspace survives a restart of the computer.
PERSISTENT_PYTHON = "/workspace/.local"
# The version the agent is known to work with. From 0.5.10 on the name only wraps a renamed package that
# keeps its browser somewhere else: an unpinned install fetched 2.5 GB and then reported a failed download.
CAMOUFOX_PACKAGE = "camoufox==0.5.9"
CAMOUFOX_RENAMED_FROM = (0, 5, 10)
DNS_MARKERS = ("unknown_host", "unknown host", "err_name_not_resolved", "name not resolved",
               "name or service not known", "nodename nor servname",
               "ns_error_unknown_proxy_host", "ns_error_proxy_connection_refused")


class PrivacyLayerDown(RuntimeError):
    """The privacy layer belongs on this machine and none of its proxies carries a request."""


class NoSuchHost(RuntimeError):
    """The name does not exist, which is an answer about the address, not a network failure."""


def _layer_expected() -> bool:
    return any(os.path.exists(path) for path in LAYER_FILES)


def _name_is_unknown(host: str) -> bool:
    """Does the machine's resolver say, twice, that there is no such name?

    A proxy that cannot find a host just closes the connection, so the browser reports a network
    reset for a mistyped address. The resolver knows the difference; anything short of a clear "no
    such name" (a timeout, a server failure) is not taken as one.
    """
    if not _layer_expected() or not host or host.endswith(".onion") or re.fullmatch(r"[0-9.]+|.*:.*", host):
        return False
    for _ in range(2):
        try:
            socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
            return False
        except socket.gaierror as exc:
            if exc.errno not in (socket.EAI_NONAME, getattr(socket, "EAI_NODATA", socket.EAI_NONAME)):
                return False
        except (OSError, UnicodeError):
            return False
    return True


def _download_proxy() -> str:
    """HTTP proxy for bulk downloads, preferring the VPN over Tor.

    The browser bundle is a public build artifact, not browsing, and 200 MB through a Tor circuit
    is slow enough that the fetch times out. The VPN's own HTTP proxy is still inside the tunnel,
    so the kill switch stays satisfied; Tor remains the path for anything the browser loads.
    """
    for port in (25345, 8118):
        if _port_open(port):
            return f"http://127.0.0.1:{port}"
    return ""


def _socks_canary(port: int = SOCKS_PORT, timeout: float = 4.0) -> bool:
    """Can this SOCKS proxy resolve a name and connect, the way the browser will ask it to?

    Tor binds its SOCKS port seconds before a circuit exists, and a port that accepts a TCP
    connection is not a proxy that works: the first navigation then fails with "unknown host" in
    under a second while every name in the shell still resolves. Asking the proxy to reach a
    host *by name* is the only check that separates "Tor is up" from "Tor is up and can work".
    """
    host, target = PROBE_HOST
    name = host.encode("idna")
    try:
        with socket.create_connection(("127.0.0.1", port), timeout) as sock:
            sock.settimeout(timeout)
            sock.sendall(b"\x05\x01\x00")            # one offered method: no authentication
            if sock.recv(2) != b"\x05\x00":
                return False
            sock.sendall(b"\x05\x01\x00\x03" + bytes([len(name)]) + name
                         + target.to_bytes(2, "big"))
            reply = sock.recv(4)
    except OSError:
        return False
    return len(reply) == 4 and reply[0] == 5 and reply[1] == 0


def _http_canary(port: int, timeout: float = 4.0, attempts: int = 2) -> bool:
    """Can this HTTP proxy open a tunnel to a host *by name*? That is all the browser asks of it.

    A proxy answer is checked, not assumed: a port that accepts a connection and then refuses
    every tunnel passes a port check and fails every page. One retry is allowed because a proxy
    that is still starting a circuit can refuse the first request and serve the next.
    """
    host, target = PROBE_HOST
    request = (f"CONNECT {host}:{target} HTTP/1.1\r\nHost: {host}:{target}\r\n\r\n").encode()
    for _ in range(max(1, attempts)):
        try:
            with socket.create_connection(("127.0.0.1", port), timeout) as sock:
                sock.settimeout(timeout)
                sock.sendall(request)
                status = sock.recv(64)
        except OSError:
            status = b""
        if status.startswith(b"HTTP/1.") and b" 200" in status[:32]:
            return True
        time.sleep(0.5)
    return False


def _browse_proxy(notes: list | None = None, prefer: str | None = None) -> dict:
    """Playwright proxy for the browser: the Tor HTTP front when it works, else Tor's SOCKS.

    Playwright ignores proxy environment variables, so without this the browser dials the internet
    directly and the kill switch drops every connection — the page simply never loads.

    Which one, and why this order: with a SOCKS proxy the browser hands the *hostname* to the
    proxy and turns the proxy's answer into its own DNS result, so a circuit whose exit cannot
    resolve a name surfaces as "NS_ERROR_UNKNOWN_HOST" in under a second while curl, dig and
    getent on the same computer resolve and reach it. The HTTP proxy in front of the same Tor
    circuit resolves names itself and opens the tunnel by name, which is the path that keeps
    working; it is verified with a CONNECT before it is handed over. SOCKS is still used when no
    HTTP proxy answers, after its own canary. ``prefer`` puts one family first, which is how a
    resolution failure is retried on the other exit instead of being replayed.
    """
    # An operator (or a diagnosis) can pin the exit: BROWSE_PROXY=http, =socks, or =off.
    override = (os.environ.get("BROWSE_PROXY") or "").strip().lower()
    if prefer == "off":
        override = "off"          # the last rung of the exit ladder: no proxy at all
    if override in ("off", "direct", "none"):
        if notes is not None:
            notes.append("the browser is going out directly: its proxy was disabled by configuration")
        return {}
    if override in ("http", "socks"):
        order = [override]
    else:
        order = ["socks", "http"] if prefer == "socks" else ["http", "socks"]
    http_ports = [port for port in HTTP_PROXY_PORTS if _port_open(port)]
    socks_ready = _port_open(SOCKS_PORT)

    def http_choice(first: bool) -> dict | None:
        for port in http_ports:
            if _http_canary(port):
                if notes is not None and (first or prefer == "http"):
                    notes.append(f"browser proxy is the HTTP proxy on 127.0.0.1:{port}, "
                                 "which resolves names itself")
                return {"server": f"http://127.0.0.1:{port}"}
            if notes is not None and first:
                notes.append(f"the HTTP proxy on 127.0.0.1:{port} is listening but would not open "
                             "a test tunnel")
        return None

    def socks_choice() -> dict | None:
        return {"server": f"socks5://127.0.0.1:{SOCKS_PORT}"} if socks_ready and \
            _socks_canary(SOCKS_PORT) else None

    for family in order:
        if family == "http":
            picked = http_choice(True)
        else:
            picked = socks_choice()
            if picked is None and socks_ready and notes is not None:
                notes.append("the Tor SOCKS port is open but cannot resolve a test host")
        if picked:
            return picked
    expected = _layer_expected()
    if not (http_ports or socks_ready or expected):
        return {}                     # no privacy layer here: nothing to wait for
    # Nothing answered yet: give the privacy layer its bootstrap window.
    deadline = time.monotonic() + (LAYER_WAIT_S if expected else SOCKS_BOOTSTRAP_WAIT_S)
    while time.monotonic() < deadline:
        time.sleep(2.0)
        http_ports = [port for port in HTTP_PROXY_PORTS if _port_open(port)]
        socks_ready = _port_open(SOCKS_PORT)
        for family in order:
            picked = http_choice(False) if family == "http" else socks_choice()
            if picked:
                return picked
    if expected:
        raise PrivacyLayerDown("the privacy layer is starting or being repaired and none of its proxies "
                               f"carries a request after {LAYER_WAIT_S:.0f}s; nothing was sent without it. "
                               "Try again in a minute. " + _layer_report())
    if notes is not None:
        notes.append("no local proxy could open a test connection; the browser is going out directly")
    return {}


def _tor_command(*commands: str, timeout: float = 4.0) -> list[bytes] | None:
    """Authenticate to Tor's control port and run commands; None when that is not possible.

    The cookie is the privacy layer's own auth file. Without a readable one this reports
    "cannot ask Tor" rather than pretending the answer was no.
    """
    cookie_path = os.environ.get("TOR_COOKIE_FILE", "")
    candidates = [cookie_path] if cookie_path else list(TOR_COOKIE_FILES)
    cookie = None
    for path in candidates:
        try:
            cookie = pathlib.Path(path).read_bytes()
            break
        except OSError:
            continue
    if not cookie:
        return None
    try:
        with socket.create_connection(("127.0.0.1", TOR_CONTROL_PORT), timeout) as sock:
            sock.settimeout(timeout)

            def send(text: str) -> bytes:
                sock.sendall((text + "\r\n").encode())
                return sock.recv(256)

            if not send(f"AUTHENTICATE {cookie.hex()}").startswith(b"250"):
                return None
            return [send(command) for command in commands]
    except OSError:
        return None


def _rotate_tor_exit() -> bool:
    """Ask Tor for fresh circuits, so a site that blocks this exit is not the last word.

    A Tor exit that a site refuses is indistinguishable, from inside the browser, from a site
    that is down: the page arrives as a bot challenge or an empty 403, and a proxy that cannot
    reach the site answers with the same error as a broken resolver. Replacing the circuit lets
    the same request leave through a different exit.
    """
    replies = _tor_command("SIGNAL NEWNYM")
    return bool(replies) and replies[0].startswith(b"250")


def _layer_report() -> str:
    """What the privacy layer could and could not do at the moment a page failed.

    "Unknown host" on a computer whose privacy layer is between it and the network says more
    about the layer than about the name, so the failure carries the state that explains it.
    """
    parts = []
    for port in (SOCKS_PORT, *HTTP_PROXY_PORTS):
        if not _port_open(port):
            parts.append(f"{port} closed")
        elif port == SOCKS_PORT:
            parts.append(f"tor socks {port} " + ("resolves" if _socks_canary(port) else "cannot resolve"))
        else:
            parts.append(f"http proxy {port} " + ("tunnels" if _http_canary(port) else "refused a tunnel"))
    replies = _tor_command("GETINFO status/circuit-established")
    if replies and replies[0].startswith(b"250"):
        text = replies[0].decode("utf-8", "replace")
        parts.append("tor circuits " + ("established" if "=1" in text else "not established"))
    return "privacy layer at failure: " + "; ".join(parts)


def _direct_fallback_allowed() -> bool:
    """Whether a page the privacy layer cannot carry may be fetched without it.

    Going out directly exposes the computer's own address, so the step is always recorded in
    the notes and the result says which exit produced the page; ``BROWSE_NO_DIRECT_FALLBACK=1``
    turns it off for anyone who would rather have a failure than a leak. On a machine that has the
    privacy layer it is never taken: the kernel drops such a connection, so the step only replaced
    the site's own answer with an "unknown host" that was not true.
    """
    if _layer_expected():
        return False
    return (os.environ.get(DIRECT_FALLBACK_ENV) or "").strip().lower() not in ("1", "true", "yes", "on")


def _browser_env() -> dict:
    """Environment for the browser process: no preload hooks, no proxy variables.

    A preloaded proxy shim (proxychains and friends) intercepts connect() but not the browser's
    own resolver, which is how a browser reports "unknown host" while curl in the same shell
    succeeds; inherited proxy variables add a second hop on top of the one Playwright configures.
    Both are removed so the browser resolves and connects exactly as the launch options say.
    """
    drop = set(BROWSER_ENV_DROP) | set(BROWSER_PROXY_ENV)
    return {key: value for key, value in os.environ.items() if key not in drop}


def _browser_prefs(proxy: dict) -> dict:
    """Preferences that keep name resolution on the machine the browser runs on.

    ``network.trr.mode=5`` turns DNS-over-HTTPS off: a DoH endpoint is an ordinary outbound
    connection, the kill switch drops it, and Firefox turns that into an immediate unknown-host
    error. ``network.proxy.socks_remote_dns=false`` makes the browser use the resolver that the
    rest of the computer already proves works, instead of asking a SOCKS proxy to resolve names.
    """
    prefs = {"network.trr.mode": 5, "network.dns.disablePrefetch": True,
             "network.proxy.socks_remote_dns": False}
    if str(proxy.get("server", "")).startswith("socks"):
        prefs["network.proxy.socks_version"] = 5
    return prefs


def _layer_proxy_env() -> dict:
    """Proxy variables from the privacy layer, for the bootstrap's own downloads.

    ``pip`` reads ``/etc/pip.conf`` but ``camoufox fetch`` uses urllib, which reads only the
    environment. Without this, the bundle download is blocked by the kill switch and the browser
    reports a launch failure instead of installing itself.
    """
    env = {}
    for path in ("/workspace/privacy/proxy.env", os.path.expanduser("~/.config/blackthorn/proxy.env")):
        try:
            text = pathlib.Path(path).read_text()
        except OSError:
            continue
        for line in text.splitlines():
            line = line.strip()
            if not line.startswith("export "):
                continue
            key, _, value = line[7:].partition("=")
            if key:
                env[key.strip()] = value.strip()
        if env:
            break
    fast = _download_proxy()
    if fast:
        for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
            env[key] = fast
    return env


def _run(cmd: list, timeout: int, env: dict | None = None):
    """Run a bootstrap command, capturing output (tests replace this hook)."""
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                          env={**os.environ, **(env or {})})


BROWSER_FAILED_MARKER = os.environ.get("BLACKTHORN_BROWSER_FAILED") or "/workspace/.blackthorn/browser_failed.json"
BROWSER_MIN_FREE_GB = float(os.environ.get("BLACKTHORN_BROWSER_MIN_FREE_GB") or 1.5)
BROWSER_RETRY_AFTER_S = int(os.environ.get("BLACKTHORN_BROWSER_RETRY_AFTER_S") or 1800)


def _cooldown(notes: list) -> None:
    """Refuse a repeated install inside the retry window instead of hammering a full disk.

    A failed fetch used to be retried by every attach and every browse call. On a small sandbox
    that is how a failed download turned into a machine with no free space, which the provider
    then reports as a dead sandbox. The reason is remembered and reported until the window expires.
    """
    try:
        data = json.loads(pathlib.Path(BROWSER_FAILED_MARKER).read_text())
    except (OSError, ValueError):
        return
    age = time.time() - float(data.get("at") or 0)
    if 0 <= age < BROWSER_RETRY_AFTER_S:
        raise RuntimeError(f"{data.get('reason') or 'the browser install failed'} "
                           f"(retrying automatically in {int((BROWSER_RETRY_AFTER_S - age) / 60)} min)")


def _record_failure(reason: str) -> None:
    try:
        target = pathlib.Path(BROWSER_FAILED_MARKER)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps({"at": int(time.time()), "reason": reason[:400]}), encoding="utf-8")
    except OSError:
        pass


def _clear_failure() -> None:
    try:
        pathlib.Path(BROWSER_FAILED_MARKER).unlink()
    except OSError:
        pass


def _free_gb(path: str) -> float:
    import shutil
    try:
        return shutil.disk_usage(path).free / (1024 ** 3)
    except OSError:
        return 0.0


def _reclaim_space(cache_root: str, notes: list) -> float:
    """Drop rebuildable junk before a download that needs room. Returns the free GB afterwards."""
    import shutil as _sh
    targets = [os.path.join(cache_root, "pip"), os.path.expanduser("~/.cache/pip"),
               "/root/.cache/pip", "/tmp/bt_browser_bundle.b64", "/tmp/bt_browser_bundle.tar.zst",
               "/tmp/bt_warm.out", "/var/cache/apt/archives"]
    freed = 0.0
    before = _free_gb(cache_root)
    for target in targets:
        try:
            if os.path.isdir(target):
                _sh.rmtree(target, ignore_errors=True)
            elif os.path.exists(target):
                os.unlink(target)
        except OSError:
            continue
    after = _free_gb(cache_root)
    freed = max(0.0, after - before)
    if freed > 0.05:
        notes.append(f"reclaimed {freed:.1f} GB of rebuildable cache before the browser download")
    return after


def _ensure_space(cache_root: str, notes: list) -> None:
    free = _free_gb(cache_root)
    if free >= BROWSER_MIN_FREE_GB:
        return
    free = _reclaim_space(cache_root, notes)
    if free >= BROWSER_MIN_FREE_GB:
        return
    raise RuntimeError(
        f"not enough free disk for the browser: {free:.1f} GB at {cache_root}, "
        f"{BROWSER_MIN_FREE_GB:.1f} GB needed. Nothing was downloaded, so the machine is intact; "
        f"free space on /workspace and the browser will install on the next call.")


def _discard_partial(cache_root: str) -> None:
    """A failed fetch leaves a half-extracted tree that every later launch trips over."""
    import shutil as _sh
    for target in (pathlib.Path(cache_root) / "camoufox" / "browsers",
                   pathlib.Path(os.path.expanduser("~/.cache/camoufox/browsers")),
                   pathlib.Path(cache_root) / "camoufox" / ".blackthorn-warm"):
        try:
            if target.is_dir():
                _sh.rmtree(target, ignore_errors=True)
            elif target.exists():
                target.unlink()
        except OSError:
            continue


def _use_persistent_python() -> None:
    """Look for packages, and install them, where the agent's own installs live.

    The warm-up starts without the agent's environment. It found no browser package, installed a
    second copy in the home directory, which a restart of the computer wipes, and did so every time.
    """
    if os.environ.get("PYTHONUSERBASE") or not os.path.isdir(os.path.dirname(PERSISTENT_PYTHON)):
        return
    os.environ["PYTHONUSERBASE"] = PERSISTENT_PYTHON
    os.environ.setdefault("PIP_USER", "1")
    _see_new_packages()


def _see_new_packages() -> None:
    """Make packages installed after this process started importable.

    Python adds the user directory to its path only when the directory exists at start. On a new
    computer it does not, so the first start installed the browser and then failed to import it.
    """
    import importlib
    import site
    site.USER_BASE = site.USER_SITE = None              # computed once per process, from the old value
    path = site.getusersitepackages()
    if os.path.isdir(path) and path not in sys.path:
        site.addsitedir(path)
    importlib.invalidate_caches()


def _ensure_runtime(notes: list) -> None:
    """Rehydrate rebuildable browser dependencies after a sandbox replacement.

    Steps run only when something is actually missing, and each failure is recorded
    rather than silently swallowed: a missing GTK runtime surfaces as a dependency
    error from the browser launch, not as a mysterious crash.
    """
    import importlib.util
    if os.environ.get("BLACKTHORN_BROWSER_NO_BOOTSTRAP") == "1":
        notes.append("runtime bootstrap skipped by configuration")
        return
    cache_root = _prepare_disk(notes)
    _use_persistent_python()
    no_package = importlib.util.find_spec("camoufox") is None or _is_renamed_wrapper(_camoufox_version())
    if no_package or not _browser_present(cache_root):
        # Only an install is worth holding back. This used to come first, so one failed attempt kept a
        # browser that was already complete from starting for half an hour.
        _cooldown(notes)
    if no_package:
        proc = _run([sys.executable, "-m", "pip", "install", "--no-input",
                     "--disable-pip-version-check", CAMOUFOX_PACKAGE], 900, env=_layer_proxy_env())
        if proc.returncode != 0:
            _record_failure("camoufox package could not be installed")
            raise RuntimeError("camoufox package could not be installed: " + (proc.stderr or "")[-200:])
        _see_new_packages()
        if importlib.util.find_spec("camoufox") is None:
            _record_failure("camoufox was installed but cannot be imported")
            raise RuntimeError("camoufox was installed but cannot be imported by " + sys.executable)
        notes.append("restored Camoufox Python package")
    if not _browser_present(cache_root):
        # Room first: a download that fills the disk takes the whole machine with it, and the
        # sandbox that runs out of space is reported by the provider as a failed sandbox.
        _ensure_space(cache_root, notes)
        proc = _run([sys.executable, "-m", "camoufox", "fetch"], 1800,
                    env={**_layer_proxy_env(), "XDG_CACHE_HOME": cache_root})
        if proc.returncode != 0 or not _browser_present(cache_root):
            _discard_partial(cache_root)
            reason = "camoufox browser download failed"
            _record_failure(reason)
            raise RuntimeError(reason + ": " + ((proc.stderr or proc.stdout or "")[-300:]))
        notes.append("downloaded Camoufox browser after replacement")
    _clear_failure()
    # Libraries and temp roots are made good *before* anything is launched. The old order warmed
    # the browser first, so on a fresh VM the first launch failed on missing GTK/NSS libraries,
    # the failure was recorded as a note, and the tool call then failed with a bare
    # "BrowserType.launch: Failed to launch the browser process".
    _ensure_temp_roots(cache_root, notes)
    if sys.platform.startswith("linux"):
        binary = _browser_binary(cache_root)
        _prefer_bundle_libraries(binary, notes)
        missing = [] if _libs_verified(cache_root, binary) else _missing_libs(binary)
        if missing:
            ok, detail = _install_linux_libs(binary)
            notes.append(detail)
            if not ok:
                raise RuntimeError("Camoufox cannot start: " + detail)
            _ensure_temp_roots(cache_root, notes)
    _warm_browser(cache_root, notes)


# Backwards-compatible name used by older callers/tests.
_ensure_browser_runtime = _ensure_runtime


def _is_timeout(exc: Exception) -> bool:
    return type(exc).__name__ == "TimeoutError" or "timeout" in str(exc)[:300].lower()


def _is_crash(exc: Exception) -> bool:
    text = str(exc)[:400].lower()
    return ("target closed" in text or "browser has been closed" in text or "crashed" in text
            or "connection closed" in text or "browser closed" in text)


def _failure_kind(exc: Exception) -> str:
    """The word a caller acts on. The order matters: the first match is the most specific."""
    if isinstance(exc, PrivacyLayerDown) or "proxy_connection_refused" in str(exc).lower():
        return "privacy_layer"            # its proxy went away under a running browser
    if isinstance(exc, NoSuchHost):
        return "no_such_host"
    if _is_timeout(exc):
        return "timeout"
    if _is_crash(exc):
        return "browser_crashed"
    if _is_dns_error(exc):
        return "dns"
    if _is_bundle_damage(exc) or isinstance(exc, (ImportError, FileNotFoundError)):
        return "dependency"
    return "browser_error"


def _is_dns_error(exc: Exception) -> bool:
    """A name-resolution failure: retrying it against the same browser cannot work.

    Firefox keeps the negative answer for the life of the process, and a proxy that could not
    resolve a name will fail the same way again, so the session has to be rebuilt — and rebuilt
    on a path that resolves names itself.
    """
    text = str(exc)[:400].lower()
    return any(marker in text for marker in DNS_MARKERS)


def _host_of(url: str) -> str:
    try:
        return (urllib.parse.urlsplit(str(url or "")).hostname or "").lower()
    except ValueError:
        return ""


def _same_site(current: str, target: str) -> bool:
    """Is the document on screen the one that was asked for? A stale page is not an answer."""
    here, there = _host_of(current), _host_of(target)
    if not here or not there:
        return False
    return here == there or here.endswith("." + there) or there.endswith("." + here)


def _host_hint(req: dict) -> str:
    """The host a note is about, so a failure says which name could not be resolved."""
    url = str(req.get("url") or "")
    if not url:
        return "page"
    try:
        host = urllib.parse.urlsplit(url).hostname or ""
    except ValueError:
        host = ""
    return host or url[:60]


def _navigate(page, url: str, timeout_ms: int, notes: list):
    try:
        return page.goto(url, wait_until="load", timeout=timeout_ms)
    except Exception as exc:
        if _name_is_unknown(_host_of(url)):
            raise NoSuchHost(f"{_host_of(url)} does not exist: the resolver has no such name. "
                             "Check the spelling, or search for the right address.") from exc
        if not _is_timeout(exc):
            raise
        notes.append("navigation timed out at load; retried once at domcontentloaded")
        return page.goto(url, wait_until="domcontentloaded", timeout=min(60000, timeout_ms * 2))


# ------------------------------------------------------------------ page helpers
def _text(page, limit: int) -> str:
    try:
        value = page.evaluate("() => (document.body ? document.body.innerText : '')") or ""
    except Exception:
        value = ""
    return str(value)[:limit]


def _links(page, limit: int = 40) -> list:
    try:
        return page.evaluate(
            "(limit) => Array.from(document.querySelectorAll('a[href]')).slice(0, limit)"
            ".map(a => ({text: (a.innerText || '').trim().slice(0, 80), href: a.href}))", limit)
    except Exception:
        return []


def _detect_challenge(page) -> dict:
    """Report a bot challenge; never claim to have solved one."""
    found = []
    for name, selector in CAPTCHA_MARKERS:
        try:
            if page.query_selector(selector) is not None:
                found.append(name)
        except Exception:
            continue
    text = _text(page, 4000).lower()
    hint = next((phrase for phrase in CAPTCHA_TEXT if phrase in text), "")
    if not found and not hint:
        return {}
    return {"present": True, "kinds": found or ["textual"], "hint": hint,
            "note": "A bot challenge is present. Do not claim it was solved; the stealth profile may pass "
                    "automatically, otherwise a human or an external solving service is required."}


BLOCK_MARKERS = ("attention required", "you have been blocked", "cf-error", "cf-error-details",
                 "checking your browser", "just a moment", "verify you are human", "access denied",
                 "sorry, you have been blocked")


def _blocked_response(result: dict) -> bool:
    """Did the site answer with a wall instead of a page?

    A Cloudflare interstitial is not always a captcha widget: "Attention Required! | Cloudflare"
    with HTTP 403 is a plain block page, and treating it as a successful browse hid the fact that
    the site had refused the exit. Both shapes count, so the exit ladder can try another way.
    """
    if result.get("captcha"):
        return True
    text = str(result.get("text") or "").lower()[:4000]
    if any(marker in text for marker in BLOCK_MARKERS):
        return True
    return result.get("status") in (403, 429, 503) and "cloudflare" in text


def _locator(page, selector: str):
    return page.locator(selector).first


def _accessibility_tree(context, page, depth: int) -> tuple:
    """Bounded accessibility tree, with fallbacks for Playwright builds that dropped ``page.accessibility``."""
    try:
        if getattr(page, "accessibility", None) is not None:
            return _trim_tree(page.accessibility.snapshot() or {}, depth=depth), "playwright"
    except Exception:
        pass
    try:
        aria = page.locator("body").aria_snapshot(timeout=5000)
        if aria:
            return {"role": "document", "aria": str(aria)[:8000]}, "aria"
    except Exception:
        pass
    try:
        flat = page.evaluate(
            "(depth) => { const out = []; const walk = (el, d) => { if (!el || d > depth) return;"
            " const role = el.getAttribute && (el.getAttribute('role') || el.tagName.toLowerCase());"
            " const name = (el.getAttribute && (el.getAttribute('aria-label') || el.getAttribute('name') || ''))"
            " || (el.innerText ? String(el.innerText).trim().slice(0, 80) : '');"
            " if (role) out.push({role: role, name: name.slice(0, 80), depth: d});"
            " if (el.children) Array.from(el.children).slice(0, 30).forEach(c => walk(c, d + 1)); };"
            " walk(document.body, 0); return out.slice(0, 200); }", depth)
        return {"role": "document", "nodes": flat or []}, "dom"
    except Exception:
        return {}, "unavailable"


def _snapshot(page, req: dict, notes: list, started: float, status=None) -> dict:
    limit = max(500, min(MAX_TEXT, int(req.get("max_chars") or 6000)))
    text = _text(page, limit)
    result = {"ok": True, "action": str(req.get("action") or "open"), "title": page.title(),
              "final_url": page.url, "status": status, "text": text,
              "text_truncated": len(text) >= limit, "links": _links(page), "notes": notes,
              "elapsed_s": round(time.monotonic() - started, 2)}
    challenge = _detect_challenge(page)
    if challenge:
        result["captcha"] = challenge
    return result


def _save_screenshot(page, req: dict, result: dict) -> None:
    target = str(req.get("screenshot") or "")
    if not target:
        os.makedirs(DEFAULT_SHOT_DIR, exist_ok=True)
        target = f"{DEFAULT_SHOT_DIR}/shot-{time.time_ns()}.png"
    parent = os.path.dirname(target)
    if parent:
        os.makedirs(parent, exist_ok=True)
    page.screenshot(path=target, full_page=bool(req.get("full_page")))
    result["screenshot"] = target


# ------------------------------------------------------------------ session
LAUNCH_HINTS = {
    "temp": ("mkdtemp", "enoent", "no such file or directory"),
    "libs": ("error while loading shared libraries", "xpcomglueload", "cannot open shared object",
             "libgtk", "libnss", "libnspr", "failed to launch the browser process",
             "version `nss_", "version `nspr_", "version not found"),
    "bundle": ("camoufoxnotinstalled", "directory not empty", "errno 39", "corrupted", "checksum",
               "not installed", "please run `camoufox fetch`"),
}


def _classify_launch_error(exc: Exception) -> str:
    text = f"{type(exc).__name__}: {exc}".lower()
    for kind in ("bundle", "temp", "libs"):
        if any(marker in text for marker in LAUNCH_HINTS[kind]):
            return kind
    return "other"


def _launch(cache_root: str, options: dict, notes: list):
    """Open the browser, repairing the one thing that failed and retrying exactly once.

    A launch failure used to end the tool call with the raw Playwright exception. Each of the
    three observed causes has one correct, cheap repair; anything else is reported as-is.
    """
    from camoufox.sync_api import Camoufox
    # The layer exports HTTP(S)/ALL proxy variables for command-line tools. The browser is given
    # its proxy explicitly below, and inheriting both made Firefox chain privoxy behind the SOCKS
    # proxy: two Tor circuits per request, which stalls page loads until the tool times out.
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
                "http_proxy", "https_proxy", "all_proxy", "no_proxy"):
        os.environ.pop(key, None)
    # The identity shim is preloaded into every agent command. Firefox inherits it and hangs on
    # startup (a 6-second page became an unbounded wait), so the browser process does not get it:
    # Camoufox already spoofs the fingerprint the shim exists to hide.
    os.environ.pop("LD_PRELOAD", None)
    _ensure_temp_roots(cache_root, notes)
    if sys.platform.startswith("linux"):
        _prefer_bundle_libraries(_browser_binary(cache_root), notes)
    try:
        browser = Camoufox(**options)
    except Exception as exc:  # noqa: BLE001 - classified below
        kind = _classify_launch_error(exc)
        notes.append(f"browser launch failed ({kind}): {str(exc)[:180]}")
        if kind == "temp":
            _ensure_temp_roots(cache_root, notes)
        elif kind == "libs":
            _forget_libs_verified(cache_root)
            binary = _browser_binary(cache_root)
            ok, detail = _install_linux_libs(binary)
            notes.append(detail)
            if not ok:
                raise RuntimeError("the computer is missing browser system libraries: " + detail) from exc
        elif kind == "bundle":
            if not _repair_bundle(cache_root):
                raise RuntimeError("the browser bundle could not be repaired: " + str(exc)[:200]) from exc
            notes.append("browser bundle refetched")
        else:
            raise
        _ensure_temp_roots(cache_root, notes)
        browser = Camoufox(**options)
    _mark_libs_verified(cache_root, _browser_binary(cache_root))
    return browser


class Session:
    """One live Camoufox instance, driven request by request.

    Why a session and not a browser per call: the tool used to launch a browser for
    every single action, so a click could only ever follow a navigation issued inside
    the same call. An agent could not fill a login form field by field, could not keep
    one tab open while opening another, could not read a value back after a click, and
    paid a full browser start (plus, on a cold computer, the whole bundle download) for
    every step. This class launches once and every action acts on the same context and
    the same active page, which is what "control the browser" actually requires.
    """

    def __init__(self, req: dict, notes: list, started: float | None = None) -> None:
        self.launch_notes = notes
        self.started = time.monotonic() if started is None else started
        self.storage = str(req.get("storage") or DEFAULT_STORAGE)
        self.headless = bool(req.get("headless", True))
        self.width = int(req.get("width") or 1280)
        self.height = int(req.get("height") or 800)
        self._manager = None
        self.context = None
        self.page = None
        self.proxy = {}
        # Which proxy family to put first at launch. It flips when a navigation cannot resolve a
        # name, so the relaunch leaves by the other exit instead of repeating the same failure.
        self.proxy_preference: str | None = None
        # What the browser did to recover, kept on the session so a caller that only sees the
        # error still learns that a rebuild was tried (and on which exit it ended up).
        self.recovery_notes: list = []
        self.max_exits = MAX_EXITS
        self.actions = 0
        self.started_at = time.time()
        # One-shot callers get the launch/provisioning notes in their single reply; a daemon
        # reports them once, with the first action it serves, so the proxy that was chosen and
        # why is visible to whoever is looking at a page that will not load.
        self.report_launch_notes = False
        self.report_launch_once = False

    # ------------------------------------------------------------ lifecycle
    def start(self) -> "Session":
        """Launch the browser (provisioning it first on a cold computer)."""
        _ensure_runtime(self.launch_notes)
        cache_root = os.environ.get("XDG_CACHE_HOME") or _prepare_disk([])
        launch_options = {"headless": self.headless, "humanize": False}
        proxy = _browse_proxy(self.launch_notes, prefer=self.proxy_preference)
        self.proxy = proxy
        if proxy:
            launch_options["proxy"] = proxy
        launch_options["env"] = _browser_env()
        launch_options["firefox_user_prefs"] = _browser_prefs(proxy)
        self._manager = _launch(cache_root, launch_options, self.launch_notes)
        browser = self._manager.__enter__()
        cookies = self.storage if os.path.exists(self.storage) else None
        self.context = browser.new_context(storage_state=cookies, accept_downloads=True,
                                           viewport={"width": self.width, "height": self.height})
        self.page = self.context.new_page()
        self.report_launch_once = True
        return self

    @property
    def alive(self) -> bool:
        if self.page is None:
            return False
        try:
            return not self.page.is_closed()
        except Exception:
            return True

    def save_state(self) -> bool:
        """Persist cookies/logins so the next session is signed in as this one was."""
        try:
            os.makedirs(os.path.dirname(self.storage) or ".", exist_ok=True)
            self.context.storage_state(path=self.storage)
            return True
        except Exception:
            return False

    def teardown(self) -> None:
        try:
            if self.context is not None:
                self.context.close()
        except Exception:
            pass
        if self._manager is not None:
            try:
                self._manager.__exit__(None, None, None)
            except Exception:
                pass
        self._manager, self.context, self.page = None, None, None

    def restart(self, notes: list) -> "Session":
        """Relaunch after a crash or an explicit close, keeping cookies on disk."""
        self.save_state()
        self.teardown()
        notes.append("browser was restarted")
        self.started = time.monotonic()
        return self.start()

    # ------------------------------------------------------------ dispatch
    def execute(self, req: dict) -> dict:
        """Run one request against the live browser, working down an explicit exit ladder.

        Three things made a real page look like a dead site: a name that failed once inside a
        browser stays failed, a proxy whose exit refuses the site answers with the same error as
        a broken resolver, and a site that blocks the exit's address sends a challenge instead of
        a page. So a navigation that cannot be read is retried on the other proxy family with a
        fresh Tor circuit, then directly without the privacy layer, with each step recorded.
        Actions that do not navigate are never retried: a click that submitted a form twice is
        worse than an error.
        """
        notes: list = []
        started = time.monotonic()
        action = str(req.get("action") or "open").lower()
        if action == "status":
            return self.status()
        navigates = bool(req.get("url")) or action == "open"
        exits_tried = 0
        refused = None                       # the site's own answer, if it only turned this exit away

        def finish(result: dict) -> dict:
            if self.report_launch_notes or self.report_launch_once:
                self.report_launch_once = False
                result["notes"] = list(self.launch_notes) + list(result.get("notes") or [])
            self.actions += 1
            self.proxy_preference = None     # the next page starts at the top of the ladder again
            result["session"] = {"actions": self.actions, "persistent": True,
                                 "uptime_s": round(time.time() - self.started_at, 1)}
            return result

        def next_exit(reason: str) -> bool:
            """Move one step down the ladder, or return False when there is nowhere left to go."""
            nonlocal exits_tried
            if exits_tried >= self.max_exits - 1:
                return False
            host = _host_hint(req)
            if exits_tried == 0:
                used = "socks" if str(self.proxy.get("server", "")).startswith("socks") else "http"
                self.proxy_preference = "http" if used == "socks" else "socks"
                rotated = _rotate_tor_exit()
                self._recover(notes, f"the browser could not read {host} through the {used.upper()} "
                                     f"proxy ({reason}); a fresh Tor circuit"
                                     + (" (requested)" if rotated else " (not available)")
                                     + f" and the {self.proxy_preference.upper()} proxy were tried next")
            else:
                if not _direct_fallback_allowed():
                    self._recover(notes, f"{host} was still unreadable through the privacy layer "
                                         f"({reason}); going out without it is disabled here")
                    return False
                self.proxy_preference = "off"
                self._recover(notes, f"{host} was still unreadable through the privacy layer "
                                     f"({reason}); the page is fetched directly, outside it")
            exits_tried += 1
            return True

        while True:
            try:
                if not self.alive:
                    self.restart(notes)
                result = self._act(req, notes, started)
                # Which exit produced this page: a direct fetch is not the privacy layer, and a
                # reader has to be able to tell the two apart.
                result["exit"] = str(self.proxy.get("server") or "direct")
                if _blocked_response(result) and navigates and next_exit("the site refused the exit"):
                    refused = result
                    self.restart(notes)
                    continue
                return finish(result)
            except (RequestError, SystemExit):
                raise
            except Exception as exc:  # noqa: BLE001 - classified below
                if _is_crash(exc) and exits_tried == 0 and not navigates:
                    self.restart(notes)
                    exits_tried += 1
                    continue
                if _is_dns_error(exc) and navigates and next_exit("name not resolved"):
                    self.restart(notes)
                    continue
                if refused is not None:
                    # The site did answer, on the first exit. A later exit that failed must not turn
                    # "this site turned us away" into "the network is broken".
                    refused["notes"] = notes + [f"the other exit failed ({_failure_kind(exc)}); this is the "
                                                "answer the site gave on the first one"]
                    return finish(refused)
                if navigates and exits_tried:
                    self._recover(notes, _layer_report())
                self.launch_notes.extend(n for n in self.recovery_notes if n not in self.launch_notes)
                raise

    def _recover(self, notes: list, text: str) -> None:
        """Record a recovery step both in this call's notes and on the session."""
        if text not in self.recovery_notes:
            self.recovery_notes.append(text)
        notes.append(text)

    def status(self) -> dict:
        tabs = []
        try:
            tabs = [{"index": i, "url": p.url, "title": _safe_title(p)}
                    for i, p in enumerate(self.context.pages)]
        except Exception:
            pass
        return {"ok": True, "action": "status", "live": bool(self.alive),
                "pid": os.getpid(), "actions": self.actions,
                "proxy": str(self.proxy.get("server") or "direct"),
                "uptime_s": round(time.time() - self.started_at, 1),
                "url": getattr(self.page, "url", "") if self.alive else "",
                "tabs": len(tabs),
                "session_state": os.path.exists(self.storage), "notes": []}

    # ------------------------------------------------------------ the actions
    def _target(self, req: dict, action: str, timeout_ms: int):
        """Resolve an element by CSS selector, or by visible text for click/hover."""
        selector = str(req.get("selector") or "").strip()
        if selector:
            return _locator(self.page, selector)
        label = str(req.get("text") or "").strip()
        if label and action in ("click", "hover"):
            try:
                return self.page.get_by_text(label).first
            except Exception:  # noqa: BLE001 - older driver without get_by_text
                return _locator(self.page, f"text={label}")
        raise RequestError("bad_request", f"{action} requires a CSS selector or target text")

    def _act(self, req: dict, notes: list, started: float) -> dict:
        action = str(req.get("action") or "open").lower()
        timeout_ms = max(3000, min(90000, int(req.get("timeout_ms") or 25000)))
        context, page = self.context, self.page
        page.set_default_timeout(timeout_ms)
        limit = max(500, min(MAX_TEXT, int(req.get("max_chars") or 6000)))
        status = None
        # An optional url on any action keeps the old one-shot convenience (navigate, then act).
        if req.get("url") and action in ("open", "click", "type", "scroll", "screenshot",
                                         "accessibility", "tabs", "text", "html", "wait_for"):
            try:
                response = _navigate(page, str(req["url"]), timeout_ms, notes)
                status = response.status if response else None
            except Exception as exc:
                # A page that is slow to signal 'load' still has a document, and through an exit
                # that is being throttled that is the difference between "no answer" and "here is
                # what the site said". Anything other than a timeout is a real failure.
                if not _is_timeout(exc):
                    raise
                if not _same_site(getattr(page, "url", ""), str(req["url"])):
                    # The browser never left the previous document, so what is on screen belongs
                    # to another site; reporting it would answer a question nobody asked.
                    notes.append("the navigation never left the previous page")
                    raise
                notes.append("the page did not finish loading; reporting what it had so far")
                response = None

        if action == "open":
            page.wait_for_timeout(int(req.get("wait_ms") or 500))
            result = _snapshot(page, req, notes, started, status)

        elif action == "click":
            self._target(req, "click", timeout_ms).click(timeout=timeout_ms)
            page.wait_for_timeout(int(req.get("wait_ms") or 400))
            result = _snapshot(page, req, notes, started, status)

        elif action == "type":
            field = self._target(req, "type", timeout_ms)
            field.click(timeout=timeout_ms)
            field.fill(str(req.get("text") or ""), timeout=timeout_ms)
            if req.get("submit"):
                try:
                    field.press("Enter")
                except Exception:  # noqa: BLE001 - fall back to the keyboard
                    page.keyboard.press("Enter")
                page.wait_for_timeout(int(req.get("wait_ms") or 800))
            result = _snapshot(page, req, notes, started, status)
            result["typed"] = len(str(req.get("text") or ""))

        elif action == "press":
            key = str(req.get("key") or "").strip()
            if not key:
                raise RequestError("bad_request", "press requires a key (e.g. Enter, Tab, Escape)")
            selector = str(req.get("selector") or "").strip()
            if selector:
                events = _locator(page, selector).press(key, timeout=timeout_ms)
            else:
                page.keyboard.press(key)
                events = None
            page.wait_for_timeout(int(req.get("wait_ms") or 400))
            result = _snapshot(page, req, notes, started, status)
            if events is not None:
                result["events"] = events

        elif action == "hover":
            self._target(req, "hover", timeout_ms).hover(timeout=timeout_ms)
            page.wait_for_timeout(int(req.get("wait_ms") or 400))
            result = _snapshot(page, req, notes, started, status)

        elif action == "select":
            selector = str(req.get("selector") or "").strip()
            if not selector:
                raise RequestError("bad_request", "select requires a CSS selector")
            value = str(req.get("value") or req.get("text") or "")
            chosen = _locator(page, selector).select_option(value, timeout=timeout_ms)
            result = _snapshot(page, req, notes, started, status)
            result["selected"] = chosen

        elif action == "scroll":
            pixels = int(req.get("scroll_px") or 800)
            if req.get("selector"):
                _locator(page, str(req["selector"])).scroll_into_view_if_needed(timeout=timeout_ms)
            else:
                page.mouse.wheel(0, pixels)
            page.wait_for_timeout(int(req.get("wait_ms") or 400))
            result = _snapshot(page, req, notes, started, status)
            result["scrolled_px"] = pixels

        elif action == "screenshot":
            page.wait_for_timeout(int(req.get("wait_ms") or 200))
            result = _snapshot(page, req, notes, started, status)
            _save_screenshot(page, req, result)

        elif action == "accessibility":
            tree, source = _accessibility_tree(context, page, int(req.get("depth") or 4))
            result = _snapshot(page, req, notes, started, status)
            result["accessibility"] = tree
            result["accessibility_source"] = source

        elif action == "text":
            selector = str(req.get("selector") or "").strip()
            if selector:
                value = _locator(page, selector).inner_text(timeout=timeout_ms)
            else:
                value = _text(page, limit)
            result = {"ok": True, "action": "text", "url": page.url, "text": str(value)[:limit],
                      "text_truncated": len(str(value)) > limit, "notes": notes,
                      "elapsed_s": round(time.monotonic() - started, 2)}

        elif action == "html":
            html = page.content()
            result = {"ok": True, "action": "html", "url": page.url, "html": str(html)[:limit],
                      "html_truncated": len(str(html)) > limit, "bytes": len(str(html)),
                      "notes": notes, "elapsed_s": round(time.monotonic() - started, 2)}

        elif action == "eval":
            script = str(req.get("script") or "").strip()
            if not script:
                raise RequestError("bad_request", "eval requires a script")
            value = page.evaluate("""(src) => {
                try { return (0, eval)(src); } catch (e) { return {__error: String(e)}; }
            }""", script) if not script.lstrip().startswith("(") else page.evaluate(script)
            try:
                json.dumps(value)
                rendered = value
            except (TypeError, ValueError):
                rendered = repr(value)
            if isinstance(rendered, str):
                rendered = rendered[:limit]
            result = {"ok": True, "action": "eval", "url": page.url, "value": rendered,
                      "notes": notes, "elapsed_s": round(time.monotonic() - started, 2)}

        elif action == "wait_for":
            selector = str(req.get("selector") or "").strip()
            label = str(req.get("text") or "").strip()
            if not selector and not label:
                raise RequestError("bad_request", "wait_for requires a selector or text")
            if selector:
                page.wait_for_selector(selector, timeout=timeout_ms,
                                       state=str(req.get("state") or "visible"))
            else:
                page.wait_for_selector(f"text={label}", timeout=timeout_ms)
            result = _snapshot(page, req, notes, started, status)
            result["waited_for"] = selector or label

        elif action == "cookies":
            if req.get("clear"):
                context.clear_cookies()
            cookie = req.get("cookie")
            if isinstance(cookie, dict) and cookie:
                entry = dict(cookie)
                if "url" not in entry and "domain" not in entry:
                    entry["url"] = str(req.get("url") or page.url)
                context.add_cookies([entry])
            jar = context.cookies()
            result = {"ok": True, "action": "cookies", "count": len(jar or []),
                      "cookies": [{k: c.get(k) for k in ("name", "value", "domain", "path", "expires")}
                                  for c in (jar or [])][:60],
                      "notes": notes, "elapsed_s": round(time.monotonic() - started, 2)}

        elif action == "back":
            response = page.go_back(timeout=timeout_ms)
            status = getattr(response, "status", None)
            result = _snapshot(page, req, notes, started, status)

        elif action == "forward":
            response = page.go_forward(timeout=timeout_ms)
            status = getattr(response, "status", None)
            result = _snapshot(page, req, notes, started, status)

        elif action == "reload":
            response = page.reload(timeout=timeout_ms)
            status = getattr(response, "status", None)
            result = _snapshot(page, req, notes, started, status)

        elif action == "new_tab":
            extra = context.new_page()
            extra.set_default_timeout(timeout_ms)
            if req.get("url"):
                try:
                    response = _navigate(extra, str(req["url"]), timeout_ms, notes)
                    status = response.status if response else None
                except Exception as exc:  # noqa: BLE001 - the tab still exists
                    notes.append(f"new tab navigation failed: {type(exc).__name__}")
            self.page = page = extra
            result = _snapshot(page, req, notes, started, status)
            result["tab_index"] = len(context.pages) - 1

        elif action == "switch_tab":
            index = int(req.get("tab") if req.get("tab") is not None else req.get("close_tab") or 0)
            pages = context.pages
            if not 0 <= index < len(pages):
                raise RequestError("bad_request", f"tab {index} does not exist ({len(pages)} open)")
            self.page = page = pages[index]
            page.set_default_timeout(timeout_ms)
            result = _snapshot(page, req, notes, started, status)
            result["tab_index"] = index

        elif action == "tabs":
            if req.get("url"):
                # Open a second tab so tab handling is meaningful: a session may need the
                # original page kept open while a second one is inspected or scraped.
                extra = context.new_page()
                extra.set_default_timeout(timeout_ms)
                try:
                    extra.goto(str(req["url"]), wait_until="domcontentloaded", timeout=timeout_ms)
                except Exception as exc:  # noqa: BLE001 - the first tab is still usable
                    notes.append(f"secondary tab navigation failed: {type(exc).__name__}")
            tabs = [{"index": i, "url": p.url, "title": _safe_title(p)} for i, p in enumerate(context.pages)]
            if req.get("close_tab") is not None:
                index = int(req["close_tab"])
                if 0 <= index < len(context.pages) and len(context.pages) > 1:
                    try:
                        context.pages[index].close()
                    except Exception:
                        pass
                    if self.page not in context.pages and context.pages:
                        self.page = context.pages[0]
                    tabs = [{"index": i, "url": p.url, "title": _safe_title(p)}
                            for i, p in enumerate(context.pages)]
            result = {"ok": True, "action": "tabs", "tabs": tabs, "notes": notes,
                      "elapsed_s": round(time.monotonic() - started, 2)}

        elif action == "download":
            if not req.get("url"):
                raise RequestError("bad_request", "download requires a url")
            target = str(req.get("download_path") or os.path.join("downloads", f"download-{time.time_ns()}"))
            os.makedirs(os.path.dirname(target) or ".", exist_ok=True)
            # Direct fetch through the browser's request context first: a plain-text URL
            # renders inline, so waiting for a download event alone can hang until the
            # tool-level timeout. Fall back to the event path for URLs that need it.
            body, source = b"", "request"
            try:
                response = context.request.get(str(req["url"]), timeout=timeout_ms)
                if response.ok:
                    body = response.body()
            except Exception:
                body = b""
            if not body:
                source = "event"
                with page.expect_download(timeout=min(30000, timeout_ms)) as info:
                    try:
                        page.goto(str(req["url"]), wait_until="domcontentloaded", timeout=timeout_ms)
                    except Exception:
                        pass
                download = info.value
                download.save_as(target)
            else:
                with open(target, "wb") as fh:
                    fh.write(body)
            result = {"ok": True, "action": "download", "path": target, "source": source,
                      "bytes": os.path.getsize(target) if os.path.exists(target) else 0,
                      "notes": notes, "elapsed_s": round(time.monotonic() - started, 2)}

        elif action == "upload":
            selector = str(req.get("selector") or "").strip()
            path = str(req.get("path") or req.get("text") or "").strip()
            if not selector or not path:
                raise RequestError("bad_request", "upload requires a selector and a path")
            _locator(page, selector).set_input_files(path, timeout=timeout_ms)
            result = _snapshot(page, req, notes, started, status)
            result["uploaded"] = path

        elif action == "close":
            result = {"ok": True, "action": "close", "closed": True, "notes": notes,
                      "elapsed_s": round(time.monotonic() - started, 2)}

        else:  # pragma: no cover - load_request rejects unknown actions first
            raise RequestError("bad_request", f"unsupported action {action}")

        if result.get("ok") and req.get("screenshot") and "screenshot" not in result and action != "screenshot":
            _save_screenshot(page, req, result)
        # Persist session state so a later call keeps cookies/logins.
        result["session_state_saved"] = self.save_state()
        return result


def run_session(req: dict, notes: list, started: float) -> dict:
    """One-shot mode: launch, act, close. Used by the CLI and by tests."""
    session = Session(req, notes, started)
    session.report_launch_notes = True
    try:
        session.start()
        return session.execute(req)
    finally:
        session.teardown()


# ------------------------------------------------------------------ daemon
DEFAULT_SOCKET = "/tmp/blackthorn_browser/browse.sock"


def _reply(conn, payload: dict) -> None:
    conn.sendall((json.dumps(payload, ensure_ascii=False, default=str) + "\n").encode("utf-8"))


def _write_ready_marker(notes: list) -> None:
    """Record that this machine has a working browser, with the build it is running."""
    try:
        root = pathlib.Path(os.environ.get("XDG_CACHE_HOME") or "/workspace/.cache")
        binary = _browser_binary(str(root))
        target = pathlib.Path(os.environ.get("BLACKTHORN_BROWSER_READY") or "/workspace/.blackthorn/browser_ready")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps({"ok": True, "at": int(time.time()), "binary": binary,
                                      "version": _camoufox_version()}), encoding="utf-8")
    except Exception as exc:  # noqa: BLE001 - a marker miss must never fail a launch
        notes.append(f"ready marker not written: {type(exc).__name__}")


def _is_renamed_wrapper(version: str) -> bool:
    parts = re.match(r"(\d+)\.(\d+)\.(\d+)", version)
    return bool(parts) and tuple(int(part) for part in parts.groups()) >= CAMOUFOX_RENAMED_FROM


def _camoufox_version() -> str:
    try:
        import importlib.metadata as _md
        return str(_md.version("camoufox"))
    except Exception:  # noqa: BLE001
        return ""


def serve(socket_path: str = DEFAULT_SOCKET, idle_timeout: int = 900,
          options: dict | None = None) -> None:
    """Keep one browser alive and answer requests sent to a unix socket.

    The socket is bound only once the browser is actually up, so the presence of the socket
    means a request through it will be fast. A caller that polls ``status`` therefore learns
    "not yet" instead of blocking for the length of a provisioning download.
    """
    import socket as unix
    options = options or {}
    identity = _session_identity()
    os.makedirs(os.path.dirname(socket_path) or ".", exist_ok=True)
    try:
        os.unlink(socket_path)
    except OSError:
        pass
    notes: list = []
    session = None
    try:
        session = Session({"storage": options.get("storage") or DEFAULT_STORAGE,
                           "headless": options.get("headless", True)}, notes).start()
        warm_url = str(options.get("warm_url") or "")
        if warm_url:
            try:
                session.execute({"action": "open", "url": warm_url, "timeout_ms": 20000,
                                 "max_chars": 600})
            except Exception as exc:  # noqa: BLE001 - a warm-up miss is not a failure
                notes.append(f"warm-up navigation failed: {type(exc).__name__}")
        # The browser is up: this is the only moment a "ready" marker is truthful. It used to be
        # written by the shell command that started this daemon, after the daemon exited — so for
        # the whole idle window the machine looked unbootstrapped and every attach started the
        # install again, beside the one already running, on the same cache directory.
        _write_ready_marker(notes)
    except Exception as exc:  # noqa: BLE001 - reported to the caller, which falls back
        kind = _failure_kind(exc)
        out({"ok": False, "action": "daemon_ready",
             "error_kind": kind if kind == "privacy_layer" else "dependency",
             "error": f"{type(exc).__name__}: {str(exc)[:300]}", "notes": notes})
        return
    # The socket appears only once the browser is up, so "the socket exists" means "a call
    # through it will be fast". Binding it first made callers wait on a connect that could
    # not be answered until the whole provisioning download had finished.
    server = unix.socket(unix.AF_UNIX, unix.SOCK_STREAM)
    try:
        server.bind(socket_path)
    except OSError as exc:
        out({"ok": False, "action": "daemon_ready", "error_kind": "already_running",
             "error": f"{socket_path}: {str(exc)[:160]}"})
        session.teardown()
        return
    os.chmod(socket_path, 0o600)
    ours = [os.stat(socket_path).st_ino]

    def release() -> None:
        """Remove the socket once. A newer session may have put its own there since, and a file
        system can hand it the same inode number, so the number is only trusted the first time."""
        inode = ours.pop() if ours else None
        try:
            if inode is not None and os.stat(socket_path).st_ino == inode:
                os.unlink(socket_path)
        except OSError:
            pass

    server.listen(16)
    server.settimeout(2.0)
    out({"ok": True, "action": "daemon_ready", "socket": socket_path, "pid": os.getpid(),
         "notes": notes})

    last_request = time.monotonic()
    try:
        while True:
            try:
                conn, _ = server.accept()
            except unix.timeout:
                if time.monotonic() - last_request > idle_timeout:
                    out({"ok": True, "action": "daemon_idle_exit"})
                    return
                continue
            last_request = time.monotonic()
            with conn:
                conn.settimeout(600.0)
                buffer = b""
                try:
                    while b"\n" not in buffer:
                        chunk = conn.recv(65536)
                        if not chunk:
                            break
                        buffer += chunk
                except OSError:
                    continue
                if not buffer.strip():
                    continue
                try:
                    req = json.loads(buffer.split(b"\n")[0].decode("utf-8", "replace"))
                    if not isinstance(req, dict):
                        raise ValueError("request must be a JSON object")
                except ValueError as exc:
                    _reply(conn, {"ok": False, "error_kind": "bad_request", "error": str(exc)})
                    continue
                action = str(req.get("action") or "open").lower()
                caller = req.pop("_session", None)
                if caller and caller != identity:
                    # This session cannot serve this caller: it lives in another network namespace (one
                    # started while the machine was offline has no network and never gets one), or it
                    # runs an older copy of this file. It leaves, and the caller starts a new one.
                    if session is not None:
                        session.save_state()
                    release()             # before the answer: the caller starts the next one at once
                    _reply(conn, {"ok": False, "error_kind": "no_session",
                                  "error": "the running browser belonged to another network or an older version"})
                    return
                if action == "shutdown":
                    _reply(conn, {"ok": True, "action": "shutdown", "stopped": True})
                    return
                if req.get("storage") and session is not None:
                    session.storage = str(req["storage"])
                try:
                    verify_request(req)
                    if session is None:
                        session = Session({"storage": options.get("storage") or DEFAULT_STORAGE,
                                           "headless": options.get("headless", True)}, notes).start()
                    result = session.execute(req)
                except RequestError as exc:
                    result = {"ok": False, "error_kind": exc.kind, "error": str(exc)}
                except SystemExit:  # noqa: BLE001 - never let a request kill the session
                    result = {"ok": False, "error_kind": "error", "error": "request aborted"}
                except Exception as exc:  # noqa: BLE001 - classified, not swallowed
                    kind = _failure_kind(exc)
                    # Read before the session is dropped: what was tried is the useful part.
                    recovered = list(getattr(session, "recovery_notes", None) or [])
                    if session is not None and kind in ("browser_crashed", "dependency", "timeout",
                                                        "dns"):
                        # Drop the session so the next request relaunches instead of
                        # failing forever against a dead browser.
                        try:
                            session.teardown()
                        except Exception:
                            pass
                        session = None
                    result = {"ok": False, "error_kind": kind, "error": str(exc)[:400],
                              "notes": (recovered + notes)[-5:]}
                _reply(conn, result)
                if action == "close" or session is None or not session.alive:
                    # The daemon stays up so the next request starts a browser immediately;
                    # relaunching here would pay for a browser nobody has asked for yet.
                    try:
                        session.teardown()
                    except Exception:
                        pass
                    session = None
    finally:
        try:
            if session is not None:
                session.teardown()
        except Exception:
            pass
        try:
            server.close()
        except Exception:
            pass
        release()


def _session_identity() -> str:
    """The network this process is on and the version of this file: what a session is tied to."""
    try:
        network = os.readlink("/proc/self/ns/net")
    except OSError:
        network = "unknown"
    try:
        code = hashlib.sha256(pathlib.Path(__file__).read_bytes()).hexdigest()[:16]
    except OSError:
        code = "unknown"
    return f"{network} {code}"


def _peer_elsewhere(client) -> int:
    """The process behind this socket when it lives in another network than the caller, else 0.

    The kernel is asked, not the session, so this also finds one that an older version left behind.
    """
    import socket as unix
    import struct
    try:
        pid = struct.unpack("3i", client.getsockopt(unix.SOL_SOCKET, unix.SO_PEERCRED, 12))[0]
        same = os.stat(f"/proc/{pid}/ns/net").st_ino == os.stat("/proc/self/ns/net").st_ino
        return 0 if same else pid
    except (OSError, AttributeError):
        return 0


def _dismiss(client, pid: int, wait_s: float = 20.0) -> None:
    """Ask a session to save its cookies and leave, and wait until it has."""
    try:
        client.sendall(b'{"action": "shutdown"}\n')
        client.settimeout(wait_s)
        client.recv(65536)
    except OSError:
        pass
    deadline = time.monotonic() + wait_s
    while time.monotonic() < deadline and os.path.exists(f"/proc/{pid}"):
        time.sleep(0.2)


def send(socket_path: str, req: dict, timeout: float = 600.0) -> dict:
    """Send one request to a running session and return its reply."""
    import socket as unix
    req = {**req, "_session": _session_identity()}
    try:
        client = unix.socket(unix.AF_UNIX, unix.SOCK_STREAM)
    except OSError as exc:
        return {"ok": False, "error_kind": "no_session", "error": str(exc)[:200]}
    with client:
        client.settimeout(timeout)
        try:
            client.connect(socket_path)
        except OSError as exc:
            return {"ok": False, "error_kind": "no_session",
                    "error": f"no live browser session at {socket_path}: {str(exc)[:160]}"}
        elsewhere = _peer_elsewhere(client)
        if elsewhere:
            _dismiss(client, elsewhere)
            return {"ok": False, "error_kind": "no_session",
                    "error": "the browser session ran in another network and was closed"}
        client.sendall((json.dumps(req, ensure_ascii=False) + "\n").encode("utf-8"))
        buffer = b""
        while b"\n" not in buffer:
            chunk = client.recv(65536)
            if not chunk:
                break
            buffer += chunk
    line = buffer.split(b"\n")[0].decode("utf-8", "replace").strip()
    if not line:
        return {"ok": False, "error_kind": "no_response",
                "error": "the browser session closed without replying"}
    try:
        return json.loads(line)
    except ValueError:
        return {"ok": False, "error_kind": "no_response",
                "error": f"unreadable reply: {line[:200]}"}


def _safe_title(page) -> str:
    try:
        return page.title()
    except Exception:
        return ""


def _trim_tree(node, depth: int) -> dict:
    """Bound an accessibility snapshot so it cannot flood the model context."""
    if not isinstance(node, dict) or depth <= 0:
        return {}
    trimmed = {key: node.get(key) for key in ("role", "name", "value", "description", "pressed", "checked")
               if node.get(key) not in (None, "")}
    children = node.get("children") or []
    if children:
        trimmed["children"] = [_trim_tree(child, depth - 1) for child in children[:25]]
    return trimmed


WARM_URL = "https://example.com"


def main() -> None:
    started = time.monotonic()
    args = sys.argv[1:]
    if args and args[0] == "serve":
        options = _json_arg(args[1] if len(args) > 1 else "")
        serve(str(options.get("socket") or DEFAULT_SOCKET), int(options.get("idle") or 900), options)
        return
    if args and args[0] == "send":
        if len(args) < 2:
            out({"ok": False, "error_kind": "bad_request", "error": "send requires a socket path"})
            return
        payload = _json_arg(args[2] if len(args) > 2 else "")
        out(send(args[1], payload, float(payload.get("_timeout") or 600.0)))
        return
    if args and args[0] == "--warm":
        # Provisioning mode: install the package, fetch the bundle, open one page and keep
        # serving, so the first real browse finds a warm browser instead of paying for all
        # of it while its caller waits.
        serve(str(os.environ.get("BT_BROWSE_SOCKET") or DEFAULT_SOCKET),
              int(os.environ.get("BT_BROWSE_IDLE") or 900),
              {"warm_url": WARM_URL, "storage": DEFAULT_STORAGE})
        return
    try:
        req = load_request()
    except RequestError as exc:
        out({"ok": False, "error_kind": exc.kind, "error": str(exc)[:400]})
        return
    notes: list = []
    attempts = 0
    while True:
        attempts += 1
        try:
            out(run_session(req, notes, started))
            return
        except RequestError as exc:
            out({"ok": False, "error_kind": exc.kind, "error": str(exc)[:400]})
            return
        except SystemExit:
            raise
        except Exception as exc:  # noqa: BLE001
            damaged = _is_bundle_damage(exc)
            kind = _failure_kind(exc)
            if damaged and not any("refetch" in note for note in notes):
                cache_root = os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache")
                notes.append(f"dependency failure ({type(exc).__name__}); refetching the browser bundle once")
                if _repair_bundle(cache_root):
                    notes.append("browser bundle refetched")
                    attempts -= 1
                    continue
            if attempts < 2 and kind in ("browser_crashed", "timeout", "dns"):
                notes.append(f"{kind}: relaunched the browser once")
                continue
            out({"ok": False, "error_kind": kind, "error": str(exc)[:400], "notes": notes,
                 "attempts": attempts, "elapsed_s": round(time.monotonic() - started, 2)})
            return


if __name__ == "__main__":
    main()
