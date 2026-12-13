"""Security toolset provisioning for the OpenHands computer.

The tools and skills are not part of the agent's model configuration: they live on the sandbox disk
under ``/workspace`` and are re-created by ``provision.sh`` on every fresh boot. That is what makes
them survive a model swap, an API-key change and a replaced sandbox — the script, not the agent,
owns the machine's toolset.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import re
from pathlib import Path
from typing import Any, Dict, Optional

log = logging.getLogger("blackthorn.tools")

ASSETS = Path(__file__).with_name("computer_assets") / "tools"
# browse.py sits one level up from the tool scripts, not with them.
BROWSER_ASSET = Path(__file__).with_name("computer_assets") / "browse.py"
STATE_DIR = ".blackthorn-tools"
MARKER = "ready.json"
CHUNK = 32_000
REQUIRED_BINARIES = ("nmap", "sqlmap", "hydra", "gobuster", "ffuf", "john", "dirb", "tcpdump",
                     "whois", "nc", "masscan", "dig", "rg", "jq")
# The browser lives beside the toolset so boot can warm it: cold, Camoufox costs a pip install
# plus a ~200 MB bundle download, and paying that inside the first browse made a single page
# visit take ten minutes.
BROWSER_HOME = ".blackthorn/bin"
BROWSER_SOCKET = "/tmp/blackthorn_browser/browse.sock"
BROWSER_STORAGE = "/tmp/blackthorn_browser/storage.json"
REQUIRED_REPOS = ("claude-red", "hackingtool", "anthropic-cyber")
INSTALL_TIMEOUT_S = 1500.0


def _asset(name: str) -> bytes:
    return (ASSETS / name).read_bytes()


def assets_version() -> str:
    """Fingerprint of the two files we ship, so an upgraded installer re-runs on the next boot."""
    h = hashlib.sha256()
    for name in ("provision.sh", "bt-skills.py"):
        h.update(_asset(name))
    return h.hexdigest()[:16]


INSTALL_PATTERNS = (
    # apt-get install -y --no-install-recommends nmap ffuf
    (re.compile(r"\bapt(?:-get)?\s+(?:-[^\s]+\s+)*install\b([^;&|\n]*)"), "apt"),
    (re.compile(r"\bpython3?\s+-m\s+pip\s+install\b([^;&|\n]*)"), "pip"),
    (re.compile(r"\bpip3?\s+install\b([^;&|\n]*)"), "pip"),
)


# A package name, not a shell token. ``apt-get install -y tree 2>&1 | tail -3`` used to record
# "2>" as a package, which the replay step then tried to install on the next machine.
_PACKAGE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.+_-]*$")


def _parse_installs(command: str) -> tuple:
    """Package names an install command asked for. Flags, paths, redirections and pins are ignored."""
    apt: list = []
    pip: list = []
    for pattern, kind in INSTALL_PATTERNS:
        for match in pattern.finditer(command):
            for token in match.group(1).split():
                token = token.strip("'\"")
                if not token or token.startswith("-") or "/" in token or token.startswith("$"):
                    continue
                if kind == "pip" and ("=" in token or token.endswith(".txt")):
                    name = token.split("=")[0]
                    if not name or not name[0].isalnum():
                        continue
                    token = name
                if not _PACKAGE.match(token):
                    continue
                (apt if kind == "apt" else pip).append(token)
    return list(dict.fromkeys(apt)), list(dict.fromkeys(pip))


def _quote(text: str) -> str:
    import shlex
    return shlex.quote(str(text))


class ToolsProvisioner:
    """Installs and reports the cybersecurity toolset inside a sandbox."""

    def __init__(self, workspace: str = "/workspace") -> None:
        self.workspace = workspace.rstrip("/")
        self.last: Dict[str, Any] = {}
        self._done: str = ""          # boot id already provisioned by this process
        self._lock = asyncio.Lock()
        self._replay_lock = asyncio.Lock()
        self.last_replay: Dict[str, Any] = {}

    # ------------------------------------------------------------------ shell io
    async def _put(self, shell: Any, path: str, data: bytes) -> None:
        await shell.exec(f"mkdir -p $(dirname {path}) && : > {path}.b64", timeout=60)
        text = base64.b64encode(data).decode()
        for start in range(0, len(text), CHUNK):
            res = await shell.exec(f"printf %s {text[start:start + CHUNK]} >> {path}.b64", timeout=60)
            if res.get("exit_code") != 0:
                raise RuntimeError(f"upload of {path} failed")
        res = await shell.exec(f"base64 -d {path}.b64 > {path} && rm -f {path}.b64", timeout=120)
        if res.get("exit_code") != 0:
            raise RuntimeError(f"decode of {path} failed")

    async def _marker(self, shell: Any) -> Dict[str, Any]:
        res = await shell.exec(f"cat {self.workspace}/{STATE_DIR}/{MARKER} 2>/dev/null || true", timeout=30)
        raw = str(res.get("stdout") or "").strip()
        if not raw:
            return {}
        try:
            return json.loads(raw)
        except ValueError:
            return {}

    # ------------------------------------------------------------------ public
    async def status(self, shell: Any) -> Dict[str, Any]:
        res = await shell.exec(
            f"bash {self.workspace}/{STATE_DIR}/provision.sh status 2>/dev/null || echo '{{\"ok\":false}}'",
            timeout=120)
        raw = str(res.get("stdout") or "").strip().splitlines()
        for line in reversed(raw):
            try:
                return json.loads(line)
            except ValueError:
                continue
        return {"ok": False, "error": "provisioner not present"}

    async def healthy(self, shell: Any) -> Dict[str, Any]:
        """Live truth about the toolset, in two cheap shell commands.

        A count above zero is not enough: losing one library still leaves hundreds of skills behind,
        so the marker's recorded total is compared with the real one and every expected repository
        must be present.
        """
        state = await self.status(shell)
        marker = await self._marker(shell)
        skills = int(state.get("skills") or 0)
        present = set(str(state.get("binaries") or "").split())
        counts = state.get("counts") or {}
        empty = [r for r in REQUIRED_REPOS if int(counts.get(r) or 0) <= 0]
        problems = []
        if not state.get("ok"):
            problems.append("installer unreachable")
        if skills <= 0:
            problems.append("no skills")
        if set(REQUIRED_BINARIES) - present:
            problems.append("missing binaries")
        if empty:
            problems.append("empty: " + ",".join(empty))
        if marker and int(marker.get("skills") or 0) != skills:
            problems.append("skill count changed")
        return {"ok": not problems, "problems": problems, "skills": skills}

    async def prewarm_browser(self, shell: Any) -> Dict[str, Any]:
        """Start the Camoufox session in the background so the first browse is not a cold start.

        Returns as soon as the job is detached: the browser finishes provision+launch on the
        machine while the rest of the boot runs, and the ``browse`` tool then finds a live
        session instead of waiting for a download.
        """
        try:
            await self._put(shell, f"{self.workspace}/{BROWSER_HOME}/browse.py",
                            BROWSER_ASSET.read_bytes())
        except Exception as exc:  # noqa: BLE001 - a warm-up miss must never break the boot
            log.warning("browser controller upload failed: %s", type(exc).__name__)
            return {"ok": False, "error": f"upload failed: {type(exc).__name__}"}
        options = base64.b64encode(json.dumps({"socket": BROWSER_SOCKET, "idle": 1800,
                                               "storage": BROWSER_STORAGE,
                                               "warm_url": "https://example.com"}).encode()).decode()
        command = (
            f"mkdir -p /tmp/blackthorn_browser && "
            f"if pgrep -f 'browse[.]py serve' >/dev/null; then echo running; else "
            f"nohup env -u LD_PRELOAD python3 {self.workspace}/{BROWSER_HOME}/browse.py serve {options} "
            f"> /tmp/bt_browse_daemon.log 2>&1 & echo started; fi")
        try:
            res = await shell.exec(command, timeout=120)
        except Exception as exc:  # noqa: BLE001 - same
            log.warning("browser prewarm failed: %s", type(exc).__name__)
            return {"ok": False, "error": f"{type(exc).__name__}"}
        state = "running" if "running" in str(res.get("stdout") or "") else "started"
        log.info("browser prewarm on %s: %s", self.workspace, state)
        return {"ok": True, "state": state}

    # ------------------------------------------------------------------ install ledger
    # System packages live in the container image, not in /workspace, so a replaced sandbox comes
    # back without them and the agent has to install everything again. Every install that runs
    # through ``run_command`` is recorded here (in the checkpointed workspace) and replayed on the
    # next machine, so "installed once" stays true across a replacement.
    async def record_command(self, shell: Any, command: str) -> None:
        apt, pip = _parse_installs(command or "")
        if not apt and not pip:
            return
        ledger = await self._read_ledger(shell)
        changed = False
        for name in apt:
            if name not in ledger["apt"]:
                ledger["apt"].append(name)
                changed = True
        for name in pip:
            if name not in ledger["pip"]:
                ledger["pip"].append(name)
                changed = True
        if changed:
            await self._write_ledger(shell, ledger)

    async def _read_ledger(self, shell: Any) -> Dict[str, list]:
        try:
            res = await shell.exec(f"cat {self.workspace}/{STATE_DIR}/installed.json 2>/dev/null || echo '{{}}'",
                                   timeout=30)
            data = json.loads(str(res.get("stdout") or "{}").strip() or "{}")
            # Filtered on the way in, not only on the way out: a ledger written by an older build
            # can already contain a token like "2>", and replay would try to install it.
            return {"apt": [str(x) for x in data.get("apt") or [] if _PACKAGE.match(str(x))],
                    "pip": [str(x) for x in data.get("pip") or [] if _PACKAGE.match(str(x))]}
        except Exception:  # noqa: BLE001 - an unreadable ledger is an empty ledger
            return {"apt": [], "pip": []}

    async def _write_ledger(self, shell: Any, ledger: Dict[str, list]) -> None:
        try:
            payload = base64.b64encode(json.dumps(ledger).encode()).decode()
            await shell.exec(f"mkdir -p {self.workspace}/{STATE_DIR} && printf %s '{payload}' | base64 -d > "
                             f"{self.workspace}/{STATE_DIR}/installed.json", timeout=60)
        except Exception as exc:  # noqa: BLE001
            log.warning("install ledger write failed: %s", type(exc).__name__)

    async def replay(self, shell: Any) -> Dict[str, Any]:
        """Reinstall what this workspace asked for on a machine that does not have it yet."""
        async with self._replay_lock:
            ledger = await self._read_ledger(shell)
            done: Dict[str, Any] = {"apt": 0, "pip": 0, "skipped": 0}
            apt = [name for name in ledger["apt"] if name.startswith(("lib", "python3-")) or name]
            if apt:
                probe = " ".join(f"dpkg -s {_quote(name)} >/dev/null 2>&1 || echo {_quote(name)};" for name in apt)
                missing = str((await shell.exec(probe, timeout=120)).get("stdout") or "").split()
                missing = [name for name in missing if name in apt]
                if missing:
                    log.info("replaying %d recorded package install(s)", len(missing))
                    res = await shell.exec(
                        "sudo -n env DEBIAN_FRONTEND=noninteractive apt-get install -y -qq "
                        "-o DPkg::Lock::Timeout=300 " + " ".join(_quote(n) for n in missing),
                        timeout=INSTALL_TIMEOUT_S)
                    done["apt"] = len(missing) if res.get("exit_code") == 0 else 0
            if ledger["pip"]:
                specs = " ".join(_quote(n) for n in ledger["pip"])
                res = await shell.exec(
                    "env PIP_BREAK_SYSTEM_PACKAGES=1 PIP_NO_INPUT=1 python3 -m pip install -q "
                    "--disable-pip-version-check " + specs, timeout=INSTALL_TIMEOUT_S)
                done["pip"] = len(ledger["pip"]) if res.get("exit_code") == 0 else 0
            self.last_replay = done
            return done

    async def ensure(self, shell: Any, boot: str = "", force: bool = False) -> Dict[str, Any]:
        """Make the toolset present. Cheap on a machine that already has it."""
        async with self._lock:
            if not force and boot and boot == self._done:
                return {"ok": True, "cached": True, **self.last}
            version = assets_version()
            if not force:
                # A marker alone cannot vouch for the machine: the skills live on the persistent
                # volume but the packages live in the container image, so resuming a sandbox keeps
                # the skills and loses the binaries. Ask the machine, not the record.
                try:
                    check = await self.healthy(shell)
                except Exception:  # noqa: BLE001 - an unreadable state is a reason to install
                    check = {"ok": False}
                if check.get("ok"):
                    self._done = boot
                    self.last = {"skills": check.get("skills"), "cached": True}
                    # Warm the browser even when the toolset is already present: the tools
                    # live on the image, the browser cache on the volume, and the sandbox may
                    # have been resumed under a new container.
                    await self.prewarm_browser(shell)
                    return {"ok": True, **self.last}
            try:
                await self._put(shell, f"{self.workspace}/{STATE_DIR}/provision.sh", _asset("provision.sh"))
                await self._put(shell, f"{self.workspace}/.local/bin/bt-skills", _asset("bt-skills.py"))
                res = await shell.exec(
                    f"chmod +x {self.workspace}/{STATE_DIR}/provision.sh {self.workspace}/.local/bin/bt-skills && "
                    f"bash {self.workspace}/{STATE_DIR}/provision.sh ensure",
                    timeout=INSTALL_TIMEOUT_S)
            except Exception as exc:  # noqa: BLE001 - a failed install must not take the computer down
                log.error("tool provisioning failed: %s: %s", type(exc).__name__, str(exc)[:200])
                return {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:200]}"}
            info = {"ok": False}
            for line in reversed(str(res.get("stdout") or "").strip().splitlines()):
                try:
                    info = json.loads(line)
                    break
                except ValueError:
                    continue
            if info.get("ok"):
                await self.prewarm_browser(shell)
                record = {"version": version, "skills": info.get("skills"),
                          "binaries": info.get("binaries"), "repos": info.get("repos")}
                await self._put(shell, f"{self.workspace}/{STATE_DIR}/{MARKER}",
                                json.dumps(record).encode())
                self._done = boot
                self.last = {k: record[k] for k in ("skills", "binaries", "repos")}
            else:
                info.setdefault("error", str(res.get("output") or "")[:300])
            log.info("tools on %s: %s skills, binaries=%s", (boot or "?")[:8],
                     info.get("skills"), info.get("binaries"))
            return info
