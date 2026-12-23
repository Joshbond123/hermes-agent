"""A Tor guard that accepts connections and builds no circuits is found and left; a healthy one is kept."""

from __future__ import annotations

import importlib.util
import json
import socket
import threading
import time
from pathlib import Path

ASSET = Path(__file__).resolve().parents[1] / "computer_assets" / "privacy"
spec = importlib.util.spec_from_file_location("tor_guard", ASSET / "tor_guard.py")
tor_guard = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tor_guard)

GOOD, DEAD, NEXT = "$" + "A" * 40, "$" + "B" * 40, "$" + "C" * 40


class FakeTor:
    """The control port of a Tor whose guards build circuits, or do not."""

    def __init__(self, tmp_path, working):
        self.working, self.excluded, self.circuits, self.settings, self.count = set(working), "{us}", {}, {}, 0
        self.cookie = tmp_path / "cookie"
        self.cookie.write_bytes(b"\1" * 32)
        self.server = socket.socket()
        self.server.bind(("127.0.0.1", 0))
        self.server.listen(4)
        self.port = self.server.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while True:
            conn, _ = self.server.accept()
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn):
        file = conn.makefile("rw", newline="\r\n")
        for line in file:
            for out in self.answer(line.strip()):
                file.write(out + "\r\n")
            file.flush()

    def answer(self, line):
        word, _, rest = line.partition(" ")
        if rest == "orconn-status":
            up = [g for g in (GOOD, DEAD) if g not in self.excluded]
            return ["250+orconn-status=", *[f"{g}~n{g[1]} CONNECTED" for g in up], ".", "250 OK"]
        if rest == "entry-guards":
            return ["250+entry-guards=", *[f"{g}~n{g[1]} up" for g in (GOOD, DEAD, NEXT) if g not in self.excluded], ".", "250 OK"]
        if rest == "circuit-status":
            return ["250+circuit-status=", *[f"{c} {'BUILT' if g in self.working else 'EXTENDED'} {g}"
                                             for c, g in self.circuits.items()], ".", "250 OK"]
        if word == "EXTENDCIRCUIT":
            self.count += 1
            self.circuits[str(self.count)] = rest.split()[1]
            return [f"250 EXTENDED {self.count}"]
        if word == "CLOSECIRCUIT":
            self.circuits.pop(rest, None)
        if word == "GETCONF":
            return [f"250 ExcludeNodes={self.excluded}"]
        if word == "SETCONF":
            name, _, value = rest.partition("=")
            self.settings[name] = value
            if name == "ExcludeNodes":
                self.excluded = value
            if name == "ConfluxEnabled":
                return ["552 Unrecognized option"]          # an older Tor
        return ["250 OK"]


def test_a_guard_that_builds_nothing_is_excluded_and_a_healthy_one_is_kept(tmp_path, monkeypatch):
    monkeypatch.setattr(tor_guard, "PROBE_WAIT_S", 0.5)
    monkeypatch.setattr(tor_guard.answers, "__defaults__", (0.5,))
    tor, state = FakeTor(tmp_path, {GOOD, NEXT}), str(tmp_path / "guards.json")
    result = tor_guard.check(tor.port, str(tor.cookie), state)
    assert result["ok"] and result["excluded_now"] == ["nB"] and set(result["good"]) == {"nA", "nC"}
    assert tor.excluded == "{us}," + DEAD, "the owner's own exclusions stay"
    assert tor.settings["CircuitBuildTimeout"] == "8" and not tor.circuits, "every test circuit is closed again"
    assert list(tor_guard.load(state)) == [DEAD]
    again = tor_guard.check(tor.port, str(tor.cookie), state)
    assert again["ok"] and again["excluded_now"] == [] and again["excluded"] == ["nB"]


def test_when_no_guard_answers_the_network_is_blamed_and_nothing_is_excluded(tmp_path, monkeypatch):
    monkeypatch.setattr(tor_guard.answers, "__defaults__", (0.3,))
    tor, state = FakeTor(tmp_path, set()), str(tmp_path / "guards.json")
    result = tor_guard.check(tor.port, str(tor.cookie), state)
    assert not result["ok"] and result["reason"] == "no guard answers"
    assert tor.excluded == "{us}" and tor_guard.load(state) == {}


def test_an_exclusion_ends(tmp_path, monkeypatch):
    monkeypatch.setattr(tor_guard.answers, "__defaults__", (0.3,))
    state = tmp_path / "guards.json"
    state.write_text(json.dumps({"excluded": {DEAD: {"name": "nB", "at": time.time() - 13 * 3600}}}))
    tor = FakeTor(tmp_path, {GOOD, DEAD, NEXT})
    tor.excluded = "{us}," + DEAD
    result = tor_guard.check(tor.port, str(tor.cookie), str(state))
    assert result["ok"] and result["excluded"] == [] and tor.excluded == "{us}"


def test_the_layer_ships_it_and_runs_it():
    source = (ASSET / "privacy.sh").read_text()
    assert '"tor_guard.py"' in (ASSET.parents[1] / "privacy.py").read_text()
    assert "ExcludeNodes ${BT_EXCLUDE_NODES:-\\{us\\}}$(dead_guards)" in source
    watch = source[source.index("watch() {"):source.index("# Does this local proxy carry")]
    assert "tend_guards" in watch and "! quarantined" in watch
    assert "ConfluxEnabled" not in source, "an older Tor refuses to start on an option it does not know"
