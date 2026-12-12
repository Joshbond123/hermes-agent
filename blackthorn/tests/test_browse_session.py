"""The agent must be able to *drive* the browser, not just photograph one page.

These tests cover the session daemon: one Camoufox instance kept alive so an agent can
open, click, type, read back, open tabs and evaluate JavaScript step by step, across
separate tool calls, without paying a browser start for each step.
"""
from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from threading import Thread

import pytest

from .test_camoufox_browser import HTML_INDEX, STUB, Handler
from http.server import HTTPServer

SCRIPT = Path(__file__).resolve().parent.parent / "computer_assets" / "browse.py"


@pytest.fixture(scope="module")
def site():
    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()


@pytest.fixture
def environment(tmp_path, monkeypatch):
    pkg = tmp_path / "stub" / "camoufox"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("__version__ = '0.4.11'\n")
    (pkg / "sync_api.py").write_text(STUB)
    cache = tmp_path / "home" / ".cache" / "camoufox" / "browsers"
    cache.mkdir(parents=True)
    (cache / "camoufox-bin").write_bytes(b"fake")
    monkeypatch.setenv("PYTHONPATH", str(tmp_path / "stub"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("BLACKTHORN_BROWSER_NO_BOOTSTRAP", "1")
    monkeypatch.setenv("FAKE_BROWSER_STATE", str(tmp_path / "state.json"))
    monkeypatch.setenv("FAKE_BROWSER_LAUNCHES", str(tmp_path / "launches.txt"))
    return tmp_path


def _b64(obj: dict) -> str:
    return base64.b64encode(json.dumps(obj).encode()).decode()


class Daemon:
    """A live ``browse.py serve`` process, exactly as the tool starts it."""

    def __init__(self, tmp_path: Path, env: dict, warm_url: str = "", idle: int = 60):
        self.socket = str(tmp_path / "browse.sock")
        options = _b64({"socket": self.socket, "idle": idle, "warm_url": warm_url})
        self.proc = subprocess.Popen([sys.executable, str(SCRIPT), "serve", options],
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                     env=env)
        self.ready = self._read_ready()
        self.env = env

    def _read_ready(self, timeout: float = 60.0) -> dict:
        deadline = time.time() + timeout
        while time.time() < deadline:
            line = self.proc.stdout.readline()
            if not line:
                break
            try:
                payload = json.loads(line)
            except ValueError:
                continue
            if payload.get("action") == "daemon_ready":
                return payload
        raise AssertionError("daemon never reported ready: " + str(self.proc.stderr.read()[-2000:]))

    def send(self, request: dict) -> dict:
        proc = subprocess.run([sys.executable, str(SCRIPT), "send", self.socket, _b64(request)],
                              capture_output=True, text=True, env=self.env, timeout=120)
        lines = [line for line in proc.stdout.strip().splitlines() if line.startswith("{")]
        assert lines, f"no reply from session: {proc.stdout!r} {proc.stderr[-1500:]!r}"
        return json.loads(lines[-1])

    def stop(self) -> None:
        try:
            self.send({"action": "shutdown"})
        except Exception:  # noqa: BLE001 - the process may already be gone
            pass
        try:
            self.proc.wait(timeout=20)
        except subprocess.TimeoutExpired:  # pragma: no cover - defensive
            self.proc.kill()


@pytest.fixture
def daemon(tmp_path, environment):
    env = {**os.environ}
    live = Daemon(tmp_path, env)
    assert live.ready.get("ok") is True, live.ready
    yield live
    live.stop()


# ------------------------------------------------------------------ the point of it all
def test_actions_share_one_live_browser(daemon, site, tmp_path):
    """open -> click -> type -> read back, in five separate calls, on one browser."""
    opened = daemon.send({"action": "open", "url": site + "/"})
    assert opened["ok"] is True and opened["title"] == "Test Page"
    clicked = daemon.send({"action": "click", "selector": "#go"})
    assert clicked["ok"] is True
    typed = daemon.send({"action": "type", "selector": "input[name=q]", "text": "hello",
                         "submit": True})
    assert typed["ok"] is True and typed["typed"] == 5
    read = daemon.send({"action": "text"})
    assert read["ok"] is True
    # No url was given to any of them: they acted on the page the first call opened.
    assert [r["session"]["actions"] for r in (opened, clicked, typed, read)] == [1, 2, 3, 4]
    launches = (tmp_path / "launches.txt").read_text().strip().splitlines()
    assert len(launches) == 1, f"one browser, not {len(launches)}"


def test_second_call_reuses_the_browser_instead_of_relaunching(daemon, tmp_path, site):
    daemon.send({"action": "open", "url": site + "/"})
    first = Path(tmp_path / "launches.txt").read_text().count("x")
    for _ in range(3):
        assert daemon.send({"action": "status"})["ok"] is True
    assert Path(tmp_path / "launches.txt").read_text().count("x") == first


def test_click_can_target_visible_text(daemon, site):
    daemon.send({"action": "open", "url": site + "/"})
    result = daemon.send({"action": "click", "text": "More"})
    assert result["ok"] is True


def test_press_hover_and_select(daemon, site):
    daemon.send({"action": "open", "url": site + "/"})
    assert daemon.send({"action": "press", "key": "Enter"})["ok"] is True
    assert daemon.send({"action": "hover", "selector": "#menu"})["ok"] is True
    picked = daemon.send({"action": "select", "selector": "select#size", "value": "large"})
    assert picked["ok"] is True and picked["selected"] == ["large"]


def test_eval_runs_javascript_in_the_page(daemon, site):
    daemon.send({"action": "open", "url": site + "/"})
    result = daemon.send({"action": "eval", "script": "document.title"})
    assert result["ok"] is True and result["value"] == "eval:document.title"
    empty = daemon.send({"action": "eval"})
    assert empty["ok"] is False and empty["error_kind"] == "bad_request"


def test_html_and_text_are_returned(daemon, site):
    daemon.send({"action": "open", "url": site + "/"})
    html = daemon.send({"action": "html"})
    assert "<html>" in html["html"] and html["bytes"] > 10
    text = daemon.send({"action": "text", "selector": "h1"})
    assert text["ok"] is True and "Hello" in text["text"]


def test_cookies_can_be_read_and_written(daemon, site):
    daemon.send({"action": "open", "url": site + "/"})
    before = daemon.send({"action": "cookies"})
    assert before["ok"] is True and before["count"] >= 1
    added = daemon.send({"action": "cookies", "cookie": {"name": "token", "value": "abc"}})
    assert any(c["name"] == "token" for c in added["cookies"])
    cleared = daemon.send({"action": "cookies", "clear": True})
    assert cleared["count"] == 0


def test_new_tab_and_switch_tab(daemon, site):
    daemon.send({"action": "open", "url": site + "/"})
    made = daemon.send({"action": "new_tab", "url": site + "/more"})
    assert made["ok"] is True and made["final_url"].endswith("/more")
    listing = daemon.send({"action": "tabs"})
    assert len(listing["tabs"]) >= 3
    back = daemon.send({"action": "switch_tab", "tab": 1})
    assert back["ok"] is True and back["tab_index"] == 1
    missing = daemon.send({"action": "switch_tab", "tab": 99})
    assert missing["ok"] is False and missing["error_kind"] == "bad_request"


def test_back_forward_and_reload(daemon, site):
    daemon.send({"action": "open", "url": site + "/"})
    assert daemon.send({"action": "back"})["ok"] is True
    assert daemon.send({"action": "forward"})["ok"] is True
    assert daemon.send({"action": "reload"})["ok"] is True


def test_upload_sets_the_file_input(daemon, site, tmp_path):
    daemon.send({"action": "open", "url": site + "/"})
    target = tmp_path / "cv.txt"
    target.write_text("data")
    result = daemon.send({"action": "upload", "selector": "input[type=file]", "path": str(target)})
    assert result["ok"] is True and result["uploaded"] == str(target)


def test_wait_for_selector(daemon, site):
    daemon.send({"action": "open", "url": site + "/"})
    assert daemon.send({"action": "wait_for", "selector": "h1"})["ok"] is True
    assert daemon.send({"action": "wait_for"})["ok"] is False


def test_a_bad_request_does_not_kill_the_session(daemon, site):
    daemon.send({"action": "open", "url": site + "/"})
    rejected = daemon.send({"action": "click"})
    assert rejected["ok"] is False and rejected["error_kind"] == "bad_request"
    still_there = daemon.send({"action": "text"})
    assert still_there["ok"] is True


def test_unknown_action_and_bad_scheme_are_rejected_in_session(daemon, site):
    assert daemon.send({"action": "teleport"})["error_kind"] == "bad_request"
    assert daemon.send({"action": "open", "url": "file:///etc/passwd"})["error_kind"] == "bad_request"


def test_close_ends_the_browser_but_keeps_the_daemon(daemon, site):
    daemon.send({"action": "open", "url": site + "/"})
    closed = daemon.send({"action": "close"})
    assert closed["ok"] is True and closed["closed"] is True
    after = daemon.send({"action": "open", "url": site + "/"})
    assert after["ok"] is True


def test_status_reports_a_live_session(daemon, site):
    daemon.send({"action": "open", "url": site + "/"})
    status = daemon.send({"action": "status"})
    assert status["live"] is True and status["actions"] >= 1 and status["url"].endswith("/")


def test_shutdown_stops_the_daemon(tmp_path, environment):
    env = {**os.environ}
    live = Daemon(tmp_path, env)
    assert live.ready.get("ok") is True
    reply = live.send({"action": "shutdown"})
    assert reply["stopped"] is True
    live.proc.wait(timeout=20)
    assert live.proc.returncode is not None


def test_send_without_a_session_reports_cleanly(tmp_path, environment):
    proc = subprocess.run([sys.executable, str(SCRIPT), "send", str(tmp_path / "nope.sock"),
                           _b64({"action": "status"})],
                          capture_output=True, text=True, env={**os.environ}, timeout=60)
    payload = json.loads([l for l in proc.stdout.strip().splitlines() if l.startswith("{")][-1])
    assert payload["ok"] is False and payload["error_kind"] == "no_session"


def test_warm_mode_opens_a_page_before_serving(tmp_path, environment):
    """--warm is what the computer runs at boot: provision, open a page, then serve."""
    env = {**os.environ, "BT_BROWSE_SOCKET": str(tmp_path / "warm.sock"), "BT_BROWSE_IDLE": "30"}
    proc = subprocess.Popen([sys.executable, str(SCRIPT), "--warm"], stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, env=env)
    try:
        deadline = time.time() + 120
        ready = None
        while time.time() < deadline and ready is None:
            line = proc.stdout.readline()
            if not line:
                break
            try:
                payload = json.loads(line)
            except ValueError:
                continue
            if payload.get("action") == "daemon_ready":
                ready = payload
        assert ready is not None and ready.get("ok") is True, ready
        live = Daemon.__new__(Daemon)
        live.socket, live.env, live.proc = str(tmp_path / "warm.sock"), env, proc
        status = live.send({"action": "status"})
        assert status["live"] is True and status["url"].startswith("http")
    finally:
        proc.kill()
        proc.wait(timeout=20)


def test_a_session_that_cannot_start_says_why_instead_of_hanging(tmp_path, environment):
    """A failed launch must report the cause at once; the tool reads it to fail fast."""
    stub = tmp_path / "stub" / "camoufox" / "sync_api.py"
    stub.write_text("class Camoufox:\n"
                    "    def __init__(self, **kw):\n"
                    "        raise RuntimeError('browser bundle is damaged')\n")
    options = _b64({"socket": str(tmp_path / "dead.sock"), "idle": 30})
    proc = subprocess.run([sys.executable, str(SCRIPT), "serve", options], capture_output=True,
                          text=True, env={**os.environ}, timeout=120)
    lines = [json.loads(l) for l in proc.stdout.splitlines() if l.startswith("{")]
    ready = [l for l in lines if l.get("action") == "daemon_ready"]
    assert ready and ready[0]["ok"] is False
    assert "damaged" in ready[0]["error"]
    # The socket is never created, so nothing can wait on it.
    assert not (tmp_path / "dead.sock").exists()
