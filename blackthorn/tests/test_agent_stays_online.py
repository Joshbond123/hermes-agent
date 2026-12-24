"""A closed privacy gate is repaired by the command that finds it, and a browser never starts offline.

Reproduced on the live computer: a browser started while the gate was closed ran in a namespace without a
network. It answered every page with NS_ERROR_UNKNOWN_HOST for as long as it lived, beside a computer
whose own network worked. And a shell command that found the gate closed never tried to open it.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import socket
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from blackthorn import openhands_computer as computer_module
from blackthorn.openhands_computer import OpenHandsComputer, OpenHandsError
from blackthorn.tools import security

ASSETS = Path(__file__).resolve().parents[1] / "computer_assets"
spec = importlib.util.spec_from_file_location("browse_online", ASSETS / "browse.py")
browse = importlib.util.module_from_spec(spec)
spec.loader.exec_module(browse)


# ---------------------------------------------------------------------------- the gate
class Shell:
    def __init__(self):
        self.commands = []

    async def exec(self, command, timeout=60, **_kwargs):
        self.commands.append(command)
        return {"exit_code": 0, "stdout": "done", "stderr": "", "output": "done"}


class Privacy:
    """A layer whose probe and repair answer what the test says."""

    def __init__(self, repaired=True, takes=0.0):
        self.repaired, self.takes, self.repairs, self.quarantines = repaired, takes, 0, 0

    async def enforce(self, _shell):
        self.repairs += 1
        await asyncio.sleep(self.takes)
        return {"ok": self.repaired, "reason": "verified" if self.repaired else "tunnel is down", "state": {}}

    async def quarantine(self, _shell):
        self.quarantines += 1


@pytest.fixture
def machine():
    def build(privacy, ready=False):
        computer = OpenHandsComputer(None, None, privacy=privacy)
        computer._shell, computer._state, computer._boot, computer._netns_ok = Shell(), "ON", "boot-1", True
        computer._privacy_required, computer._privacy_ready = True, ready
        computer._privacy_checked_at = time.time()
        return computer
    return build


def isolated(command: str) -> bool:
    return "unshare -n" in command


async def run(computer, command="curl https://example.com", **extra):
    await computer.call("/computer/exec", {"command": command, "timeout_seconds": 20, **extra})
    return computer._shell.commands[-1]


async def test_a_command_that_finds_the_gate_closed_opens_it_and_gets_the_network(machine):
    computer = machine(Privacy())
    assert not isolated(await run(computer))
    assert computer.privacy.repairs == 1 and computer._privacy_ready


async def test_a_gate_that_stays_closed_still_isolates_the_command(machine):
    """The privacy rule is unchanged: without a passing proof a command gets no network."""
    computer = machine(Privacy(repaired=False))
    for _ in range(4):
        assert isolated(await run(computer))
    assert computer.privacy.repairs == 1, "one repair, not one before every command"
    assert computer.privacy.quarantines == 1


async def test_the_wait_is_bounded_and_the_repair_goes_on_after_it(machine, monkeypatch):
    monkeypatch.setattr(OpenHandsComputer._reopen_gate, "__defaults__", (0.05,))
    computer = machine(Privacy(takes=0.4))
    started = time.monotonic()
    assert isolated(await run(computer)) and time.monotonic() - started < 0.35
    late = time.monotonic()
    assert isolated(await run(computer)) and time.monotonic() - late < 0.05, "later commands do not wait again"
    await asyncio.sleep(0.5)
    assert computer._privacy_ready and not isolated(await run(computer))
    assert computer.privacy.repairs == 1


async def test_commands_that_arrive_together_share_one_repair(machine):
    computer = machine(Privacy(takes=0.1))
    await asyncio.gather(*(run(computer) for _ in range(5)))
    assert computer.privacy.repairs == 1
    assert not any(isolated(command) for command in computer._shell.commands)


async def test_a_command_that_needs_the_network_is_refused_rather_than_run_without_one(machine):
    computer = machine(Privacy(repaired=False))
    with pytest.raises(OpenHandsError) as refused:
        await run(computer, "start the browser", network=True)
    assert refused.value.code == "privacy_blocked"
    assert not computer._shell.commands


# ---------------------------------------------------------------------------- the tool
class ToolComputer:
    def __init__(self, blocked=False):
        self.calls, self.blocked, self.started = [], blocked, False

    async def call(self, path, payload, **_kwargs):
        self.calls.append((path, payload))
        await asyncio.sleep(0)
        command = payload.get("command", "")
        if self.blocked and payload.get("network"):
            raise OpenHandsError("privacy_blocked", "External network access is blocked")
        if "browse.py serve" in command:
            self.started = True
        if "browse.py send" not in command:
            return {"ok": True, "output": "present"}
        answer = ({"ok": True, "action": "open", "title": "T", "final_url": "https://a.test/", "status": 200,
                   "text": "body", "links": [], "exit": "http://127.0.0.1:8118"} if self.started else
                  {"ok": False, "error_kind": "no_session", "error": "no live browser session"})
        return {"ok": True, "output": json.dumps(answer)}


def context(computer):
    return SimpleNamespace(computer=computer, settings=SimpleNamespace(tool_result_chars=4000))


@pytest.fixture
def quick(monkeypatch):
    real = asyncio.sleep
    monkeypatch.setattr(security.asyncio, "sleep", lambda _seconds: real(0))


async def test_the_browser_is_started_and_used_only_with_a_network(quick):
    computer = ToolComputer()
    result = await security.browse({"action": "open", "url": "https://a.test/"}, context(computer))
    assert result.ok, result.content
    browser_calls = [p for _, p in computer.calls if "browse.py serve" in p.get("command", "")
                     or "browse.py send" in p.get("command", "")]
    assert len(browser_calls) >= 3 and all(p.get("network") is True for p in browser_calls)


async def test_pages_asked_for_together_share_one_browser(quick):
    computer = ToolComputer()
    results = await asyncio.gather(*(security.browse({"action": "open", "url": f"https://a.test/{n}"}, context(computer))
                                     for n in range(4)))
    assert all(result.ok for result in results)
    assert sum("browse.py serve" in p.get("command", "") for _, p in computer.calls) == 1


async def test_a_closed_gate_is_reported_as_what_it_is(quick):
    computer = ToolComputer(blocked=True)
    result = await security.browse({"action": "open", "url": "https://a.test/"}, context(computer))
    assert not result.ok and result.data["kind"] == "privacy_blocked"
    assert "privacy layer is being repaired" in result.content + result.summary + str(result.error or "")
    assert not computer.started


async def test_an_old_failure_in_the_log_does_not_fail_the_next_start(quick):
    computer = ToolComputer()
    await security.browse({"action": "open", "url": "https://a.test/"}, context(computer))
    start = next(p["command"] for _, p in computer.calls if "browse.py serve" in p.get("command", ""))
    assert f"> {security.BROWSE_LOG} 2>&1" in start and f">> {security.BROWSE_LOG}" not in start


# ---------------------------------------------------------------------------- the browser
@pytest.fixture
def layer(monkeypatch, tmp_path):
    """A machine with the privacy layer, where the test decides which proxies carry a request."""
    status = tmp_path / "status.json"
    status.write_text("{}")
    state = {"open": set(), "works": set()}
    monkeypatch.setattr(browse, "LAYER_FILES", (str(status),))
    monkeypatch.setattr(browse, "_port_open", lambda port: port in state["open"])
    monkeypatch.setattr(browse, "_http_canary", lambda port, *a, **k: port in state["works"])
    monkeypatch.setattr(browse, "_socks_canary", lambda port, *a, **k: port in state["works"])
    monkeypatch.setattr(browse, "_rotate_tor_exit", lambda: False)
    clock = {"now": 0.0}
    monkeypatch.setattr(browse.time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(browse.time, "sleep", lambda s: clock.__setitem__("now", clock["now"] + s))
    state["clock"] = clock
    return state


def test_with_the_privacy_layer_the_browser_waits_and_never_goes_out_without_it(layer):
    with pytest.raises(browse.PrivacyLayerDown) as down:
        browse._browse_proxy([])
    assert browse._failure_kind(down.value) == "privacy_layer"
    assert "nothing was sent without it" in str(down.value)
    assert browse._direct_fallback_allowed() is False


def test_a_layer_that_is_still_starting_is_used_as_soon_as_it_answers(layer, monkeypatch):
    def sleep(seconds):
        layer["clock"]["now"] += seconds
        if layer["clock"]["now"] >= 20:
            layer["open"], layer["works"] = {8118}, {8118}
    monkeypatch.setattr(browse.time, "sleep", sleep)
    assert browse._browse_proxy([]) == {"server": "http://127.0.0.1:8118"}


class Exits(browse.Session):
    """A session whose page answers from a script, one entry per exit."""

    def __init__(self, answers):
        super().__init__({}, [])
        self.answers, self.restarts, self.proxy = list(answers), 0, {"server": "http://127.0.0.1:8118"}

    alive = True

    def restart(self, notes):
        self.restarts += 1
        return self

    def _act(self, req, notes, started):
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return {"ok": True, "notes": notes, **answer}


REFUSED = {"status": 403, "text": "Attention Required! | Cloudflare", "title": "Attention Required!"}


def test_a_site_that_turns_every_exit_away_is_reported_as_that_site(layer):
    session = Exits([REFUSED, RuntimeError("Page.goto: NS_ERROR_UNKNOWN_HOST")])
    result = session.execute({"action": "open", "url": "https://walled.test/"})
    assert result["ok"] and result["status"] == 403 and result["exit"] == "http://127.0.0.1:8118"
    assert any("the site gave on the first one" in note for note in result["notes"])


def test_the_next_page_starts_at_the_top_of_the_ladder(layer):
    session = Exits([REFUSED, {"status": 200, "text": "hello", "title": "ok"}, {"status": 200, "text": "b"}])
    assert session.execute({"action": "open", "url": "https://a.test/"})["status"] == 200
    assert session.restarts == 1 and session.proxy_preference is None


def test_a_name_that_does_not_exist_is_not_called_a_network_failure(layer, monkeypatch):
    def lookup(host, *_args, **_kwargs):
        raise socket.gaierror(socket.EAI_NONAME if host == "typo.test" else socket.EAI_AGAIN, "no")
    monkeypatch.setattr(browse.socket, "getaddrinfo", lookup)
    page = SimpleNamespace(goto=lambda *a, **k: (_ for _ in ()).throw(RuntimeError("NS_ERROR_NET_RESET")))
    with pytest.raises(browse.NoSuchHost) as missing:
        browse._navigate(page, "https://typo.test/x", 5000, [])
    assert browse._failure_kind(missing.value) == "no_such_host"
    with pytest.raises(RuntimeError, match="NET_RESET"):
        browse._navigate(page, "https://slow.test/x", 5000, [])      # "ask again later" is not "no such name"


def test_a_package_installed_after_the_start_can_be_imported(monkeypatch, tmp_path):
    """The first start on a new computer installed the browser and then could not import it."""
    import site
    base = tmp_path / "new" / ".local"
    monkeypatch.setattr(browse, "PERSISTENT_PYTHON", str(base))
    monkeypatch.delenv("PYTHONUSERBASE", raising=False)
    monkeypatch.setattr(sys, "path", list(sys.path))
    for name in ("USER_BASE", "USER_SITE"):
        monkeypatch.setattr(site, name, getattr(site, name))
    base.parent.mkdir()
    browse._use_persistent_python()
    assert browse.os.environ["PYTHONUSERBASE"] == str(base)
    packages = Path(site.getusersitepackages())
    assert packages.is_relative_to(base)
    packages.mkdir(parents=True)
    (packages / "installed_late_zz.py").write_text("x = 1\n")
    assert importlib.util.find_spec("installed_late_zz") is None
    browse._see_new_packages()
    assert importlib.util.find_spec("installed_late_zz") is not None
    monkeypatch.delenv("PYTHONUSERBASE")


def test_the_browser_package_is_pinned_and_its_renamed_wrapper_is_replaced(monkeypatch, tmp_path):
    """0.5.11 downloads its browser to another folder, so a new computer never got a working one."""
    pin = browse.CAMOUFOX_PACKAGE
    assert pin == "camoufox==0.5.9" and not browse._is_renamed_wrapper("0.5.9") and not browse._is_renamed_wrapper("")
    assert browse._is_renamed_wrapper("0.5.11") and browse._is_renamed_wrapper("0.6.0") and not browse._is_renamed_wrapper("0.5.9b6")
    for name in ("bootstrap.sh", "install_stack.py"):
        assert "'camoufox[geoip]==0.5.9'" in (ASSETS / name).read_text()
    cache = tmp_path / "cache"
    binary = cache / "camoufox" / "browsers" / "official" / "camoufox-bin"
    binary.parent.mkdir(parents=True)
    binary.write_bytes(b"installed")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("BLACKTHORN_BROWSER_CACHE", str(cache))
    monkeypatch.setenv("BLACKTHORN_BROWSER_TMP", str(cache))
    monkeypatch.delenv("BLACKTHORN_BROWSER_NO_BOOTSTRAP", raising=False)
    monkeypatch.setattr(importlib.util, "find_spec", lambda name: object())
    monkeypatch.setattr(browse, "_missing_libs", lambda binary: [])
    monkeypatch.setattr(browse, "_camoufox_version", lambda: "0.5.11")
    ran = []
    monkeypatch.setattr(browse, "_run", lambda command, timeout, env=None: ran.append(command) or SimpleNamespace(returncode=0, stdout="", stderr=""))
    browse._ensure_runtime([])
    assert len(ran) == 1 and ran[0][1:4] == ["-m", "pip", "install"] and ran[0][-1] == pin


def test_a_failed_install_does_not_hold_back_a_browser_that_is_there(monkeypatch, tmp_path):
    cache = tmp_path / "cache"
    marker = tmp_path / "failed.json"
    marker.write_text(json.dumps({"at": int(time.time()), "reason": "camoufox browser download failed"}))
    monkeypatch.setattr(browse, "BROWSER_FAILED_MARKER", str(marker))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("BLACKTHORN_BROWSER_CACHE", str(cache))
    monkeypatch.setenv("BLACKTHORN_BROWSER_TMP", str(cache))
    monkeypatch.delenv("BLACKTHORN_BROWSER_NO_BOOTSTRAP", raising=False)
    monkeypatch.setattr(importlib.util, "find_spec", lambda name: object())
    monkeypatch.setattr(browse, "_missing_libs", lambda binary: [])
    monkeypatch.setattr(browse, "_run", lambda *_a, **_k: pytest.fail("nothing is missing"))
    with pytest.raises(RuntimeError, match="retrying automatically"):
        browse._ensure_runtime([])                       # nothing is there yet: the pause holds
    binary = cache / "camoufox" / "browsers" / "official" / "camoufox-bin"
    binary.parent.mkdir(parents=True)
    binary.write_bytes(b"installed")
    browse._ensure_runtime([])


class Daemon:
    """The real ``serve`` loop around a session that needs no browser."""

    def __init__(self, monkeypatch, path):
        self.path, self.states = str(path), []
        daemon = self

        class FakeSession:
            storage, alive, recovery_notes = "", True, []

            def __init__(self, *_args):
                pass

            def start(self):
                return self

            def execute(self, req):
                return {"ok": True, "action": req.get("action")}

            def save_state(self):
                daemon.states.append("saved")

            def teardown(self):
                daemon.states.append("closed")

        monkeypatch.setattr(browse, "Session", FakeSession)
        monkeypatch.setattr(browse, "_write_ready_marker", lambda notes: None)
        monkeypatch.setattr(browse, "out", lambda obj: None)
        self.thread = threading.Thread(target=browse.serve, args=(self.path, 30, {}), daemon=True)
        self.thread.start()
        for _ in range(100):
            if browse.send(self.path, {"action": "status"}).get("ok"):
                return
            time.sleep(0.05)
        raise AssertionError("the session did not start")


def test_a_browser_from_another_network_leaves_and_is_replaced(monkeypatch, tmp_path):
    daemon = Daemon(monkeypatch, tmp_path / "s.sock")
    assert browse.send(daemon.path, {"action": "status"})["ok"]
    monkeypatch.setattr(browse, "_session_identity", lambda: "net:[4026532634] same-code")
    reply = browse.send(daemon.path, {"action": "open"})
    assert reply["error_kind"] == "no_session", "the tool starts a new session on this answer"
    assert not Path(daemon.path).exists(), "the socket is free before the caller hears about it"
    Path(daemon.path).write_text("the next session's socket")
    daemon.thread.join(10)
    assert not daemon.thread.is_alive() and daemon.states == ["saved", "closed"]
    assert Path(daemon.path).exists(), "leaving late must not remove the next session's socket"


def test_a_browser_that_an_older_version_left_in_an_empty_network_is_dismissed(monkeypatch, tmp_path):
    """It knows nothing of the check above, so the kernel is asked where it lives."""
    daemon = Daemon(monkeypatch, tmp_path / "s.sock")
    assert browse._peer_elsewhere(SimpleNamespace(getsockopt=lambda *_a: b"\1\0\0\0" + b"\0" * 8)) in (0, 1)
    monkeypatch.setattr(browse, "_peer_elsewhere", lambda client: 2 ** 30)      # no such process: gone at once
    reply = browse.send(daemon.path, {"action": "open", "url": "https://a.test/"})
    assert reply["error_kind"] == "no_session"
    daemon.thread.join(10)
    assert not daemon.thread.is_alive() and daemon.states[-1] == "closed"


def test_the_toolset_check_and_the_installer_agree_on_names():
    """They did not, for two tools, so a complete toolset was "repaired" with apt every ten minutes."""
    from blackthorn.computer_tools import REQUIRED_BINARIES
    script = (ASSETS / "tools" / "provision.sh").read_text()
    listed = script[script.index("\nbinaries() {"):].split("for t in ", 1)[1].split(";", 1)[0].split()
    assert set(REQUIRED_BINARIES) <= set(listed)
    assert "ripgrep) command -v rg " in script


# ---------------------------------------------------------------------------- what the panel says
def dns_line(**watch):
    from blackthorn.privacy import PrivacyManager
    data = {"dns": "127.0.0.1:5353", "dns_relay": "up", "exit_hop": "up", "exit_hop_ip": "",
            "watchdog": {"fresh": True, "same_boot": True, "dns_local": True, "dns_resolves": True, **watch}}
    return {c["name"]: c for c in PrivacyManager._components(PrivacyManager.__new__(PrivacyManager), data, {})}


def test_the_dns_line_says_what_was_measured():
    assert dns_line()["DNS"] == {"name": "DNS", "status": "VERIFIED", "detail": "answered through Tor, all record types"}
    slow = dns_line(dns_resolves=False)["DNS"]
    assert slow["status"] == "NOT VERIFIED" and "stay inside Tor" in slow["detail"]
    assert dns_line(dns_local=False)["DNS"]["status"] == "FAILED"


def test_a_chain_that_ends_at_tor_is_not_shown_as_a_failure():
    assert dns_line()["Exit hop (proxy)"]["status"] == "ACTIVE"
