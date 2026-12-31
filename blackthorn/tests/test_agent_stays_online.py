"""A closed privacy gate is repaired by the command that finds it, and a browser never starts offline.

Reproduced on the live computer: a browser started while the gate was closed ran in a namespace without a
network. It answered every page with NS_ERROR_UNKNOWN_HOST for as long as it lived, beside a computer
whose own network worked. And a shell command that found the gate closed never tried to open it.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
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


async def test_a_browser_that_dies_while_it_starts_is_started_again_at_once(quick):
    """A restarted computer took the starting browser with it; seven minutes were spent waiting for it."""
    class Machine(ToolComputer):
        def __init__(self, dies):
            super().__init__()
            self.dies, self.processes, self.polls = dies, [], 0

        async def call(self, path, payload, **kwargs):
            command = payload.get("command", "")
            if "browse.py serve" in command:
                lives = len(self.processes) >= self.dies
                process = subprocess.Popen(["bash", "-c", "exec -a 'python3 browse.py serve' sleep 60"])
                self.processes.append(process)
                await asyncio.to_thread(time.sleep, 0.2)      # until the shell has become the browser
                if not lives:
                    process.kill()
                    process.wait()
                await super().call(path, payload, **kwargs)
                self.started = lives and len(self.processes) > 1
                return {"ok": True, "output": f"started pid={process.pid}"}
            if "tail -c" in command:
                self.polls += 1
                if self.polls > 3:
                    self.started = True                       # a browser that is alive gets its time
                done = subprocess.run(["bash", "-c", command], capture_output=True, text=True)
                return {"ok": True, "output": done.stdout}
            return await super().call(path, payload, **kwargs)

    for dies, launches in ((0, 1), (1, 2), (5, 2)):
        computer = Machine(dies)
        try:
            result = await security.browse({"action": "open", "url": "https://a.test/"}, context(computer))
            assert len(computer.processes) == launches
            assert result.ok is (dies < 2), result.content
            assert dies < 2 or "ended while it was starting" in result.content + str(result.error or "") + result.summary
            assert computer.polls <= 4
        finally:
            for process in computer.processes:
                process.kill()
                process.wait()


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


@pytest.mark.parametrize("shell", ["sh", "bash"])
def test_a_command_gets_its_proxy_in_every_shell_and_no_false_alarm(tmp_path, shell):
    """The sandbox runs /bin/sh. The proxy test only worked in bash, so a healthy chain was "down"."""
    from blackthorn.privacy import PrivacyManager
    listener = socket.create_server(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    (tmp_path / "proxy.env").write_text(f"export HTTP_PROXY=http://127.0.0.1:{port}\n")
    prefix = PrivacyManager.env_prefix().replace("/workspace/privacy", str(tmp_path)).replace("8118", str(port))

    def run(command):
        began = time.monotonic()
        env = {k: v for k, v in os.environ.items() if "proxy" not in k.lower()}
        done = subprocess.run([shell, "-c", prefix + command], capture_output=True, text=True, env=env)
        return done, time.monotonic() - began

    done, took = run("echo proxy=$HTTP_PROXY; ls /nonexistent")
    assert done.stdout.strip() == f"proxy=http://127.0.0.1:{port}"
    assert done.returncode != 0 and "blackthorn" not in done.stderr, done.stderr
    assert took < 2, "a healthy chain costs no waiting"
    listener.close()
    done, _ = run("echo proxy=$HTTP_PROXY; false")
    assert done.stdout.strip() == "proxy=" and "the privacy chain is down" in done.stderr


def test_no_proxy_setting_needs_an_optional_package():
    """httpx, and every API client built on it, refuses to start with a socks address it cannot use."""
    source = (ASSETS / "privacy" / "privacy.sh").read_text()
    body = source.split("write_proxy_env() {", 1)[1].split("\n}\n", 1)[0]
    assert "socks" not in "\n".join(line for line in body.splitlines() if not line.strip().startswith("#"))
    assert "export ALL_PROXY=$http" in body and "export all_proxy=$http" in body


def test_the_packages_of_the_layer_are_kept_for_the_next_restart():
    """docker-clean empties apt's archive folder after each install, before the copy was made."""
    source = (ASSETS / "privacy" / "privacy.sh").read_text()
    assert "Dir::Cache::archives=$fetched" in source
    assert "cp -n /var/cache/apt/archives" not in source
    assert "bind9-dnsutils" in source, "dig is there as soon as the network is"


def test_the_agents_commands_run_in_bash():
    async def main():
        class Shell:
            async def exec(self, command, timeout=60):
                done = subprocess.run(["sh", "-c", command], capture_output=True, text=True)
                return {"exit_code": done.returncode, "stdout": done.stdout, "stderr": done.stderr, "output": done.stdout}

        computer = OpenHandsComputer(None, None, privacy=None)
        computer._shell, computer._state, computer._privacy_ready = Shell(), "ON", True
        result = await computer._dispatch("/computer/exec", {
            "command": "a=(one two); [[ ${a[1]} == two ]] && echo \"it's {1..3}\" {1..3}; (exit 7)"}, 30)
        assert result["stdout"].strip() == "it's {1..3} 1 2 3" and result["exit_code"] == 7

    asyncio.run(main())




class Machine:
    """A sandbox that was restarted from outside: it answers only to its new key."""

    def __init__(self, status="RUNNING"):
        self.key, self.status, self.commands, self.looked_up = "new", status, [], 0

    async def find(self, sid):
        self.looked_up += 1
        return {"id": sid, "status": self.status, "session_api_key": self.key,
                "exposed_urls": [{"name": "AGENT_SERVER", "url": "https://agent.example"}]}

    async def answer(self, request):
        if request.headers["X-Session-API-Key"] != self.key:
            return httpx.Response(401)
        if request.url.path == "/server_info":
            return httpx.Response(200, json={})
        self.commands.append(json.loads(request.content)["command"])
        return httpx.Response(200, json={"exit_code": 0, "stdout": "fine", "stderr": ""})


class SwallowingPrivacy:
    """Like the real manager: every error becomes "the check failed"."""

    kill_switch = True

    def __init__(self, protected=True):
        self.protected, self.applied = protected, 0

    async def check(self, shell):
        try:
            await shell.exec("probe")
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "detail": type(exc).__name__}
        return {"ok": self.protected, "detail": "" if self.protected else "kill switch absent"}

    async def status(self, shell):
        try:
            await shell.exec("status")
        except Exception:  # noqa: BLE001
            return {"ready": False, "error": "unreadable"}
        return {"ready": self.protected}

    async def enforce(self, shell):
        try:
            await shell.exec("apply")
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "reason": f"privacy recovery failed: {exc}", "state": {}}
        self.protected, self.applied = True, self.applied + 1
        return {"ok": True, "reason": "recovered and verified", "state": {"ready": True}}

    async def quarantine(self, shell):
        await shell.exec("quarantine")


def _restarted(machine, privacy):
    from blackthorn import openhands_computer as oc
    http = httpx.AsyncClient(transport=httpx.MockTransport(machine.answer))
    computer = oc.OpenHandsComputer(http, machine, privacy=privacy)
    computer._sandbox_id, computer._state, computer._privacy_ready = "sb", "ON", True
    # These cases exercise the protected-mode recovery gate, not the new direct default.
    computer._privacy_required = True
    computer._shell = oc.SandboxShell(http, "https://agent.example", "old")
    return computer


def test_the_watchdog_finds_the_new_key_of_a_restarted_computer():
    async def main():
        machine, privacy = Machine(), SwallowingPrivacy(protected=False)
        computer = _restarted(machine, privacy)
        result = await computer.privacy_watchdog()
        assert result["ok"] is True, result
        assert computer._shell.key == "new" and privacy.applied == 1
        assert computer._privacy_ready is True and computer.tools_due is True
        assert machine.looked_up == 1, "one restart, one question"
        assert (await computer.privacy_watchdog())["ok"] and machine.looked_up == 1

    asyncio.run(main())


def test_waiting_for_tools_lets_other_work_run_and_ends_early_only_on_a_running_computer():
    async def main():
        computer = _restarted(Machine(), SwallowingPrivacy())
        computer.tools_due = True
        began = time.monotonic()
        await computer.wait_for_tools(60, step=0.01)
        assert time.monotonic() - began < 5
        computer._shell, computer._state, ticks = None, "OFF", []

        async def tick():
            while True:
                ticks.append(1)
                await asyncio.sleep(0.01)

        other = asyncio.create_task(tick())
        await computer.wait_for_tools(0.2, step=0.02)
        other.cancel()
        assert len(ticks) > 3, "the wait must hand the loop over"
        assert await computer.ensure_tools() == {} and computer.tools_due is True

    asyncio.run(main())


def test_a_new_key_never_opens_the_network_by_itself():
    async def main():
        machine, privacy = Machine(), SwallowingPrivacy(protected=False)
        computer = _restarted(machine, privacy)
        assert (await computer._privacy_check())["ok"] is False
        assert computer._shell.key == "new" and computer._privacy_ready is False
        # A command that the old key was refused for is not repeated on the bare machine either.
        computer = _restarted(machine, privacy)
        machine.commands.clear()
        with pytest.raises(OpenHandsError):
            await computer._dispatch("/computer/exec", {"command": "curl example.com"}, 30)
        assert machine.commands == []

    asyncio.run(main())


def test_a_computer_paused_from_outside_is_let_go():
    async def main():
        machine = Machine(status="PAUSED")
        computer = _restarted(machine, SwallowingPrivacy())
        result = await computer.privacy_watchdog()
        assert result["ok"] is False and computer._shell is None and computer._state == "OFF"
        assert computer._privacy_ready is False

    asyncio.run(main())


def test_a_replaced_container_is_a_new_boot_on_the_same_kernel():
    async def main():
        computer = _restarted(Machine(), SwallowingPrivacy())
        seen = []
        for start in ("8194569", "9001234"):
            class Shell:
                async def exec(self, command, timeout=20):
                    return {"stdout": f"ee0d2a43-a001.{start}\n", "exit_code": 0}
            computer._shell = Shell()
            seen.append(await computer._boot_id())
        assert seen[0] != seen[1] and all(x.startswith("ee0d2a43-a001") for x in seen)

    asyncio.run(main())


def test_the_app_and_the_machine_name_a_start_alike():
    """A status file is trusted when both give the same name; two spellings would re-apply for ever."""
    from blackthorn.privacy import BOOT_ID_CMD
    source = (ASSETS / "privacy" / "privacy.sh").read_text()
    function = "boot_id() {" + source.split("\nboot_id() {", 1)[1].split("\n}\n", 1)[0] + "\n}\nboot_id"
    app = subprocess.run(["sh", "-c", BOOT_ID_CMD], capture_output=True, text=True).stdout
    machine = subprocess.run(["bash", "-c", function], capture_output=True, text=True).stdout
    kernel, _, start = app.strip().rpartition(".")
    assert app == machine and kernel and start.isdigit()
    assert source.count("/proc/sys/kernel/random/boot_id") == 1, "every report asks the one function"


@pytest.mark.parametrize("detail,measured", [
    ("tor socket closed\nwireproxy socket closed\ntor is not running\nkill switch absent", False),
    ("the proxies are listening but no request passed through them", True),
])
def test_a_dead_layer_is_rebuilt_without_a_leak_test_first(monkeypatch, detail, measured):
    """The leak test waited minutes for a tunnel nobody was starting, and held the rebuild's lock."""
    from blackthorn.privacy import PrivacyManager
    manager, order = PrivacyManager(), []

    async def status(shell):
        return {"applied": True, "ok": True, "verified": False, "ready": "rebuilt" in order, "profile_matches": True}

    async def check(shell):
        return {"ok": False, "detail": detail}

    async def measure(shell, budget=None):
        order.append("measured")
        return {"ok": False, "error": "no answer"}

    async def ensure(shell):
        order.append("rebuilt")
        return {"ready": True}

    for name, value in (("status", status), ("check", check), ("_verify_while_settling", measure), ("ensure", ensure)):
        monkeypatch.setattr(manager, name, value)
    result = asyncio.run(manager.enforce(object()))
    assert result["ok"] is True
    assert order == (["measured", "rebuilt"] if measured else ["rebuilt"])


@pytest.mark.parametrize("address,dns", [
    ("10.2.0.2/32", "10.2.0.1"), ("10.2.0.2/32, 2a07:b944::2:2/128", "10.2.0.1, 2a07:b944::2:1"),
])
def test_the_machine_and_the_app_name_a_profile_alike(tmp_path, address, dns):
    from blackthorn.privacy import ASSET_DIR, PrivacyManager
    text = (ASSET_DIR / "privacy.sh").read_text()
    body = text[text.index("first_of() {"):text.index("# ---------------------------------------------------------------------------- binaries")]
    manager = PrivacyManager(proton_private_key="k" * 43 + "=", proton_peer_public_key="p" * 43 + "=",
                             proton_endpoint="149.22.82.55:51820", proton_address=address, proton_dns=dns)
    script = (f'STATE_DIR={tmp_path}; WP_CONF={tmp_path}/wp; TORRC={tmp_path}/torrc; KILL=1; MODE={manager.mode}\n'
              "log() { :; }; dead_guards() { :; }\nhash_text() { sha256sum | awk '{print $1}'; }\n"
              + body + "\nwrite_configs\n")
    done = subprocess.run(["bash", "-c", script], capture_output=True, text=True, env={**os.environ, **manager.profile})
    assert done.returncode == 0, done.stderr
    assert (tmp_path / "profile.id").read_text().strip() == manager.profile_id()
    assert "Address = 10.2.0.2/32\n" in (tmp_path / "wp").read_text()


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


def test_a_start_does_not_wait_for_the_toolset(monkeypatch):
    """Putting the packages back takes minutes; a restart held its answer and its lock for all of them."""
    async def main():
        monkeypatch.setattr(computer_module, "TOOLS_START_WAIT_S", 0.05)
        release, events = asyncio.Event(), []

        class Tools:
            async def ensure(self, shell, boot, force=False):
                events.append("installing")
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    events.append("cancelled")
                    raise
                events.append("installed")
                return {"ok": True, "skills": 900}

            async def replay(self, shell):
                events.append("replayed")
                return {}

            async def healthy(self, shell):
                raise AssertionError("no second check beside a running install")

        class Shell:
            async def exec(self, command, timeout=60):
                if "nmap" in command:
                    return {"exit_code": 127, "stdout": "", "output": "bash: line 1: nmap: command not found"}
                return {"exit_code": 0, "stdout": "fine", "output": "fine"}

        computer = OpenHandsComputer(None, None, privacy=None)
        computer._shell, computer._state, computer._boot, computer._privacy_ready = Shell(), "ON", "boot-1", True
        computer.tools = Tools()

        async def run(command):
            return await computer._dispatch("/computer/exec", {"command": command}, 30)

        await asyncio.wait_for(computer._start_tools(replay=True), 1)
        assert events == ["installing"] and (await computer.ensure_tools())["installing"] is True
        missing = await run("nmap -V")
        assert missing["exit_code"] == 127 and "still being installed" in missing["output"]
        assert (await run("echo fine"))["output"] == "fine"
        release.set()
        await computer._tools_task
        assert events == ["installing", "installed", "replayed"]
        assert "still being" not in (await run("nmap -V"))["output"]

        # the machine is replaced while its tools are being installed
        release.clear()
        await computer._start_tools()
        old = computer._tools_task
        await computer._start_tools()
        await asyncio.wait({old}, timeout=1)
        assert events[-3:].count("cancelled") == 1 and computer._tools_installing()
        computer._tools_task.cancel()

    asyncio.run(main())
