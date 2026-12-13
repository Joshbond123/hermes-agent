"""Proxy selection and name-resolution recovery for the browser.

The browser once reported ``NS_ERROR_UNKNOWN_HOST`` in under a second for two ordinary public
sites while ``getent``, ``dig`` and ``curl`` in the same shell resolved and reached both of them.
A SOCKS port that accepts a connection is not a proxy that can resolve names, and inside one
browser a name that failed once keeps failing. These tests pin the selection rule and the
recovery path so neither can regress silently.
"""
from __future__ import annotations

import socket
import threading

import pytest

from blackthorn.computer_assets import browse


# --------------------------------------------------------------------------- fake SOCKS5
class FakeSocks(threading.Thread):
    """A SOCKS5 endpoint that either completes the CONNECT or refuses it, by name only."""

    daemon = True

    def __init__(self, status: int = 0):
        super().__init__()
        self.status = status
        self.seen: list = []
        self._server = socket.socket()
        self._server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._server.bind(("127.0.0.1", 0))
        self._server.listen(1)
        self.port = self._server.getsockname()[1]
        self._stop = False

    def run(self) -> None:
        try:
            conn, _ = self._server.accept()
        except OSError:
            return
        with conn:
            conn.settimeout(5)
            greeting = conn.recv(3)
            self.seen.append(greeting)
            conn.sendall(b"\x05\x00")
            header = conn.recv(4)
            if len(header) < 4 or header[3] != 3:
                return
            length = conn.recv(1)[0]
            host = conn.recv(length).decode()
            port = int.from_bytes(conn.recv(2), "big")
            self.seen.append((host, port))
            conn.sendall(b"\x05" + bytes([self.status]) + b"\x00\x01\x00\x00\x00\x00\x00\x00")

    def stop(self) -> None:
        self._stop = True
        try:
            self._server.close()
        except OSError:
            pass


# --------------------------------------------------------------------------- canary
def test_canary_accepts_a_proxy_that_resolves_the_name():
    socks = FakeSocks(status=0)
    socks.start()
    try:
        assert browse._socks_canary(port=socks.port, timeout=5) is True
        socks.join(5)
        # It must ask by name, not by address: that is what the browser does.
        assert socks.seen[-1] == (browse.PROBE_HOST[0], browse.PROBE_HOST[1])
    finally:
        socks.stop()


def test_canary_rejects_a_proxy_that_answers_host_unreachable():
    socks = FakeSocks(status=4)          # Tor's "host unreachable": no circuit can resolve it
    socks.start()
    try:
        assert browse._socks_canary(port=socks.port, timeout=5) is False
    finally:
        socks.stop()


def test_canary_rejects_a_port_with_nothing_usable_behind_it():
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    assert browse._socks_canary(port=port, timeout=1) is False


# --------------------------------------------------------------------------- proxy choice
@pytest.fixture
def ports(monkeypatch):
    """Drive port presence and both canaries without touching the machine's real endpoints."""
    state = {"open": set(), "canary": True, "http_canary": True, "waits": 0}

    def fake_port_open(port: int) -> bool:
        return port in state["open"]

    monkeypatch.setattr(browse, "_port_open", fake_port_open)
    monkeypatch.setattr(browse, "_socks_canary", lambda *a, **k: state["canary"])
    monkeypatch.setattr(browse, "_http_canary", lambda *a, **k: state["http_canary"])
    monkeypatch.setattr(browse.time, "sleep", lambda seconds: state.__setitem__("waits",
                                                                               state["waits"] + 1))
    return state


def test_the_http_proxy_in_front_of_tor_carries_the_browser(ports):
    """It resolves names itself, so a circuit that cannot is not the browser's problem."""
    ports["open"] = {9050, 8118}
    assert browse._browse_proxy() == {"server": "http://127.0.0.1:8118"}


def test_socks_is_used_when_no_http_proxy_answers(ports):
    ports["open"] = {9050}
    assert browse._browse_proxy() == {"server": "socks5://127.0.0.1:9050"}


def test_a_dead_http_proxy_falls_through_to_socks(ports):
    ports["open"] = {9050, 8118}
    ports["http_canary"] = False
    assert browse._browse_proxy() == {"server": "socks5://127.0.0.1:9050"}


def test_a_socks_port_that_cannot_resolve_is_skipped(ports):
    ports["open"] = {9050}
    ports["canary"] = False
    notes: list = []
    assert browse._browse_proxy(notes) == {}
    assert any("cannot resolve a test host" in note for note in notes)


def test_prefer_puts_the_other_exit_first_after_a_resolution_failure(ports):
    ports["open"] = {9050, 8118}
    notes: list = []
    assert browse._browse_proxy(notes, prefer="socks") == {"server": "socks5://127.0.0.1:9050"}
    assert browse._browse_proxy(notes, prefer="http") == {"server": "http://127.0.0.1:8118"}


def test_a_bootstraping_privacy_layer_gets_a_bounded_wait(ports):
    """Nothing answers at first, then the HTTP proxy comes up: it is used, not a direct launch."""
    ports["open"] = {8118}
    attempts = {"n": 0}

    def http_canary(port, timeout=4.0):
        attempts["n"] += 1
        return attempts["n"] > 1

    browse._http_canary = http_canary
    assert browse._browse_proxy() == {"server": "http://127.0.0.1:8118"}
    assert ports["waits"] >= 1


def test_without_any_proxy_the_browser_is_left_alone(ports):
    """No privacy layer means no waiting: a plain development machine still launches fast."""
    ports["open"] = set()
    assert browse._browse_proxy() == {}
    assert ports["waits"] == 0


# --------------------------------------------------------------------------- browser env
def test_browser_env_drops_preload_hooks_and_proxy_variables(monkeypatch):
    monkeypatch.setenv("LD_PRELOAD", "/usr/lib/libproxychains.so")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:8118")
    monkeypatch.setenv("all_proxy", "socks5h://127.0.0.1:9050")
    monkeypatch.setenv("HOME", "/root")
    env = browse._browser_env()
    assert "LD_PRELOAD" not in env
    assert not any(key.lower().endswith("_proxy") for key in env)
    assert env["HOME"] == "/root"


def test_browser_prefs_keep_name_resolution_local_and_doh_off():
    prefs = browse._browser_prefs({"server": "socks5://127.0.0.1:9050"})
    assert prefs["network.trr.mode"] == 5
    assert prefs["network.proxy.socks_remote_dns"] is False
    assert prefs["network.proxy.socks_version"] == 5
    assert "network.proxy.socks_version" not in browse._browser_prefs({"server": "http://x:1"})


# --------------------------------------------------------------------------- classification
@pytest.mark.parametrize("message", [
    "Page.goto: NS_ERROR_UNKNOWN_HOST",
    "net::ERR_NAME_NOT_RESOLVED at https://pentest-tools.com",
    "NS_ERROR_PROXY_CONNECTION_REFUSED",
])
def test_resolution_failures_are_recognised(message):
    assert browse._is_dns_error(RuntimeError(message)) is True


def test_other_failures_are_not_mistaken_for_resolution_failures():
    assert browse._is_dns_error(RuntimeError("Page.goto: net::ERR_CONNECTION_RESET")) is False
    assert browse._is_dns_error(RuntimeError("Timeout 25000ms exceeded")) is False


def test_host_hint_names_the_site_in_the_note():
    assert browse._host_hint({"url": "https://www.armorcode.com/blog/x"}) == "www.armorcode.com"
    assert browse._host_hint({}) == "page"


# --------------------------------------------------------------------------- recovery
class _Page:
    def is_closed(self) -> bool:
        return False


def _bare_session() -> browse.Session:
    session = browse.Session({"storage": "/tmp/none.json"}, [])
    session.page = _Page()
    session.context = object()
    # The launch that just failed went out through SOCKS, which is the case that broke.
    session.proxy = {"server": "socks5://127.0.0.1:9050"}
    return session


def test_a_name_failure_rebuilds_the_session_on_the_resolving_proxy(monkeypatch):
    rotated = []
    monkeypatch.setattr(browse, "_rotate_tor_exit", lambda *a, **k: rotated.append(True) or True)
    session = _bare_session()
    calls = {"act": 0, "restart": [], "notes": []}

    def fake_act(req, notes, started):
        calls["act"] += 1
        if calls["act"] == 1:
            raise RuntimeError("Page.goto: NS_ERROR_UNKNOWN_HOST")
        return {"ok": True, "url": req["url"]}

    def fake_restart(notes):
        calls["restart"].append(session.proxy_preference)
        calls["notes"] = list(notes)
        notes.append("browser was restarted")
        return session

    session._act = fake_act
    session.restart = fake_restart
    result = session.execute({"action": "open", "url": "https://www.armorcode.com/blog/x"})
    assert result["ok"] is True
    assert calls["restart"] == ["http"]        # rebuilt, on the exit that resolves names
    # The note names the host that failed, so a failure in the field is diagnosable.
    assert any("could not read www.armorcode.com through the SOCKS proxy" in note
               for note in calls["notes"])
    assert session.recovery_notes and "HTTP proxy" in session.recovery_notes[0]
    assert rotated, "a name failure must also ask for a fresh circuit"


def test_a_name_failure_on_a_non_navigation_action_is_reported_not_retried():
    session = _bare_session()
    calls = {"act": 0, "restart": 0}

    def fake_act(req, notes, started):
        calls["act"] += 1
        raise RuntimeError("Page.goto: NS_ERROR_UNKNOWN_HOST")

    session._act = fake_act
    session.restart = lambda notes: calls.__setitem__("restart", calls["restart"] + 1) or session
    with pytest.raises(RuntimeError):
        session.execute({"action": "eval", "expression": "1+1"})
    assert calls["act"] == 1                   # a retried click could submit twice
    assert calls["restart"] == 0


@pytest.mark.asyncio
async def test_status_reports_which_exit_the_browser_was_given():
    """A page that will not load is diagnosed from the session report, so it names the proxy."""
    from blackthorn.tools import security as sec

    class Computer:
        async def call(self, path, payload=None, *, method="POST", timeout=90.0, idempotent=True):
            if path == "/computer/write_file":
                return {"ok": True, "path": payload["path"], "bytes": 1}
            command = str(payload.get("command") or "")
            if "test -s" in command:
                return {"ok": True, "exit_code": 0, "output": "present"}
            return {"ok": True, "exit_code": 0,
                    "output": ('{"ok": true, "action": "status", "live": true, "actions": 2, '
                               '"proxy": "socks5://127.0.0.1:9050"}')}

    class Ctx:
        computer = Computer()

    sec._BROWSE_SYNCED.clear()
    result = await sec.browse({"action": "status"}, Ctx())
    assert result.ok, result.content
    assert "proxy=socks5://127.0.0.1:9050" in result.content
    assert result.data["proxy"] == "socks5://127.0.0.1:9050"


def test_the_error_reply_carries_what_the_recovery_attempted():
    """A caller that only gets the failure still learns that a rebuild happened."""
    session = _bare_session()
    session._act = lambda req, notes, started: (_ for _ in ()).throw(
        RuntimeError("Page.goto: NS_ERROR_UNKNOWN_HOST"))
    session.restart = lambda notes: session
    with pytest.raises(RuntimeError):
        session.execute({"action": "open", "url": "https://www.armorcode.com/blog/x"})
    assert session.recovery_notes
    assert "HTTP proxy" in session.recovery_notes[0]
    # The one-shot path reports this list, so the note survives the raise.
    assert any("HTTP proxy" in note for note in session.launch_notes)


@pytest.mark.asyncio
async def test_a_resolution_failure_reports_what_was_tried():
    """The agent reads the failure text, so the recovery attempt has to be in it."""
    from blackthorn.tools import security as sec

    reply = ('{"ok": false, "error_kind": "dns", "error": "Page.goto: NS_ERROR_UNKNOWN_HOST", '
             '"notes": ["the browser could not resolve the name www.armorcode.com; it was rebuilt '
             'on the HTTP proxy that resolves names"]}')

    class Computer:
        async def call(self, path, payload=None, *, method="POST", timeout=90.0, idempotent=True):
            if path == "/computer/write_file":
                return {"ok": True, "path": payload["path"], "bytes": 1}
            if "test -s" in str(payload.get("command") or ""):
                return {"ok": True, "exit_code": 0, "output": "present"}
            return {"ok": True, "exit_code": 0, "output": reply}

    class Ctx:
        computer = Computer()

    sec._BROWSE_SYNCED.clear()
    result = await sec.browse({"action": "open", "url": "https://www.armorcode.com/blog/x"}, Ctx())
    assert result.ok is False
    assert "browse dns" in result.content
    assert "rebuilt on the HTTP proxy" in result.content
    assert result.data["kind"] == "browser_dns"


# --------------------------------------------------------------------------- blocked exits
class FakeTorControl(threading.Thread):
    """Tor's control port: authenticates with the cookie, then accepts a circuit rotation."""

    daemon = True

    def __init__(self, accept_auth: bool = True):
        super().__init__()
        self.accept_auth = accept_auth
        self.commands: list = []
        self._server = socket.socket()
        self._server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._server.bind(("127.0.0.1", 0))
        self._server.listen(1)
        self.port = self._server.getsockname()[1]

    def run(self) -> None:
        try:
            conn, _ = self._server.accept()
        except OSError:
            return
        with conn:
            conn.settimeout(5)
            buffer = b""
            while len(self.commands) < 2:
                chunk = conn.recv(256)
                if not chunk:
                    return
                buffer += chunk
                while b"\r\n" in buffer:
                    line, buffer = buffer.split(b"\r\n", 1)
                    self.commands.append(line.decode())
                    if line.startswith(b"AUTHENTICATE"):
                        conn.sendall(b"250 OK\r\n" if self.accept_auth
                                     else b"515 Authentication failed\r\n")
                    else:
                        conn.sendall(b"250 OK\r\n")

    def stop(self) -> None:
        try:
            self._server.close()
        except OSError:
            pass


def test_a_blocked_exit_is_replaced_with_a_fresh_circuit(tmp_path, monkeypatch):
    cookie = tmp_path / "tor-cookie"
    cookie.write_bytes(b"\x01\x02\x03\x04")
    control = FakeTorControl()
    control.start()
    monkeypatch.setattr(browse, "TOR_CONTROL_PORT", control.port)
    monkeypatch.setattr(browse, "TOR_COOKIE_FILES", (str(cookie),))
    try:
        assert browse._rotate_tor_exit() is True
        control.join(5)
        assert control.commands[0] == "AUTHENTICATE 01020304"
        assert control.commands[1] == "SIGNAL NEWNYM"
    finally:
        control.stop()


def test_without_the_cookie_rotation_is_reported_not_faked(tmp_path, monkeypatch):
    control = FakeTorControl()
    control.start()
    monkeypatch.setattr(browse, "TOR_CONTROL_PORT", control.port)
    monkeypatch.setattr(browse, "TOR_COOKIE_FILES", (str(tmp_path / "missing"),))
    try:
        assert browse._rotate_tor_exit() is False
    finally:
        control.stop()


def test_a_refused_authentication_is_not_a_rotation(tmp_path, monkeypatch):
    cookie = tmp_path / "tor-cookie"
    cookie.write_bytes(b"\x09")
    control = FakeTorControl(accept_auth=False)
    control.start()
    monkeypatch.setattr(browse, "TOR_CONTROL_PORT", control.port)
    monkeypatch.setattr(browse, "TOR_COOKIE_FILES", (str(cookie),))
    try:
        assert browse._rotate_tor_exit() is False
    finally:
        control.stop()


def test_a_challenge_costs_a_rotation_and_one_more_try(monkeypatch):
    session = _bare_session()
    calls = {"act": 0, "restart": 0}

    def fake_act(req, notes, started):
        calls["act"] += 1
        if calls["act"] == 1:
            return {"ok": True, "captcha": {"present": True}, "title": "Just a moment..."}
        return {"ok": True, "title": "The article", "text": "real content"}

    monkeypatch.setattr(browse, "_rotate_tor_exit", lambda *a, **k: True)
    session._act = fake_act
    session.restart = lambda notes: calls.__setitem__("restart", calls["restart"] + 1) or session
    result = session.execute({"action": "open", "url": "https://www.armorcode.com/blog/x"})
    assert result["title"] == "The article"
    assert calls["act"] == 2 and calls["restart"] == 1
    assert any("refused the exit" in note for note in session.recovery_notes)


def test_the_exit_ladder_is_bounded_and_ends_on_the_page_it_sees(monkeypatch):
    """Two more exits, then the result is reported as it is - never an endless retry."""
    session = _bare_session()
    calls = {"act": 0}
    monkeypatch.setattr(browse, "_rotate_tor_exit", lambda *a, **k: False)

    def fake_act(req, notes, started):
        calls["act"] += 1
        return {"ok": True, "captcha": {"present": True}, "title": "Just a moment..."}

    session._act = fake_act
    session.restart = lambda notes: session
    result = session.execute({"action": "open", "url": "https://www.armorcode.com/blog/x"})
    assert calls["act"] == browse.MAX_EXITS
    assert result["title"] == "Just a moment..."
    assert [note.split("(")[0].strip() for note in session.recovery_notes][-1].startswith(
        "www.armorcode.com was still unreadable")


def test_going_direct_can_be_refused_entirely(monkeypatch):
    """With the fallback disabled a blocked site fails, which is the privacy-first choice."""
    monkeypatch.setenv("BROWSE_NO_DIRECT_FALLBACK", "1")
    session = _bare_session()
    calls = {"act": 0}

    def fake_act(req, notes, started):
        calls["act"] += 1
        raise RuntimeError("Page.goto: NS_ERROR_UNKNOWN_HOST")

    session._act = fake_act
    session.restart = lambda notes: session
    monkeypatch.setattr(browse, "_rotate_tor_exit", lambda *a, **k: True)
    with pytest.raises(RuntimeError):
        session.execute({"action": "open", "url": "https://www.armorcode.com/blog/x"})
    assert calls["act"] == 2                   # the exit and one fresh-circuit retry, no more
    assert session.proxy_preference == "http"  # never switched to "off"


def test_a_page_that_never_finishes_loading_still_reports_what_it_has():
    """A throttled exit must not turn a half-loaded page into "the site is unreachable"."""
    session = _bare_session()
    page = _SlowPage()
    session.page = page
    session._act = browse.Session._act.__get__(session, browse.Session)
    result = session._act({"action": "open", "url": "https://www.armorcode.com/blog/x",
                           "timeout_ms": 3000}, [], 0.0)
    assert result["ok"] is True
    assert result["title"] == "Just a moment..."
    assert any("did not finish loading" in note for note in result["notes"])
    assert "captcha" in result


class _SlowPage:
    """A page whose navigation times out but whose document is already readable."""

    url = "https://www.armorcode.com/blog/x"

    def set_default_timeout(self, value):
        pass

    def goto(self, url, wait_until="load", timeout=None):
        raise TimeoutError(f"Page.goto: Timeout {timeout}ms exceeded")

    def wait_for_timeout(self, value):
        pass

    def title(self):
        return "Just a moment..."

    def evaluate(self, script, *args):
        if "innerText" in script:
            return "Just a moment... checking your browser"
        return []

    def query_selector(self, selector):
        return object()

    def is_closed(self):
        return False


def test_the_error_kind_for_a_plain_timeout_is_unchanged():
    assert browse._is_timeout(TimeoutError("Page.goto: Timeout 25000ms exceeded")) is True
    assert browse._is_dns_error(TimeoutError("Page.goto: Timeout 25000ms exceeded")) is False


def test_the_exit_can_be_pinned_or_disabled_for_a_diagnosis(ports, monkeypatch):
    ports["open"] = {9050, 8118}
    monkeypatch.setenv("BROWSE_PROXY", "off")
    assert browse._browse_proxy([]) == {}
    monkeypatch.setenv("BROWSE_PROXY", "socks")
    assert browse._browse_proxy([]) == {"server": "socks5://127.0.0.1:9050"}
    monkeypatch.setenv("BROWSE_PROXY", "http")
    assert browse._browse_proxy([]) == {"server": "http://127.0.0.1:8118"}


@pytest.mark.asyncio
async def test_a_page_fetched_outside_the_privacy_layer_says_so():
    """A direct fetch is a different privacy situation, so the result declares it."""
    from blackthorn.tools import security as sec

    reply = ('{"ok": true, "action": "open", "title": "Article", "final_url": "https://x.example/",'
             ' "status": 200, "text": "body", "links": [], "exit": "direct", "notes": []}')

    class Computer:
        async def call(self, path, payload=None, *, method="POST", timeout=90.0, idempotent=True):
            if path == "/computer/write_file":
                return {"ok": True, "path": payload["path"], "bytes": 1}
            if "test -s" in str(payload.get("command") or ""):
                return {"ok": True, "exit_code": 0, "output": "present"}
            return {"ok": True, "exit_code": 0, "output": reply}

    class Ctx:
        computer = Computer()
        settings = type("S", (), {"tool_result_chars": 4000})()

    sec._BROWSE_SYNCED.clear()
    result = await sec.browse({"action": "open", "url": "https://x.example/"}, Ctx())
    assert result.ok, result.content
    assert "fetched outside the privacy layer" in result.content
    assert result.data["exit"] == "direct"


def test_a_stale_page_is_never_reported_as_the_requested_one():
    """Timing out on a navigation must not hand back the site that was already on screen."""
    session = _bare_session()
    session.page = _StalePage()
    with pytest.raises(TimeoutError):
        session._act({"action": "open", "url": "https://pentest-tools.com/x", "timeout_ms": 3000},
                     [], 0.0)


class _StalePage(_SlowPage):
    url = "https://www.armorcode.com/blog/old"

    def title(self):
        return "Sorry, you have been blocked"


def test_the_last_rung_of_the_ladder_really_goes_direct(ports):
    """'off' must mean no proxy: launching with the HTTP proxy again is the same failure twice."""
    ports["open"] = {9050, 8118}
    notes: list = []
    assert browse._browse_proxy(notes, prefer="off") == {}
    assert any("going out directly" in note for note in notes)


def test_the_failure_says_what_the_privacy_layer_could_do(ports, monkeypatch):
    """A dead layer and a dead site look identical from the browser, so say which it was."""
    ports["open"] = {9050, 8118}
    ports["canary"] = False
    ports["http_canary"] = False
    monkeypatch.setattr(browse, "_tor_command", lambda *a, **k: [b"250-status/circuit-established=0\r\n"])
    report = browse._layer_report()
    assert "tor socks 9050 cannot resolve" in report
    assert "http proxy 8118 refused a tunnel" in report
    assert "tor circuits not established" in report


def test_the_report_names_a_closed_port_instead_of_guessing(ports, monkeypatch):
    ports["open"] = set()
    monkeypatch.setattr(browse, "_tor_command", lambda *a, **k: None)
    report = browse._layer_report()
    assert "9050 closed" in report


@pytest.mark.parametrize("result", [
    {"captcha": {"present": True}},
    {"status": 403, "text": "Sorry, you have been blocked"},
    {"status": 200, "text": "Just a moment..."},
])
def test_a_wall_from_the_site_counts_as_a_refused_exit(result):
    assert browse._blocked_response(result) is True


def test_a_real_page_is_not_a_wall():
    assert browse._blocked_response({"status": 200, "text": "NemesIIS: Pre-Auth RCE in Microsoft IIS"}) is False


def test_a_back_cloudflare_403_moves_down_the_ladder(monkeypatch):
    """The block page is an answer from the exit's address, not from the site."""
    session = _bare_session()
    calls = {"act": 0}
    monkeypatch.setattr(browse, "_rotate_tor_exit", lambda *a, **k: True)

    def fake_act(req, notes, started):
        calls["act"] += 1
        if calls["act"] == 1:
            return {"ok": True, "status": 403, "title": "Attention Required! | Cloudflare",
                    "text": "Sorry, you have been blocked"}
        return {"ok": True, "status": 200, "title": "The article", "text": "real content"}

    session._act = fake_act
    session.restart = lambda notes: session
    result = session.execute({"action": "open", "url": "https://www.armorcode.com/blog/x"})
    assert result["title"] == "The article"
    assert calls["act"] == 2
