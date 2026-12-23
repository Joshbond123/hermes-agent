#!/usr/bin/env python3
"""Find the entry guard that takes connections but builds no circuits, and stop using it.

Every Tor circuit starts at an entry guard, and Tor keeps the same one or two for months. A guard that
is unreachable is replaced by Tor itself. A guard that accepts the connection and then ignores the
circuits is not: the connection is up, so Tor calls it "up" and keeps sending circuits there. That is
what a relay does to an address it thinks is flooding it, and this machine shares its address with
everybody on the same Proton server.

Measured live on 2026-12-23: 56 of 78 circuits in one minute went to such a guard and none was built.
New connections had a median of 7.6 s and a third of them failed at 30 s. With that one guard
excluded the median was 0.4 s and the slowest of sixty took 2.1 s.

A one-hop circuit asks a guard the only question that matters, and nothing leaves the guard:

* ``check``    - ask the guards in use, exclude those that build nothing, repeat for their successors.
  A guard is excluded only while another one answers: when none does, the network is what is broken.
* ``excluded`` - the fingerprints to keep out, for the torrc of the next start.

An exclusion ends after twelve hours, because a relay that is angry today is fine tomorrow.
"""

from __future__ import annotations

import argparse
import binascii
import json
import os
import socket
import sys
import time
from typing import Any, Dict, List, Optional, Tuple

STATE = "/workspace/privacy/tor_guards.json"
COOKIE = "/workspace/privacy/tor-cookie"
EXCLUDE_FOR_S = 12 * 3600
MAX_EXCLUDED = 12
PROBES = 4
PROBE_WAIT_S = 5.0
ROUNDS = 4
# Settings a running Tor is given at every check, so an update needs no restart. Conflux builds two
# circuits for each one asked for and forces the second through another guard. A learned build timeout
# grows to 60 s after a bad spell, and then a stuck circuit is waited for instead of replaced.
TUNING = (("ConfluxEnabled", "0"), ("LearnCircuitBuildTimeout", "0"),
          ("CircuitBuildTimeout", "8"), ("CircuitStreamTimeout", "10"))


class Control:
    """The few control-port commands this needs."""

    def __init__(self, port: int, cookie: str, timeout: float = 10.0):
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=timeout)
        self.file = self.sock.makefile("rw", newline="\r\n")
        with open(cookie, "rb") as handle:
            secret = binascii.hexlify(handle.read()).decode()
        if not self.ask("AUTHENTICATE " + secret)[-1].startswith("250"):
            raise OSError("tor refused the control cookie")

    def ask(self, line: str) -> List[str]:
        self.file.write(line + "\r\n")
        self.file.flush()
        out: List[str] = []
        data = False
        while True:
            got = self.file.readline()
            if not got:
                raise OSError("tor closed the control connection")
            got = got.rstrip("\r\n")
            if data:
                if got == ".":
                    data = False
                else:
                    out.append(got)
                continue
            out.append(got)
            if got[:3].isdigit() and got[3:4] == "+":
                data = True
            elif got[:3].isdigit() and got[3:4] == " ":
                return out

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass


def load(path: str, now: Optional[float] = None) -> Dict[str, Dict[str, Any]]:
    now = time.time() if now is None else now
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle).get("excluded") or {}
        return {fp: v for fp, v in data.items() if now - float(v.get("at") or 0) < EXCLUDE_FOR_S}
    except Exception:  # noqa: BLE001 - no file, or half a file, is an empty list
        return {}


def save(path: str, excluded: Dict[str, Dict[str, Any]]) -> None:
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump({"excluded": excluded, "at": int(time.time())}, handle)
    os.replace(tmp, path)
    os.chmod(path, 0o644)


def in_use(ctl: Control, excluded: Dict[str, Any]) -> List[Tuple[str, str]]:
    """The guards Tor is connected to, and the next ones it would pick, as (fingerprint, name)."""
    seen: Dict[str, str] = {}
    for query, want in (("GETINFO orconn-status", "CONNECTED"), ("GETINFO entry-guards", "up")):
        taken = 0
        for line in ctl.ask(query):
            parts = line.replace("250-entry-guards=", "").replace("250-orconn-status=", "").split()
            if len(parts) < 2 or not parts[0].startswith("$") or parts[1] != want:
                continue
            fp, _, name = parts[0].partition("~")
            if fp in excluded or fp in seen or taken >= 3:
                continue
            seen[fp] = name or fp[1:9]
            taken += 1
    return list(seen.items())


def answers(ctl: Control, guards: List[Tuple[str, str]], wait: float = PROBE_WAIT_S) -> Dict[str, int]:
    """How many of ``PROBES`` one-hop circuits each guard builds in time."""
    mine: Dict[str, str] = {}
    for fp, _name in guards:
        for _ in range(PROBES):
            reply = ctl.ask("EXTENDCIRCUIT 0 " + fp)[-1].split()
            if len(reply) >= 3 and reply[0] == "250":
                mine[reply[2]] = fp
    built: Dict[str, str] = {}
    deadline = time.time() + wait
    while len(built) < len(mine) and time.time() < deadline:
        time.sleep(0.2)
        for line in ctl.ask("GETINFO circuit-status"):
            parts = line.replace("250-circuit-status=", "").split()
            if len(parts) >= 2 and parts[0] in mine and parts[1] == "BUILT":
                built[parts[0]] = mine[parts[0]]
    for circuit in mine:
        ctl.ask("CLOSECIRCUIT " + circuit)
    return {fp: sum(1 for got in built.values() if got == fp) for fp, _name in guards if fp in mine.values()}


def set_excluded(ctl: Control, excluded: Dict[str, Any], ours: List[str]) -> None:
    """Add our fingerprints to whatever the owner excludes, and take back the expired ones."""
    now = ctl.ask("GETCONF ExcludeNodes")[-1].partition("=")[2]
    keep = [item for item in now.split(",") if item and item not in ours]
    ctl.ask("SETCONF ExcludeNodes=" + ",".join(keep + list(excluded)))


def check(port: int, cookie: str, state: str) -> Dict[str, Any]:
    ctl = Control(port, cookie)
    try:
        for name, value in TUNING:
            ctl.ask(f"SETCONF {name}={value}")          # an older Tor refuses what it does not know
        excluded = load(state)
        try:
            with open(state, "r", encoding="utf-8") as handle:
                known = list((json.load(handle).get("excluded") or {}))
        except Exception:  # noqa: BLE001
            known = []
        fresh: List[str] = []
        good: Dict[str, str] = {}
        for _ in range(ROUNDS):
            asked = [g for g in in_use(ctl, excluded) if g[0] not in good]
            if not asked:
                break
            counts = answers(ctl, asked)
            names = dict(asked)
            good.update({fp: names[fp] for fp, n in counts.items() if n * 2 >= PROBES})
            bad = [fp for fp, n in counts.items() if n * 2 < PROBES]
            if not bad:
                break
            if not good:
                return {"ok": False, "reason": "no guard answers", "asked": list(names.values()), "excluded_now": []}
            for fp in bad:
                excluded[fp] = {"name": names[fp], "at": int(time.time()), "built": counts[fp], "of": PROBES}
                fresh.append(names[fp])
            for fp in sorted(excluded, key=lambda f: excluded[f]["at"])[:-MAX_EXCLUDED]:
                excluded.pop(fp)
            set_excluded(ctl, excluded, known + list(excluded))
            save(state, excluded)
            time.sleep(1.0)
        if not fresh and set(known) != set(excluded):
            set_excluded(ctl, excluded, known)
            save(state, excluded)
        return {"ok": bool(good), "good": list(good.values()), "excluded_now": fresh,
                "excluded": [v["name"] for v in excluded.values()]}
    finally:
        ctl.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="keep Tor away from guards that build no circuits")
    parser.add_argument("cmd", choices=("check", "excluded"))
    parser.add_argument("--control", type=int, default=9051)
    parser.add_argument("--cookie", default=COOKIE)
    parser.add_argument("--state", default=STATE)
    args = parser.parse_args()
    if args.cmd == "excluded":
        print(",".join(load(args.state)))
        return 0
    try:
        result = check(args.control, args.cookie, args.state)
    except Exception as exc:  # noqa: BLE001 - this improves the layer, it must never break it
        result = {"ok": False, "reason": f"{type(exc).__name__}: {exc}"[:160], "excluded_now": []}
    print(json.dumps(result))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
