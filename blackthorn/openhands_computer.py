"""The agent's computer: an OpenHands Cloud sandbox, with its own power management.

GitHub Codespaces is no longer part of the stack. ``ctx.computer.call("/computer/...")`` is the only
interface the tools know about, and this module implements exactly that surface on top of an
OpenHands sandbox, so every existing tool (run_command, read_file, write_file, fetch_url,
computer_info, browse, skill_search, cyber_run, ...) works unchanged.

How the two OpenHands APIs are used
-----------------------------------
* **App server** (``https://app.all-hands.dev/api/v1``, ``Authorization: Bearer <API key>``) owns the
  sandbox lifecycle: ``POST /sandboxes`` creates one, ``POST /sandboxes/{id}/pause|resume`` powers it
  down and back up, ``GET /sandboxes/search`` reports state plus the two facts needed to talk to it
  (the ``AGENT_SERVER`` URL and the ``session_api_key``).
* **Agent server** (inside the sandbox, ``X-Session-API-Key``) executes: ``POST
  /api/bash/execute_bash_command``. Files are moved with base64 over that same shell, so no extra
  endpoint and no path-policy surprises.

Power rules (requirement: the computer is on while the agent works, off after three hours of real
inactivity):

* any computer tool call calls ``ensure_running`` first;
* every call marks activity, so the idle clock measures real work;
* ``maybe_stop`` refuses to stop while a run is executing or a call is in flight;
* pausing keeps the sandbox disk, so files, installed software and task progress survive and a later
  task resumes them — verified live (see ``scripts/live_openhands.py``);
* the ``session_api_key`` **rotates on every resume**, so it is re-read after each attach instead of
  being cached (a stale key answers 401 — found live).
"""

from __future__ import annotations

import asyncio
import base64
from pathlib import Path
import json
import logging
import os
import re
import time
import uuid
from typing import Any, Dict, List, Optional

import httpx

from .computer_tools import REQUIRED_REPOS
from .privacy import BOOT_ID_CMD, PrivacyManager

log = logging.getLogger("blackthorn.openhands")

DEFAULT_BASE_URL = "https://app.all-hands.dev"
LOGICAL_ROOT = "/workspace"
STATE_KEY = "openhands_computer"
INTERVAL_KEY = "openhands_interval"
USAGE_KEY = "computer_usage_intervals"   # kept for older readers
# A resumed sandbox is a fresh pod: several minutes after a long pause, seconds when warm.
START_TIMEOUT_S = float(os.environ.get("OPENHANDS_START_TIMEOUT_SECONDS") or 600)
# Three hours of genuine inactivity, per the requirement. Overridable for accelerated tests.
IDLE_STOP_S = int(float(os.environ.get("BLACKTHORN_IDLE_STOP_SECONDS") or 3 * 60 * 60))
MAX_UPLOAD_CHUNK = 32_000
# A liveness answer this fresh is not asked for again before the next command.
PRIVACY_PROBE_REUSE_S = float(os.environ.get("BLACKTHORN_PRIVACY_PROBE_REUSE_SECONDS") or 15)
# A command that arrives while the privacy gate is closed waits this long for it to open again, and a
# repair that did not work is not tried again before every command.
PRIVACY_REOPEN_WAIT_S = float(os.environ.get("BLACKTHORN_PRIVACY_REOPEN_WAIT_SECONDS") or 45)
PRIVACY_REOPEN_EVERY_S = 60.0
# Only /workspace survives a pause/resume, so packages the agent installs must land there.
# PIP_USER + PYTHONUSERBASE puts them in /workspace/.local, which Python adds to sys.path itself.
PERSIST_PREFIX = ("export PIP_USER=1 PYTHONUSERBASE=/workspace/.local "
                  "PATH=/workspace/.local/bin:$PATH; ")
# A request the agent makes must not name the product or the sandbox. Kept in sync with the UA that
# identity.sh exports for shell commands.
GENERIC_UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
# Paths that read or write only local state. They stay available when privacy is not verified.
LOCAL_PATHS = frozenset({
    "/computer/exec", "/computer/read_file", "/computer/write_file", "/computer/list_files",
    "/computer/info", "/computer/read_sample", "/computer/files",
})
# Paths that inherently leave the sandbox. They require a live privacy proof.
EXTERNAL_PATHS = frozenset({"/computer/fetch_url", "/computer/checkpoint"})


class OpenHandsError(RuntimeError):
    """The computer is not usable; ``code`` is what the API reports to the UI."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def _int_env(name: str, default: int) -> int:
    raw = (os.environ.get(name) or "").strip()
    try:
        return int(float(raw)) if raw else default
    except ValueError:
        return default


class UsageLedger:
    """Measured running time, recorded as the intervals the app itself observed.

    OpenHands exposes no billing figure through this API, so the panel shows a *measured* number and
    says so. An interval is opened when a sandbox is attached and closed when it is paused; only
    closed intervals are summed, so a running computer never inflates the figure.
    """

    KEY = "computer_usage_intervals"
    LIMIT = 2000            # keep the ledger bounded; a year of hourly pauses is ~8760 rows

    def __init__(self, store: Any = None):
        self.store = store

    async def _load(self) -> List[Dict[str, Any]]:
        if self.store is None:
            return []
        try:
            raw = await self.store.get_setting(self.KEY)
            data = json.loads(raw) if raw else []
        except Exception:  # noqa: BLE001 - usage is reporting, never a reason to fail a task
            return []
        return data if isinstance(data, list) else []

    async def _save(self, rows: List[Dict[str, Any]]) -> None:
        if self.store is None:
            return
        try:
            await self.store.set_setting(self.KEY, json.dumps(rows[-self.LIMIT:]))
        except Exception:  # noqa: BLE001
            pass

    async def _open(self) -> Dict[str, Any]:
        if self.store is None:
            return {}
        try:
            raw = await self.store.get_setting(INTERVAL_KEY)
            return json.loads(raw) if raw else {}
        except Exception:  # noqa: BLE001
            return {}

    async def open_interval(self, name: str = "") -> None:
        current = await self._open()
        if current.get("start") and current.get("name") == name:
            return
        if current.get("start"):
            await self.close_interval()
        if self.store is not None:
            try:
                await self.store.set_setting(INTERVAL_KEY, json.dumps({"name": name, "start": time.time()}))
            except Exception:  # noqa: BLE001
                pass

    async def close_interval(self) -> None:
        current = await self._open()
        if not current.get("start"):
            return
        rows = await self._load()
        rows.append({"name": current.get("name") or "", "start": float(current["start"]),
                     "end": max(float(current["start"]), time.time())})
        await self._save(rows)
        if self.store is not None:
            try:
                await self.store.set_setting(INTERVAL_KEY, json.dumps({}))
            except Exception:  # noqa: BLE001
                pass

    async def seconds_this_month(self, now: float = 0.0) -> float:
        """Seconds observed running during the current UTC month."""
        now = now or time.time()
        month = time.strftime("%Y-%m", time.gmtime(now))
        total = 0.0
        for row in await self._load():
            try:
                start = float(row.get("start") or 0.0)
                end = float(row.get("end") or start)
            except (TypeError, ValueError):
                continue
            if time.strftime("%Y-%m", time.gmtime(start)) != month:
                continue
            total += max(0.0, end - start)
        current = await self._open()
        if current.get("start") and time.strftime("%Y-%m", time.gmtime(float(current["start"]))) == month:
            total += max(0.0, now - float(current["start"]))
        return total


class SandboxAPI:
    """The OpenHands sandboxes API: find, create, resume and pause.

    Only these five calls are used, so the app can talk to the hosted API and to a self-hosted
    deployment through the same code (``OPENHANDS_BASE_URL``).
    """

    def __init__(self, http: httpx.AsyncClient, api_key: str, base_url: str = "https://app.all-hands.dev"):
        self.http = http
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")

    def _headers(self) -> Dict[str, str]:
        return {"Authorization": f"Bearer {self.api_key}"}

    async def _call(self, method: str, path: str, *, params: Optional[Dict[str, Any]] = None,
                    body: Optional[Dict[str, Any]] = None, timeout: float = 60.0) -> Any:
        url = f"{self.base_url}/api/v1{path}"
        try:
            resp = await self.http.request(method, url, headers=self._headers(), params=params, json=body,
                                           timeout=timeout)
        except httpx.HTTPError as exc:
            raise OpenHandsError("openhands_unreachable", f"OpenHands API unreachable: {type(exc).__name__}") from exc
        if resp.status_code == 401:
            raise OpenHandsError("openhands_unauthorized",
                                 "OpenHands rejected the API key (401); check OPENHANDS_API_KEY.")
        if resp.status_code >= 400:
            detail = (resp.text or "").strip()[:200]
            raise OpenHandsError("openhands_api_error", f"OpenHands answered HTTP {resp.status_code}: {detail}")
        if not resp.text:
            return {}
        try:
            return resp.json()
        except ValueError:
            return {}

    async def find(self, sandbox_id: str, *, attempts: int = 3) -> Optional[Dict[str, Any]]:
        """Our sandbox's record, or ``None`` when it no longer exists.

        The search endpoint drops items under load, and a single missed lookup used to be read as
        "the sandbox is gone" — which created a new, empty machine and left the agent without its
        tools. Retry before believing it.
        """
        for attempt in range(max(1, attempts)):
            try:
                data = await self._call("GET", "/sandboxes/search", params={"limit": 100})
            except OpenHandsError:
                data = {}
            for item in (data.get("items") or data.get("sandboxes") or []):
                if str(item.get("id")) == sandbox_id:
                    return item
            if attempt + 1 < attempts:
                await asyncio.sleep(0.5 * (attempt + 1))
        return None

    async def list(self) -> List[Dict[str, Any]]:
        data = await self._call("GET", "/sandboxes/search", params={"limit": 100})
        return list(data.get("items") or data.get("sandboxes") or [])

    async def create(self) -> Dict[str, Any]:
        return await self._call("POST", "/sandboxes", body={}, timeout=120.0)

    async def resume(self, sandbox_id: str) -> Dict[str, Any]:
        return await self._call("POST", f"/sandboxes/{sandbox_id}/resume", timeout=120.0)

    async def pause(self, sandbox_id: str) -> Dict[str, Any]:
        return await self._call("POST", f"/sandboxes/{sandbox_id}/pause", timeout=120.0)


class SandboxShell:
    """The commands and files of one sandbox, over its agent server."""

    def __init__(self, http: httpx.AsyncClient, url: str, session_key: str):
        self.http = http
        self.url = url.rstrip("/")
        self.key = session_key
        # Set by the first refused request. Most callers turn an error into "the check failed", so the
        # reason has to be readable afterwards; see ``OpenHandsComputer._with_fresh_key``.
        self.stale = False

    def _headers(self) -> Dict[str, str]:
        return {"X-Session-API-Key": self.key, "Accept": "application/json"}

    async def alive(self, timeout: float = 15.0) -> Dict[str, Any]:
        resp = await self.http.get(f"{self.url}/server_info", headers=self._headers(), timeout=timeout)
        if resp.status_code == 401:
            self.stale = True
            raise OpenHandsError("session_key_stale", "The sandbox rejected its session key")
        if resp.status_code >= 400:
            raise OpenHandsError("sandbox_not_ready", f"agent server answered HTTP {resp.status_code}")
        return resp.json()

    async def exec(self, command: str, *, timeout: float = 60.0) -> Dict[str, Any]:
        body = {"command": command, "timeout": int(max(1, min(timeout, 1800)))}
        resp = await self.http.post(f"{self.url}/api/bash/execute_bash_command", headers=self._headers(),
                                    json=body, timeout=httpx.Timeout(max(30.0, timeout + 30.0), connect=20.0))
        if resp.status_code == 401:
            self.stale = True
            raise OpenHandsError("session_key_stale", "The sandbox rejected its session key")
        if resp.status_code >= 400:
            raise OpenHandsError("exec_failed", f"bash endpoint answered HTTP {resp.status_code}: {(resp.text or '')[:160]}")
        data = resp.json() if resp.text else {}
        out = data.get("stdout") or ""
        err = data.get("stderr") or ""
        return {"exit_code": data.get("exit_code"), "stdout": out, "stderr": err,
                "output": (out + (("\n" + err) if err else "")).strip()}


class UnconfiguredComputer:
    """Stand-in used when no OpenHands API key is configured.

    Every call fails with the real reason instead of an ``AttributeError``, so the tool that needed
    the computer tells the user "no computer" while the rest of the app keeps running.
    """

    def __init__(self, reason: str = ""):
        self.reason = reason or "No OpenHands API key is configured on this server."
        self.ledger = UsageLedger(None)
        self.capabilities = None

    async def call(self, path: str, payload: Optional[Dict[str, Any]] = None, **_kwargs: Any) -> Dict[str, Any]:
        raise OpenHandsError("computer_unconfigured", f"{self.reason} ({path})")

    def note_activity(self, *_a: Any, **_k: Any) -> None:
        return None

    def run_started(self) -> None:
        return None

    def run_touched(self, *_a: Any, **_k: Any) -> None:
        return None

    def run_finished(self) -> None:
        return None

    async def status(self) -> Dict[str, Any]:
        return {"state": "OFF", "name": "", "error": self.reason, "agent_using": False,
                "agent_connected": False, "idle_seconds": 0, "idle_stop_seconds": IDLE_STOP_S,
                "workspace": LOGICAL_ROOT, "provider": "OpenHands sandbox"}

    async def lifecycle_snapshot(self) -> Dict[str, Any]:
        return await self.status()

    async def ensure_running(self, **_k: Any) -> Dict[str, Any]:
        raise OpenHandsError("computer_unconfigured", self.reason)

    async def stop(self, **_k: Any) -> Dict[str, Any]:
        return {"ok": True, "stopped": False, "reason": "unconfigured"}

    async def maybe_stop(self) -> Dict[str, Any]:
        return {"ok": True, "stopped": False, "reason": "unconfigured"}

    async def adopt(self, **_k: Any) -> Dict[str, Any]:
        return {"ok": True, "adopted": False, "reason": "unconfigured"}

    async def handover(self, **_k: Any) -> Dict[str, Any]:
        raise OpenHandsError("computer_unconfigured", self.reason)

    async def keepalive(self) -> Dict[str, Any]:
        return {"ok": False, "reason": "unconfigured"}

    async def ensure_tools(self) -> Dict[str, Any]:
        return {}

    async def wait_for_tools(self, interval: float) -> None:
        await asyncio.sleep(interval)


# How long a start waits for the toolset: enough to find it complete, not enough to install it.
TOOLS_START_WAIT_S = 10.0
TOOLS_INSTALLING_NOTE = ("[blackthorn] this computer has just started and its command-line tools are still being "
                         "installed. A tool that is missing now is there in a few minutes: go on with other work "
                         "and run this again, instead of installing it yourself.")

# A start that failed for one of these reasons is retried once on a fresh sandbox: the machine,
# not the task, is what broke.
REPLACEABLE_START_CODES = ("sandbox_failed", "start_failed", "sandbox_missing", "sandbox_not_ready",
                           "sandbox_incomplete", "start_timeout")


class CheckpointStore:
    """Workspace snapshots in the private GitHub drive, so a replaced sandbox is not a lost task.

    A paused OpenHands sandbox keeps its disk, which covers restarts. This covers the case that disk
    does not: a sandbox that was deleted or is no longer listed. The drive is an object store, so the
    snapshot is one ``tar.gz`` asset with a manifest — never a live filesystem.
    """

    PATH = "computer/workspace.tar.gz"

    def __init__(self, drive: Any, workspace: str = LOGICAL_ROOT):
        self.drive = drive
        self.workspace = workspace
        self.last: Dict[str, Any] = {}
        self.error = ""

    async def verify(self) -> Dict[str, Any]:
        """Prove the drive answers, once, so a suspended account cannot fail silently for weeks.

        A checkpoint whose every upload is refused looks exactly like a checkpoint that has nothing
        to save. The owner only finds out when a machine is replaced and the work is gone, so the
        answer is checked at startup and reported in ``/api/computer/status``.
        """
        if self.drive is None:
            return {"ok": False, "error": "no drive configured"}
        try:
            files = await asyncio.to_thread(self.drive.list_files)
            self.error = ""
            return {"ok": True, "files": len(files or {})}
        except Exception as exc:  # noqa: BLE001
            self.error = f"{type(exc).__name__}: {str(exc)[:200]}"
            log.error("checkpoint drive is not usable: %s", self.error)
            return {"ok": False, "error": self.error}

    @property
    def enabled(self) -> bool:
        return self.drive is not None

    async def save(self, shell: "SandboxShell") -> Dict[str, Any]:
        import tempfile

        if self.drive is None:
            return {"ok": False, "error": "no checkpoint drive configured"}
        tmp = tempfile.NamedTemporaryFile(suffix=".tar.gz", delete=False)
        tmp.close()
        tar = (f"cd {self.workspace} && tar czf - --exclude=./node_modules --exclude=./.cache "
               f"--exclude=./privacy/tor-data --exclude=./.git/objects . 2>/dev/null | base64 -w0")
        res = await shell.exec(tar, timeout=300)
        if res.get("exit_code") != 0:
            return {"ok": False, "error": f"tar failed: {str(res.get('output'))[:200]}"}
        try:
            with open(tmp.name, "wb") as fh:
                fh.write(base64.b64decode(res.get("stdout") or ""))
            size = os.path.getsize(tmp.name)
            info = await asyncio.to_thread(self.drive.upload, tmp.name, self.PATH)
        except Exception as exc:  # noqa: BLE001 - a checkpoint is durability, not correctness
            return {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:160]}"}
        finally:
            try:
                os.unlink(tmp.name)
            except OSError:
                pass
        self.last = {"ok": True, "path": self.PATH, "at": int(time.time()), "bytes": size,
                     "asset": (info or {}).get("path") or self.PATH}
        return self.last

    async def restore(self, shell: "SandboxShell") -> Dict[str, Any]:
        import tempfile

        if self.drive is None:
            return {"ok": False, "error": "no checkpoint drive configured"}
        tmp = tempfile.NamedTemporaryFile(suffix=".tar.gz", delete=False)
        tmp.close()
        try:
            await asyncio.to_thread(self.drive.download, self.PATH, tmp.name)
            with open(tmp.name, "rb") as fh:
                payload = base64.b64encode(fh.read()).decode()
        except Exception as exc:  # noqa: BLE001 - "no checkpoint yet" is a normal answer
            return {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:160]}"}
        finally:
            try:
                os.unlink(tmp.name)
            except OSError:
                pass
        await shell.exec(f"mkdir -p {self.workspace}", timeout=60)
        for start in range(0, len(payload), MAX_UPLOAD_CHUNK * 8):
            piece = payload[start:start + MAX_UPLOAD_CHUNK * 8]
            res = await shell.exec(f"printf %s {piece} >> /tmp/btsnap.b64", timeout=120)
            if res.get("exit_code") != 0:
                return {"ok": False, "error": "chunk upload failed"}
        res = await shell.exec(f"base64 -d /tmp/btsnap.b64 | tar xzf - -C {self.workspace} && rm -f /tmp/btsnap.b64 && echo restored",
                              timeout=300)
        return {"ok": res.get("exit_code") == 0, "output": str(res.get("output"))[:200]}



class OpenHandsComputer:
    """``/computer/*`` over an OpenHands sandbox, with start-on-demand and stop-when-idle."""

    def __init__(self, http: httpx.AsyncClient, api: SandboxAPI, *, store: Any = None,
                 workspace: str = LOGICAL_ROOT, idle_stop_s: int = IDLE_STOP_S, busy: Any = None,
                 sandbox_id: str = "", checkpoint: Optional[CheckpointStore] = None, privacy: Any = None,
                 sandbox_spec: str = "", tools: Any = None, browser_bundle: Any = None):
        self.http = http
        self.api = api
        self.store = store
        self.workspace = workspace or LOGICAL_ROOT
        self.idle_stop_s = int(idle_stop_s)
        self.busy = busy
        self.checkpoint = checkpoint
        self.privacy = privacy
        self.tools = tools
        self.browser_bundle = browser_bundle
        self.sandbox_spec = sandbox_spec
        self.capabilities = None
        self.key_pool = None
        self.ledger = UsageLedger(store)
        self._lock = asyncio.Lock()
        self._inflight = 0
        self._runs = 0
        self._last_activity = time.time()
        self._last_reason = "startup"
        self._state = "OFF"                 # OFF | STARTING | ON | STOPPING | ERROR
        self._error = ""
        self._sandbox_id = (sandbox_id or os.environ.get("OPENHANDS_SANDBOX_ID") or "").strip()
        self._sandbox: Dict[str, Any] = {}
        self._shell: Optional[SandboxShell] = None
        self._boot = ""                     # boot id the privacy stack was applied to
        self._restored = False
        self._created_at = 0.0
        # Fail closed: the computer is not "ready" until the privacy layer has passed a live probe
        # on this boot. Set BLACKTHORN_PRIVACY_REQUIRED=0 only for a development machine that has no
        # WireGuard profile at all.
        self._privacy_required = (os.environ.get("BLACKTHORN_PRIVACY_REQUIRED") or "1").strip() not in ("0", "false", "no")
        self._privacy_ready = not self._privacy_required
        self._privacy_reason = "not checked yet" if self._privacy_required else "privacy not required by configuration"
        self._privacy_checked_at = 0.0
        self._reverify_task: Optional[asyncio.Task] = None
        # A dead sandbox is replaced, never kept: the id, the reason and the count are reported.
        self._replaced: List[Dict[str, Any]] = []
        self._browser_state: Dict[str, Any] = {"state": "unknown", "detail": ""}
        self._bundle_saved = False
        self._last_replacement = ""
        self._privacy_state: Dict[str, Any] = {}

    # ------------------------------------------------------------------ state
    def _busy(self) -> bool:
        if self._inflight > 0 or self._runs > 0:
            return True
        try:
            return bool(self.busy and self.busy())
        except Exception:  # noqa: BLE001 - an unknown run state must never block a stop decision
            return True

    def agent_using(self) -> bool:
        return self._busy()

    def note_activity(self, reason: str = "") -> None:
        """Touch the idle clock, remembering *what* touched it (so a machine that never idles out
        can be explained instead of guessed at)."""
        self._last_activity = time.time()
        if reason:
            self._last_reason = reason

    def run_started(self) -> None:
        self._runs += 1
        self.note_activity("run_started")

    def run_touched(self, *_args: Any, **_kwargs: Any) -> None:
        self.note_activity("run_touched")

    def run_finished(self) -> None:
        self._runs = max(0, self._runs - 1)
        self.note_activity("run_finished")

    @property
    def runs_active(self) -> int:
        return self._runs

    def idle_seconds(self) -> float:
        return max(0.0, time.time() - self._last_activity)

    # ------------------------------------------------------------- persistence
    async def _stored_id(self) -> str:
        if self.store is None:
            return ""
        try:
            raw = await self.store.get_setting(STATE_KEY)
            return str((json.loads(raw) if raw else {}).get("sandbox_id") or "")
        except Exception:  # noqa: BLE001
            return ""

    async def _save_state(self) -> None:
        if self.store is None:
            return
        try:
            await self.store.set_setting(STATE_KEY, json.dumps({
                "sandbox_id": self._sandbox_id, "state": self._state, "error": self._error,
                "boot": self._boot, "at": time.time()}))
        except Exception:  # noqa: BLE001
            pass

    # -------------------------------------------------------------- lifecycle
    async def _resolve(self, timeout: float) -> Dict[str, Any]:
        """Find our sandbox and make it RUNNING: adopt, resume, or create-and-restore."""
        sid = self._sandbox_id or await self._stored_id()
        self._sandbox_id = sid
        if sid:
            rec = await self.api.find(sid)
            if rec is None:
                log.warning("sandbox %s is gone; a new one will be created from the checkpoint", sid)
                self._sandbox_id = ""
            else:
                status = str(rec.get("status") or "")
                if status == "PAUSED":
                    log.info("resuming sandbox %s", sid)
                    await self.api.resume(sid)
                    rec = await self._wait_running(sid, timeout)
                elif status in ("RUNNING", "STARTING"):
                    rec = await self._wait_running(sid, timeout)
                else:
                    # A sandbox the provider marked ERROR/FAILED/TERMINATED is not coming back, and
                    # every tool call against it used to fail forever because this id was kept and
                    # re-read on each attempt. Forget it and build the replacement now.
                    log.warning("sandbox %s is %s; replacing it with a new one", sid, status)
                    await self._note_replaced(sid, status)
                    self._sandbox_id = ""
                    self._shell = None
                    self._boot = ""
                    return await self._create(timeout)
                return rec
        return await self._create(timeout)

    async def _note_replaced(self, sid: str, status: str) -> None:
        """Record why a sandbox was abandoned, so the reason survives into /api/computer/status."""
        self._replaced.append({"sandbox": sid, "state": status, "at": int(time.time())})
        del self._replaced[:-5]
        self._last_replacement = f"the previous sandbox reported {status}"
        try:
            self._sandbox_id = ""
            await self._save_state()    # the forgotten id must not be re-read after a restart
        except Exception:  # noqa: BLE001
            pass

    async def _create(self, timeout: float) -> Dict[str, Any]:
        created = await self.api.create()
        sid = str(created.get("id") or "")
        if not sid:
            raise OpenHandsError("create_failed", "OpenHands created no sandbox")
        self._sandbox_id = sid
        self._created_at = time.time()
        self._restored = False
        log.info("sandbox created: %s", sid)
        await self._save_state()
        return await self._wait_running(sid, timeout)

    async def _wait_running(self, sid: str, timeout: float) -> Dict[str, Any]:
        deadline = time.time() + max(30.0, timeout)
        delay, last = 1.5, "unknown"
        while time.time() < deadline:
            rec = await self.api.find(sid)
            if rec is None:
                # find() already retried; a None here is a real disappearance, not a blip.
                raise OpenHandsError("sandbox_missing", f"Sandbox {sid} disappeared while starting")
            status = str(rec.get("status") or "")
            last = status or last
            if status == "RUNNING" and self._agent_url(rec):
                return rec
            if status in ("ERROR", "FAILED", "TERMINATED", "DELETED"):
                raise OpenHandsError("start_failed", f"The sandbox reported state {status}")
            await asyncio.sleep(delay)
            delay = min(delay * 1.5, 8.0)
        raise OpenHandsError("start_timeout",
                             f"The sandbox was still {last} after {int(timeout)}s; the next task will attach to it")

    @staticmethod
    def _agent_url(rec: Dict[str, Any]) -> str:
        for item in rec.get("exposed_urls") or []:
            if str(item.get("name")) == "AGENT_SERVER":
                return str(item.get("url") or "")
        return ""

    async def _attach(self, rec: Dict[str, Any], timeout: float) -> None:
        """Point at the live agent server and prove it answers.

        The ``session_api_key`` rotates on every resume, so the key always comes from the record just
        read; a stale one answers 401 and is re-read once before giving up.
        """
        sid = str(rec.get("id") or self._sandbox_id)
        self._sandbox_id, self._sandbox = sid, rec
        url = self._agent_url(rec)
        key = str(rec.get("session_api_key") or "")
        if not url or not key:
            raise OpenHandsError("sandbox_incomplete", "OpenHands did not expose an agent server for this sandbox")
        shell = SandboxShell(self.http, url, key)
        deadline = time.time() + max(20.0, min(timeout, 180.0))
        while True:
            try:
                await shell.alive(timeout=20.0)
                break
            except OpenHandsError as exc:
                if time.time() >= deadline:
                    raise OpenHandsError("sandbox_not_ready",
                                         f"The sandbox is running but its agent server is not answering ({exc.message})") from exc
                if exc.code == "session_key_stale":
                    fresh = await self.api.find(sid)
                    if fresh is not None:
                        key = str(fresh.get("session_api_key") or key)
                        url = self._agent_url(fresh) or url
                        shell = SandboxShell(self.http, url, key)
                await asyncio.sleep(2.0)
        self._shell = shell
        self._netns_ok = None
        self._state, self._error = "ON", ""

    async def _boot_id(self) -> str:
        """A pod that resumed is a new boot: processes, nftables rules and /etc changes are gone.

        The kernel's id belongs to the host, which can stay the same when the container is replaced.
        With that alone the toolset counted as installed on a machine that had just lost it, so the
        start of the container's first process is part of the answer.
        """
        if self._shell is None:
            return ""
        try:
            res = await self._shell.exec(BOOT_ID_CMD, timeout=20)
            return str(res.get("stdout") or "").strip() or "unknown"
        except OpenHandsError:
            return ""

    async def _after_start(self) -> None:
        """Everything that must exist on *every* fresh boot of the sandbox."""
        assert self._shell is not None
        await self._shell.exec(f"mkdir -p {self.workspace}/.blackthorn_jobs {self.workspace}/privacy", timeout=60)
        if self._created_at and not self._restored and self.checkpoint is not None and self.checkpoint.enabled:
            restored = await self.checkpoint.restore(self._shell)
            self._restored = True
            log.info("checkpoint restore on new sandbox: %s", "ok" if restored.get("ok") else restored.get("error"))
        self._boot = await self._boot_id()
        # Privacy comes before anything else that touches the network. A failure is recorded and the
        # caller refuses to mark the computer ready; it is never swallowed into "usable anyway".
        await self._ensure_privacy_gate()
        if not self._privacy_ready:
            log.warning("privacy gate closed on %s: %s; local operations remain available",
                        self._boot[:8], self._privacy_reason)
        if self.capabilities is not None:
            # The drive-hosted catalog is the authoritative copy of the skill libraries. The server
            # downloads the bundle and hands it to the machine, so this needs no egress from the
            # sandbox and runs on every boot, whatever the privacy gate decided. The provisioner
            # below then finds the catalog present and only adds binaries and links.
            try:
                caps = await self.capabilities.ensure(self, kind="computer")
                log.info("capabilities on %s: version %s restored=%s skills=%s tools=%s",
                         self._boot[:8], str(caps.get("version") or "")[:12], caps.get("restored"),
                         caps.get("skills"), caps.get("tools"))
                if not caps.get("ok"):
                    log.warning("capability catalog did not verify on %s: %s", self._boot[:8],
                                str(caps.get("error") or "unknown")[:200])
            except Exception as exc:  # noqa: BLE001 - the provisioner's own clone path still runs
                log.error("capability restore failed: %s: %s", type(exc).__name__, str(exc)[:200])
        if self.tools is not None and self._privacy_ready:
            # The toolset belongs to the machine, not to the model: re-created here on every
            # fresh boot so a replaced sandbox is never an empty machine.
            await self._start_tools(replay=True)
        elif self.tools is not None:
            log.info("tools on %s deferred until privacy is verified", self._boot[:8])

    _tools_task: Optional[asyncio.Task] = None

    def _tools_installing(self) -> bool:
        return self._tools_task is not None and not self._tools_task.done()

    async def _start_tools(self, *, replay: bool = False) -> None:
        """Check the toolset, and install it beside the work instead of in front of it.

        A restarted container has lost every package, and putting them back over the tunnel takes
        minutes (measured: more than six). The start waited for all of it while holding the lock, so
        a restart did not answer for eight minutes and the next one had to queue behind it, on a
        computer whose network and browser were ready after forty seconds. A check that finds
        everything present is done within the wait; an install goes on in the background.
        """
        shell, boot = self._shell, self._boot
        self.tools_due = False

        async def _install() -> None:
            try:
                state = await self.tools.ensure(shell, boot)
                log.info("tools on %s: %s skills", boot[:8], state.get("skills"))
            except Exception as exc:  # noqa: BLE001 - a failed install must not take the computer down
                log.error("tool provisioning failed: %s", type(exc).__name__)
                return
            if replay and hasattr(self.tools, "replay"):
                # Whatever the agent installed itself comes back too, without being asked.
                try:
                    log.info("install ledger replayed: %s", await self.tools.replay(shell))
                except Exception as exc:  # noqa: BLE001
                    log.warning("install replay failed: %s", type(exc).__name__)

        if self._tools_installing():
            self._tools_task.cancel()     # it was installing on a container that is gone
        task = self._tools_task = asyncio.create_task(_install())
        await asyncio.wait({task}, timeout=TOOLS_START_WAIT_S)

    async def _refresh_shell_key(self) -> bool:
        """Re-read the sandbox record after a resume rotated its session key.

        ``session_api_key`` changes on every resume, and the privacy gate, the tool provisioner and
        ``/computer/exec`` all hold a ``SandboxShell`` that was built with the old one. Measured live:
        after a sandbox reboot the app kept answering "The sandbox rejected its session key" from
        ``privacy_verify`` while a fresh client with the current key could run commands - the machine
        was up and the app simply never looked again. One re-read rebuilds the shell in place.
        """
        sid = self._sandbox_id
        if not sid:
            return False
        rec = await self.api.find(sid)
        if rec is None:
            return False
        if str(rec.get("status") or "") in ("PAUSED", "MISSING", "ERROR"):
            # Nothing answers there any more. Let go of it, so the next task starts the computer and
            # the power loop takes it over when somebody else does.
            log.info("key refresh: sandbox %s is %s; detached", sid, rec.get("status"))
            self._sandbox, self._shell, self._netns_ok = rec, None, None
            self._state, self._privacy_ready = "OFF", False
            self._privacy_reason = "the computer is off"
            return False
        key = str(rec.get("session_api_key") or "")
        url = self._agent_url(rec)
        if not key or not url:
            return False
        shell = SandboxShell(self.http, url, key)
        try:
            await shell.alive(timeout=20.0)
        except OpenHandsError as exc:
            log.warning("key refresh: the sandbox still refuses the current key (%s)", exc.code)
            return False
        self._sandbox, self._shell = rec, shell
        self._netns_ok = None
        # A new key means a restarted machine: no tunnel, no kill switch, whatever was proven before.
        self._privacy_ready = False
        self._privacy_reason = "the computer was restarted; its privacy layer is checked again"
        log.info("key refresh: re-attached to sandbox %s with the rotated session key", sid)
        return True

    async def _with_fresh_key(self, call):
        """Await ``call()``, healing a rotated session key once instead of failing the operation.

        A refused key also counts when the call swallowed it. The privacy checks answer "failed" to
        every error, so after a restart from outside this process the watchdog reported a dead tunnel
        every 30 seconds, for ever, and the agent had no internet: nobody asked for the new key.
        """
        shell, refused, result = self._shell, None, None
        try:
            result = await call()
        except OpenHandsError as exc:
            if exc.code != "session_key_stale":
                raise
            refused = exc
        if refused is None and not getattr(shell, "stale", False):
            return result
        if self._shell is shell:                # else another caller has already renewed it
            await self._refresh_shell_key()
        if self._shell is None or self._shell is shell:
            if refused is not None:
                raise refused
            return result
        return await call()

    async def _ensure_privacy_gate(self) -> bool:
        """Run the privacy gate and record the result. Never returns True without a live pass.

        ``enforce`` re-applies and re-verifies when the state is stale or failing, so this is also
        the recovery path after a resume, a dropped tunnel or a restart. The computer is set to
        ``BLOCKED`` while the gate is closed, which every tool call checks.
        """
        was_open = bool(getattr(self, "_privacy_ready", False))
        if not getattr(self, "_privacy_required", True):
            self._privacy_ready = True
            self._privacy_reason = "privacy not required by configuration"
            return True
        if self.privacy is None or self._shell is None:
            self._privacy_ready = False
            self._privacy_reason = "no privacy layer is configured" if self.privacy is None else "not attached"
            self._privacy_checked_at = time.time()
            # An attached machine still serves local files and commands; only egress is denied.
            self._state = "ON" if self._shell is not None else "BLOCKED"
            self._error = self._privacy_reason
            return False
        try:
            if hasattr(self.privacy, "enforce"):
                result = await self._with_fresh_key(lambda: self.privacy.enforce(self._shell))
            else:  # a test double or an older manager: only an explicit "ready" counts
                st = await self.privacy.ensure(self._shell)
                result = {"ok": (st or {}).get("ready") is True,
                          "reason": (st or {}).get("error") or "not verified",
                          "state": st or {}}
        except Exception as exc:  # noqa: BLE001 - any gate failure is a closed gate
            result = {"ok": False, "reason": f"{type(exc).__name__}: {str(exc)[:160]}", "state": {}}
        self._privacy_ready = bool(result.get("ok"))
        reason = str(result.get("reason") or ("verified" if self._privacy_ready else "not verified")).strip().splitlines()[0][:300]
        if not self._privacy_ready and reason.lower() == "verified":
            reason = "privacy verification failed"
        self._privacy_reason = reason
        self._privacy_state = result.get("state") or {}
        self._privacy_checked_at = time.time()
        if self._privacy_ready:
            if self._state == "BLOCKED":
                self._state = "ON"
            self._error = ""
            self.tools_due = self.tools_due or not was_open
            log.info("privacy verified on %s (%s)", self._boot[:8], self._privacy_reason)
            self._schedule_reverify()
        else:
            self._state = "ON" if self._shell is not None else "BLOCKED"
            self._error = self._privacy_reason
            log.warning("privacy gate closed on %s: %s; local operations remain available",
                        self._boot[:8], self._privacy_reason)
            # Fail closed on the machine itself, not only in this process: with no passing proof,
            # drop egress and remove the resolver until a later apply and verify succeed.
            try:
                await self.privacy.quarantine(self._shell)
            except Exception as exc:  # noqa: BLE001 - quarantine is best effort; the block still holds
                log.warning("privacy quarantine failed: %s", type(exc).__name__)
        return self._privacy_ready

    _reopen_task: Optional[asyncio.Task] = None
    _reopen_started_at = 0.0
    _reopen_ended_at = 0.0

    async def _reopen_gate(self, wait: float = PRIVACY_REOPEN_WAIT_S) -> bool:
        """Repair a closed gate because a command is waiting, and give the repair its first ``wait`` seconds.

        Only network tools used to do this. A shell command ran in a namespace without a network, so
        every name failed to resolve, and nothing repaired the gate until somebody looked at the
        computer panel: one failed probe could leave an agent offline for the rest of its task. The
        repair is shared by every waiting command and goes on after the wait is over; a command that
        arrives later than that does not wait, so local work goes on during a long repair.
        """
        task = self._reopen_task
        if task is None or task.done():
            if time.time() - self._reopen_ended_at < PRIVACY_REOPEN_EVERY_S:
                return self._privacy_ready
            self._reopen_started_at = time.time()
            log.info("a command found the privacy gate closed (%s); re-verifying", self._privacy_reason)

            async def _repair() -> None:
                try:
                    await self._ensure_privacy_gate()
                finally:
                    self._reopen_ended_at = time.time()

            task = self._reopen_task = asyncio.create_task(_repair())
            # Nobody may be waiting any more when it ends; an unread failure is only noise in the log.
            task.add_done_callback(lambda done: done.cancelled() or done.exception())
        await asyncio.wait({task}, timeout=max(0.0, self._reopen_started_at + wait - time.time()))
        return self._privacy_ready

    async def ensure_running(self, *, timeout: float = START_TIMEOUT_S) -> Dict[str, Any]:
        """Attach to the sandbox and make its local filesystem/shell available.

        Privacy is evaluated before the machine is handed back, but it gates *external network
        access*, not the computer itself. A failed or missing privacy layer still returns an
        attached machine with ``external_blocked=True`` and a quarantine in place; only the
        network-facing tools refuse work.
        """
        self.note_activity("ensure_running")
        async with self._lock:
            if self._state == "ON" and self._shell is not None:
                # Never hand back an attached machine on the strength of a remembered flag. A
                # redeploy keeps the sandbox but loses the process; the persisted "ready" may
                # describe a previous boot, so re-run the gate before any use.
                await self._ensure_privacy_gate()
                if self._privacy_ready:
                    await self.provision_browser()
                return {"ok": True, "sandbox": self._sandbox_id, "state": "ON", "reused": True,
                        "local_ready": True, "privacy_ready": self._privacy_ready,
                        "privacy_verified": self._privacy_ready,
                        "external_ready": self._privacy_ready,
                        "external_blocked": not self._privacy_ready,
                        "privacy_reason": None if self._privacy_ready else self._privacy_reason}
            self._state = "STARTING"
            try:
                rec = await self._resolve(timeout)
                await self._attach(rec, timeout)
            except OpenHandsError as exc:
                # A start that fails on the provider's side (a broken image, a sandbox that died
                # while attaching, a pod that never answered) is retried once on a brand-new
                # sandbox instead of leaving the computer unusable until a human intervenes.
                if exc.code not in REPLACEABLE_START_CODES:
                    raise
                log.warning("computer start failed (%s: %s); replacing the sandbox", exc.code,
                            str(exc.message)[:160])
                dead, self._sandbox_id = self._sandbox_id, ""
                self._shell, self._boot = None, ""
                if dead:
                    await self._note_replaced(dead, exc.code)
                self._last_replacement = f"the computer could not start ({exc.code}); a new one was built"
                rec = await self._create(timeout)
                await self._attach(rec, timeout)
            await self._after_start()
            # The machine is attached even when privacy failed. Local file and shell operations
            # must not disappear because an external tunnel is unavailable; the quarantine applied
            # by the gate keeps egress closed until a later passing probe.
            self._state = "ON"
            self._error = "" if self._privacy_ready else self._privacy_reason
            self.note_activity("ready")
            if self._privacy_ready:
                await self.provision_browser()
            await self.ledger.open_interval(self._sandbox_id)
            await self._save_state()
            return {"ok": True, "sandbox": self._sandbox_id, "state": "ON",
                    "url": self._agent_url(rec), "created": bool(self._created_at),
                    "local_ready": True, "privacy_ready": self._privacy_ready,
                    "privacy_verified": self._privacy_ready,
                    "external_ready": self._privacy_ready,
                    "external_blocked": not self._privacy_ready,
                    "privacy_reason": None if self._privacy_ready else self._privacy_reason}

    async def provision_browser(self) -> Dict[str, Any]:
        """Warm the browser before anyone asks for it.

        A fresh sandbox has neither the Camoufox package nor its ~200MB bundle; installing both
        inside a browse call outlasts the tool's budget. The warm-up runs detached, so attaching
        does not wait for it.
        """
        if self._shell is None:
            return {"ok": False, "reason": "not attached"}
        ready = "/workspace/.blackthorn/browser_ready"
        try:
            if await self._browser_ready_async(ready):
                self._browser_state = {"state": "ready", "detail": "the browser answered on this machine"}
                self._store_bundle_once()
                return {"ok": True, "warm": True}
            # The install is fetched once and then restored from the private drive, so a replaced
            # sandbox does not download ~200 MB from the public CDN again (which, through the
            # privacy layer and on a small disk, is exactly what failed and left a dead machine).
            bundle = self.browser_bundle
            if bundle is not None and bundle.enabled:
                if await bundle.stored():
                    self._browser_state = {"state": "restoring", "detail": "restoring the stored browser"}
                    restored = await bundle.restore(self._shell)
                    if restored.get("ok"):
                        await self._shell.exec(f"mkdir -p /workspace/.blackthorn && touch {ready}", timeout=30)
                        self._browser_state = {"state": "restored",
                                               "detail": f"restored {restored.get('bytes', 0)} bytes from the drive"}
                        log.info("browser restored from the drive")
                        await self._warm_restored(ready)
                        return {"ok": True, "warm": True, "restored": True}
                    log.warning("browser restore failed (%s); falling back to a download",
                                str(restored.get("error"))[:160])
                    self._browser_state = {"state": "download", "detail": str(restored.get("error"))[:200]}
            self._browser_state = {"state": "downloading", "detail": "fetching the browser once"}
            asset = Path(__file__).with_name("computer_assets") / "browse.py"
            content = base64.b64encode(asset.read_bytes()).decode()
            await self._shell.exec(f"mkdir -p /workspace/.blackthorn/bin && printf %s '{content}' | "
                                   "base64 -d > /workspace/.blackthorn/bin/browse.py", timeout=60)
            # One warm-up at a time: a second daemon on the same cache directory was how a
            # download collided with itself ("Directory not empty") and left the machine wedged.
            cmd = ("if pgrep -f 'browse[.]py --warm' >/dev/null; then echo already_running; else "
                   f"nohup bash -c '{PERSIST_PREFIX}env -u LD_PRELOAD timeout 900 python3 "
                   "/workspace/.blackthorn/bin/browse.py --warm > /tmp/bt_warm.out 2>&1' "
                   ">/dev/null 2>&1 & echo started; fi")
            await self._shell.exec(cmd, timeout=30)
            return {"ok": True, "warm": False, "started": True}
        except Exception as exc:  # noqa: BLE001 - a warm-up must never fail an attach
            log.warning("browser warm-up did not start: %s", type(exc).__name__)
            return {"ok": False, "error": type(exc).__name__}

    async def _browser_ready_async(self, marker: str) -> bool:
        """Is a working browser already on this machine?

        Existence is the signal, not size: the marker is written by the browser daemon once the
        browser is up, and an earlier build wrote it as an empty file. Requiring content made a
        provisioned machine look cold on every attach, which restarted the install beside the
        browser that was already running.
        """
        try:
            check = await self._shell.exec(f"test -e {marker} && echo ready", timeout=20)
        except Exception:  # noqa: BLE001 - an unreadable machine is simply "not ready"
            return False
        return "ready" in str(check.get("output") or check.get("stdout") or "")

    def _store_bundle_once(self) -> None:
        """After the browser works, keep a copy so the next machine restores instead of downloads."""
        bundle = self.browser_bundle
        if bundle is None or not bundle.enabled or self._bundle_saved or self._shell is None:
            return
        self._bundle_saved = True

        async def _save() -> None:
            try:
                result = await bundle.save(self._shell)
                log.info("browser bundle %s: %s", "stored" if result.get("ok") else "not stored",
                         str(result.get("error") or result.get("bytes"))[:160])
                if result.get("ok"):
                    self._browser_state = {"state": "stored",
                                           "detail": f"{result.get('bytes', 0)} bytes kept in the drive"}
                else:
                    # Said out loud: a cache that silently never saves is discovered on the day a
                    # machine is replaced, which is the worst possible moment.
                    self._browser_state = {"state": "not_stored",
                                           "detail": str(result.get("error") or "")[:200]}
            except Exception as exc:  # noqa: BLE001 - durability of a cache is never fatal
                log.warning("browser bundle upload failed: %s", type(exc).__name__)

        try:
            asyncio.create_task(_save())
        except RuntimeError:  # no running loop (never expected in the app)
            self._bundle_saved = False

    async def _warm_restored(self, marker: str) -> None:
        """Start the restored browser so the first real page load is not a cold start."""
        try:
            cmd = ("nohup bash -c 'env -u LD_PRELOAD timeout 900 python3 /workspace/.blackthorn/bin/browse.py "
                   f"--warm > /tmp/bt_warm.out 2>&1' >/dev/null 2>&1 & echo started")
            if not await self._browser_ready_async("/workspace/.blackthorn/bin/browse.py"):
                await self._shell.exec(cmd, timeout=30)
        except Exception as exc:  # noqa: BLE001
            log.warning("warm-up of the restored browser did not start: %s", type(exc).__name__)

    @property
    def attached(self) -> bool:
        return self._state == "ON" and self._shell is not None

    @property
    def linked(self) -> bool:
        """The agent server is reachable, even if the privacy gate currently blocks its use."""
        return self._shell is not None

    async def reapply_privacy(self) -> Dict[str, Any]:
        if self.privacy is None or self._shell is None:
            return {"ok": False, "error": "not attached"}
        ok = await self._ensure_privacy_gate()
        return {**self._privacy_state, "ok": ok, "ready": self._privacy_ready,
                "error": None if ok else self._privacy_reason}

    async def _privacy_check(self) -> Dict[str, Any]:
        """The layer's own check (probe, then one repair), or the bare probe of an older manager."""
        check = getattr(self.privacy, "check", None) or self.privacy.probe
        return await self._with_fresh_key(lambda: check(self._shell))

    async def privacy_probe(self) -> Dict[str, Any]:
        """Is the privacy layer still up on an attached machine? Cheap enough to poll often."""
        if self.privacy is None or self._shell is None:
            return {"ok": False, "detail": "not attached"}
        return await self.privacy.probe(self._shell)

    async def privacy_watchdog(self) -> Dict[str, Any]:
        """Continuous enforcement: probe often, re-verify when the proof expires, recover if it can.

        A probe that fails is given one targeted repair first (``PrivacyManager.check``); the kernel
        rule holds meanwhile, so nothing can leave the wrong way. When the repair does not help, or
        the kernel rule itself is missing, the gate closes (``BLOCKED``), so the next tool call is
        refused even before the re-apply finishes. A successful recovery reopens it. Nothing here
        reports "verified" without a fresh passing probe.
        """
        if not self._privacy_required:
            return {"ok": True, "reason": "privacy not required by configuration"}
        if self.privacy is None or self._shell is None:
            return {"ok": False, "reason": "not attached"}
        probe = await self._privacy_check()
        if self._shell is None:
            return {"ok": False, "reason": self._privacy_reason}
        if not probe.get("ok"):
            log.warning("privacy probe failed (%s); closing the gate and re-applying", probe.get("detail"))
            self._privacy_ready = False
            self._privacy_reason = str(probe.get("detail") or "probe failed")
            self._privacy_checked_at = time.time()
            self._state = "ON" if self._shell is not None else "BLOCKED"
            self._error = self._privacy_reason
            ok = await self._ensure_privacy_gate()
            return {"ok": ok, "reason": self._privacy_reason, "recovered": ok,
                    "detail": probe.get("detail")}
        try:
            state = await self._with_fresh_key(lambda: self.privacy.status(self._shell))
        except Exception as exc:  # noqa: BLE001 - an unreadable state closes the gate
            state = {"ready": False, "error": f"{type(exc).__name__}"}
        self._privacy_state = state
        if state.get("ready"):
            self._privacy_ready = True
            self._privacy_reason = "verified"
            self._privacy_checked_at = time.time()
            if self._state == "BLOCKED":
                self._state, self._error = "ON", ""
            return {"ok": True, "reason": "verified"}
        log.warning("privacy verification is not current (%s); re-verifying", state.get("error"))
        ok = await self._ensure_privacy_gate()
        return {"ok": ok, "reason": self._privacy_reason}

    async def adopt(self, *, throttle_s: float = 60.0) -> Dict[str, Any]:
        """Take responsibility for a sandbox a previous process started (a redeploy forgets it)."""
        if self._state == "ON" and self._shell is not None:
            return {"ok": True, "adopted": False, "reason": "already_on", "sandbox": self._sandbox_id}
        sid = self._sandbox_id or await self._stored_id()
        if not sid:
            # A deploy on an ephemeral disk loses the stored id while OpenHands keeps the machine
            # running. Discover it instead of leaving the computer unhardened until someone logs in:
            # the privacy layer must not depend on a record this process happened to keep.
            try:
                running = [x for x in await self.api.list()
                           if str(x.get("status") or "") == "RUNNING"]
            except Exception as exc:  # noqa: BLE001
                log.warning("sandbox discovery failed: %s", type(exc).__name__)
                running = []
            if running:
                running.sort(key=lambda x: str(x.get("created_at") or ""), reverse=True)
                sid = str(running[0].get("id") or "")
                if sid:
                    self._sandbox_id = sid
                    log.info("discovered running sandbox %s (no stored id)", sid)
        if not sid:
            return {"ok": True, "adopted": False, "reason": "unknown"}
        rec = await self.api.find(sid)
        if rec is None:
            return {"ok": True, "adopted": False, "reason": "absent", "sandbox": sid}
        if str(rec.get("status") or "") != "RUNNING":
            self._sandbox_id = sid
            self._state = "OFF"
            return {"ok": True, "adopted": False, "reason": "not_running", "state": str(rec.get("status"))}
        self._sandbox_id = sid
        try:
            await self._attach(rec, 60.0)
        except OpenHandsError as exc:
            self._state, self._error = "ERROR", exc.message
            return {"ok": False, "adopted": False, "reason": "attach_failed", "detail": exc.message}
        # An adopt follows an application restart, and the sandbox may have been resumed from a
        # paused container in the meantime: the privacy processes are gone even though the files
        # that describe them are still on disk. The gate re-applies and re-verifies; if it cannot,
        # the computer is BLOCKED rather than quietly left unprotected.
        self._boot = self._boot or await self._boot_id()
        await self._ensure_privacy_gate()
        # A redeploy cannot know when the previous process last saw work; start the idle clock now so
        # an abandoned machine is still stopped after the full window instead of never.
        if self._privacy_ready and self.tools is not None and self._shell is not None:
            await self._start_tools()
        self.note_activity("adopt")
        await self.ledger.open_interval(sid)
        await self._save_state()
        log.info("adopted running sandbox %s (privacy %s)", sid, "verified" if self._privacy_ready else "BLOCKED")
        return {"ok": True, "adopted": True, "sandbox": sid,
                "privacy_ready": self._privacy_ready, "privacy_reason": self._privacy_reason}

    # ------------------------------------------------------------- computer API
    async def call(self, path: str, payload: Optional[Dict[str, Any]] = None, *, method: str = "POST",
                   timeout: float = 90, idempotent: bool = True) -> Dict[str, Any]:
        payload = payload or {}
        self.note_activity(f"tool:{path}")
        self._inflight += 1
        try:
            if self._shell is None or self._state != "ON":
                # A call that arrives while the computer is still starting waits for that start and
                # for the privacy gate it runs. It used to see the already-attached shell, skip the
                # wait, and run a second privacy enforcement beside the first one, then refuse the
                # call when that did not pass at once.
                await self.ensure_running()
            # A cached "ready" is not a live proof. Probe the sockets and the kernel rule before
            # any network-facing call; a dead tunnel closes the external gate. A file read or write
            # has no use for the answer, and one measured seconds ago is still an answer: asking
            # again before every single call added seconds to each of them.
            if (self._state == "ON" and self._shell is not None and self._privacy_ready
                    and self.privacy is not None
                    and (path in EXTERNAL_PATHS or path == "/computer/exec")
                    and time.time() - self._privacy_checked_at >= PRIVACY_PROBE_REUSE_S):
                try:
                    probe = await self._privacy_check()
                except Exception as exc:  # noqa: BLE001 - an unreadable probe is a closed gate
                    probe = {"ok": False, "detail": type(exc).__name__}
                if not probe.get("ok"):
                    self._privacy_ready = False
                    self._privacy_reason = str(probe.get("detail") or "privacy probe failed")
                    self._privacy_checked_at = time.time()
                    self._error = self._privacy_reason
                    log.warning("privacy probe closed external access: %s", self._privacy_reason)
                else:
                    self._privacy_checked_at = time.time()
            if self._shell is None:
                # That question found the machine paused from outside: start it again.
                await self.ensure_running()
            # ``network`` marks a command that is pointless, or harmful, without one: a browser started
            # in an empty namespace stays there for as long as it lives, and every page it is asked for
            # fails as an unknown host long after the computer's own network is back.
            needs_network = path in EXTERNAL_PATHS or bool(payload.get("network"))
            if (path == "/computer/exec" and not needs_network and not self._privacy_ready
                    and self._privacy_required and self._shell is not None and self._state == "ON"):
                await self._reopen_gate()
            if needs_network and not self._privacy_ready:
                # One recovery attempt, then refuse only this external operation. The computer
                # itself stays attached for local files and commands.
                if self._shell is not None:
                    await self._ensure_privacy_gate()
                if not self._privacy_ready:
                    raise OpenHandsError(
                        "privacy_blocked",
                        "External network access is blocked until privacy is verified; "
                        "local file and shell operations remain available.")
            if self._state != "ON" or self._shell is None:
                await self.ensure_running()
            try:
                return await self._dispatch(path, payload, timeout)
            except OpenHandsError as exc:
                if exc.code not in ("session_key_stale", "sandbox_not_ready", "openhands_unreachable"):
                    raise
                # The pod restarted or the key rotated mid-call: re-attach once and retry the call.
                log.warning("computer call %s failed (%s); re-attaching", path, exc.code)
                self._state, self._shell = "OFF", None
                await self.ensure_running()
                return await self._dispatch(path, payload, timeout)
        finally:
            self._inflight -= 1
            self.note_activity(f"tool_done:{path}")

    async def _netns_available(self) -> bool:
        """Can local commands be confined to a network namespace with no interfaces?

        The kernel quarantine is the primary guard. This is a second, per-command guard for
        ``/computer/exec`` when privacy is unverified: even a command the agent invents cannot open
        an external socket. It is cached for the life of the attach.
        """
        cached = getattr(self, "_netns_ok", None)
        if cached is not None:
            return bool(cached)
        if self._shell is None:
            return False
        try:
            res = await self._shell.exec("sudo -n unshare -n true", timeout=20)
            self._netns_ok = res.get("exit_code") == 0
        except Exception:  # noqa: BLE001 - absence of the guard must not crash local tools
            self._netns_ok = False
        return bool(self._netns_ok)

    async def _dispatch(self, path: str, payload: Dict[str, Any], timeout: float) -> Dict[str, Any]:
        shell = self._shell
        if shell is None:
            raise OpenHandsError("computer_off", "The computer is not attached")
        if path == "/computer/exec":
            cwd = str(payload.get("cwd") or ".").strip() or "."
            command = str(payload.get("command") or "")
            secs = float(payload.get("timeout_seconds") or 60)
            isolated = not self._privacy_ready and await self._netns_available()
            prefix = ("" if self.privacy is None else PrivacyManager.offline_prefix(self._privacy_reason)
                      if isolated else PrivacyManager.env_prefix())
            wrapped = (f"cd {shlex_quote(cwd)} 2>/dev/null || cd {self.workspace}; {prefix}"
                       f"{PERSIST_PREFIX}{command}")
            if isolated:
                # No interfaces in the new namespace: local files, compilers and scripts still
                # run, while an accidental curl/git/pip cannot leave the machine.
                wrapped = ("sudo -n unshare -n -- setpriv --reuid=10001 --regid=10001 --init-groups "
                           f"bash -c {shlex_quote(wrapped)}")
            else:
                # The agent writes for bash; the sandbox's own shell is /bin/sh.
                wrapped = f"bash -c {shlex_quote(wrapped)}"
            res = await shell.exec(wrapped, timeout=min(secs, 1800))
            code = res.get("exit_code")
            if code == 0 and self.tools is not None and hasattr(self.tools, "record_command"):
                # Remember what was installed, so a replaced sandbox gets it back automatically.
                try:
                    await self.tools.record_command(shell, command)
                except Exception as exc:  # noqa: BLE001 - bookkeeping must not fail a command
                    log.warning("install ledger update failed: %s", type(exc).__name__)
            output = str(res.get("output") or "")
            if self._tools_installing() and re.search(r"not found|Could not get lock|Unable to locate package", output):
                output = output.rstrip() + "\n" + TOOLS_INSTALLING_NOTE
            return {"ok": code == 0, "output": output, "exit_code": code, "stdout": str(res.get("stdout") or "")}
        if path == "/computer/read_file":
            target = self._abs(str(payload.get("path") or ""))
            res = await shell.exec(f"base64 -w0 -- {shlex_quote(target)} 2>/dev/null; echo; echo __RC=$?", timeout=120)
            out = str(res.get("stdout") or "")
            if "__RC=0" not in out:
                return {"ok": False, "error": f"cannot read {target}", "path": target}
            body = out.rsplit("__RC=0", 1)[0].strip()
            try:
                text = base64.b64decode(body).decode("utf-8", "replace")
            except Exception:  # noqa: BLE001
                return {"ok": False, "error": "the file is not decodable text", "path": target}
            return {"ok": True, "path": target, "content": text}
        if path == "/computer/write_file":
            target = self._abs(str(payload.get("path") or ""))
            content = str(payload.get("content") or "")
            data = base64.b64encode(content.encode()).decode()
            # A private staging file per write, decoded into place under a private name and then
            # renamed, so a reader only ever sees a complete file. One shared staging name let two
            # concurrent writes (a helper-script upload while the agent writes a file, or two helper
            # uploads in one step) append their chunks into one stream: both decoded to garbage,
            # which left the computer's catalog script failing with a SyntaxError on line 1.
            token = uuid.uuid4().hex
            staging = f"/tmp/btwrite.{token}.b64"
            incoming = f"{target}.incoming.{token}"
            try:
                res = await shell.exec(f"mkdir -p $(dirname {shlex_quote(target)}) && : > {shlex_quote(staging)}", timeout=60)
                if res.get("exit_code") != 0:
                    return {"ok": False, "error": "cannot create the staging file for this write"}
                for start in range(0, len(data), MAX_UPLOAD_CHUNK):
                    res = await shell.exec(f"printf %s {data[start:start + MAX_UPLOAD_CHUNK]} >> {shlex_quote(staging)}",
                                           timeout=60)
                    if res.get("exit_code") != 0:
                        return {"ok": False, "error": "write failed while transferring content"}
                res = await shell.exec(f"base64 -d {shlex_quote(staging)} > {shlex_quote(incoming)} "
                                       f"&& mv -f {shlex_quote(incoming)} {shlex_quote(target)} "
                                       f"|| {{ cat {shlex_quote(incoming)} > {shlex_quote(target)} && rm -f {shlex_quote(incoming)}; }} "
                                       f"&& wc -c < {shlex_quote(target)}", timeout=120)
                if res.get("exit_code") != 0:
                    return {"ok": False, "error": f"cannot write {target}: {str(res.get('output') or res.get('stderr'))[:160]}"}
                try:
                    size = int(str(res.get("stdout") or "0").strip().splitlines()[-1])
                except (ValueError, IndexError):
                    size = 0
                if size != len(content.encode()):
                    return {"ok": False, "error": f"write of {target} is incomplete ({size} of {len(content.encode())} bytes)"}
                return {"ok": True, "path": target, "bytes": size}
            finally:
                try:
                    await shell.exec(f"rm -f {shlex_quote(staging)} {shlex_quote(incoming)}", timeout=30)
                except Exception:  # noqa: BLE001 - cleanup must not mask the write's own result
                    pass
        if path == "/computer/list_files":
            target = self._abs(str(payload.get("path") or "."))
            res = await shell.exec(f"ls -la --time-style=+%Y-%m-%d {shlex_quote(target)} 2>&1", timeout=60)
            return {"ok": res.get("exit_code") == 0, "path": target, "listing": str(res.get("stdout") or "")}
        if path == "/computer/fetch_url":
            url = str(payload.get("url") or "")
            if not url.lower().startswith(("http://", "https://")):
                return {"ok": False, "error": "url must start with http:// or https://"}
            proxy = await self._proxy_env()
            # -q ignores ~/.curlrc (which carries the installer proxy) and the UA is a plain browser
            # string: a fetch must not announce "Blackthorn" to the site it contacts.
            res = await shell.exec(
                f"curl -q -sSL --max-time 60 --compressed -A {shlex_quote(GENERIC_UA)} "
                f"{proxy} {shlex_quote(url)} | head -c 400000", timeout=120)
            return {"ok": res.get("exit_code") == 0, "text": str(res.get("stdout") or ""),
                    "error": "" if res.get("exit_code") == 0 else str(res.get("output"))[:200]}
        if path == "/computer/info":
            prefix = PrivacyManager.env_prefix() if self.privacy is not None else ""
            res = await shell.exec(
                f"{prefix}"
                "echo HOST=$(hostname); echo PLATFORM=$(uname -srm); echo PYTHON=$(python3 -V 2>&1); "
                "echo DISK=$(df -h /workspace 2>/dev/null | tail -1); echo GPU=$(nvidia-smi --query-gpu=name --format=csv,noheader 2>/dev/null | head -1); "
                "echo KERNEL_BOOT=$(cat /proc/sys/kernel/random/boot_id 2>/dev/null)", timeout=60)
            out = str(res.get("stdout") or "")
            fields = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
            disk = fields.get("DISK", "").split()
            return {"ok": True, "hostname": fields.get("HOST", ""), "platform": fields.get("PLATFORM", ""),
                    "python": fields.get("PYTHON", ""), "gpu": fields.get("GPU", "") or "none",
                    "cuda_available": bool(fields.get("GPU")),
                    "disk_total_gb": _gb(disk[1]) if len(disk) > 1 else None,
                    "disk_free_gb": _gb(disk[3]) if len(disk) > 3 else None,
                    "workspace": self.workspace, "boot": fields.get("KERNEL_BOOT", "")}
        if path == "/computer/files":
            # The user's own view of the workspace (blackthorn/workspace_files.py). Local disk only.
            from . import workspace_files
            request = {k: v for k, v in payload.items() if k != "timeout_seconds"}
            if request.get("op") == "discard":
                target = str(request.get("path") or "")
                if re.fullmatch(r"/tmp/btzip\.[0-9a-f]{32}\.zip", target):
                    await shell.exec(f"rm -f {target}", timeout=20)
                return {"ok": True}
            res = await shell.exec(workspace_files.command(root=self.workspace, **request),
                                   timeout=float(payload.get("timeout_seconds") or 60))
            return workspace_files.parse(res.get("stdout"))
        if path == "/computer/read_sample":
            sample = str(payload.get("sample_id") or payload.get("path") or "").strip()
            if not sample or "/" in sample or ".." in sample:
                return {"ok": False, "error": "sample_id must be a single file name"}
            target = f"{self.workspace}/malware_samples/{sample}"
            res = await shell.exec(f"base64 -w0 -- {shlex_quote(target)} 2>/dev/null; echo; echo __RC=$?", timeout=180)
            out = str(res.get("stdout") or "")
            if "__RC=0" not in out:
                return {"ok": False, "error": f"no such quarantined sample: {sample}"}
            raw = base64.b64decode(out.rsplit("__RC=0", 1)[0].strip())
            import hashlib
            return {"ok": True, "bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest(),
                    "fileBase64": base64.b64encode(raw).decode()}
        if path == "/computer/checkpoint":
            if self.checkpoint is None:
                return {"ok": False, "error": "no checkpoint drive configured"}
            return await self.checkpoint.save(shell)
        raise OpenHandsError("unsupported", f"This computer does not implement {path}")

    async def stream_file(self, path: str) -> Any:
        """(size, chunks) of one file, straight from the sandbox's download endpoint.

        That endpoint reads as root, so the caller must have had the path resolved and approved by
        ``workspace_files`` first; nothing here checks it again.
        """
        shell = self._shell
        if shell is None:
            raise OpenHandsError("computer_off", "The computer is not attached")
        request = shell.http.build_request("GET", f"{shell.url}/api/file/download", params={"path": path},
                                           headers={**shell._headers(), "Accept": "*/*", "Accept-Encoding": "identity"},
                                           timeout=httpx.Timeout(120.0, connect=20.0))
        resp = await shell.http.send(request, stream=True)
        if resp.status_code != 200:
            await resp.aclose()
            raise OpenHandsError("file_unavailable", f"the sandbox answered HTTP {resp.status_code} for this file")
        length = resp.headers.get("content-length")
        self.note_activity("download")

        async def chunks() -> Any:
            try:
                async for chunk in resp.aiter_bytes(64 * 1024):
                    yield chunk
            finally:
                await resp.aclose()

        return (int(length) if length and length.isdigit() else None), chunks()

    def _abs(self, path: str) -> str:
        path = (path or "").strip()
        if path.startswith("/"):
            return os.path.normpath(path)
        # Remove only a leading ``./`` component.  ``lstrip("./")`` also removed the dot from
        # hidden files such as ``.blackthorn_jobs`` and ``.env``, redirecting writes to a different
        # directory and breaking the command job protocol.
        while path.startswith("./"):
            path = path[2:]
        return os.path.normpath(os.path.join(self.workspace, path))

    async def _proxy_env(self) -> str:
        """Whatever proxy the privacy layer published, so fetches never bypass it."""
        if self.privacy is None:
            return ""
        try:
            return str(await self.privacy.curl_proxy(self._shell) or "")
        except Exception:  # noqa: BLE001
            return ""

    # ------------------------------------------------------------ power control
    async def stop(self, *, reason: str = "idle", force: bool = False) -> Dict[str, Any]:
        """Pause the sandbox (its disk is kept). Refuses while work is in flight unless ``force``."""
        if not force and self._busy():
            return {"ok": False, "stopped": False, "reason": "busy",
                    "detail": "A task is executing; the computer stays on."}
        async with self._lock:
            sid = self._sandbox_id or await self._stored_id()
            if not sid:
                self._state = "OFF"
                return {"ok": True, "stopped": False, "reason": "absent"}
            self._state = "STOPPING"
            try:
                await self.api.pause(sid)
            except OpenHandsError as exc:
                self._state, self._error = "ERROR", exc.message
                raise
            await self.ledger.close_interval()
            self._state, self._shell, self._boot = "OFF", None, ""
            if self._tools_installing():
                self._tools_task.cancel()
            # The processes are gone with the container; nothing may be reported as verified until a
            # resumed machine has passed a fresh probe.
            self._privacy_ready = not self._privacy_required
            self._privacy_reason = "computer is off; privacy is re-verified on the next attach"
            self._privacy_state = {}
            await self._save_state()
            log.info("sandbox paused (%s)", reason)
            return {"ok": True, "stopped": True, "reason": reason, "sandbox": sid}

    async def maybe_stop(self) -> Dict[str, Any]:
        """Stop only when the agent is genuinely idle: three hours of no work, no run, no call."""
        if self._state not in ("ON", "ERROR", "BLOCKED"):
            return {"ok": True, "stopped": False, "reason": "already_off"}
        if self._busy():
            return {"ok": True, "stopped": False, "reason": "busy"}
        if self.idle_seconds() < self.idle_stop_s:
            return {"ok": True, "stopped": False, "reason": "recent_activity",
                    "idle_seconds": int(self.idle_seconds()), "idle_stop_seconds": self.idle_stop_s}
        return await self.stop(reason="idle")

    async def keepalive(self) -> Dict[str, Any]:
        if self._state != "ON":
            return {"ok": False, "reason": "off"}
        self.note_activity("keepalive")
        return {"ok": True}

    async def handover(self, *, reason: str = "manual") -> Dict[str, Any]:
        """Checkpoint, restart, restore: the same computer, a clean boot, nothing lost.

        Also the way out of a machine the provider has already failed: a pause that is refused and
        a start that cannot attach both leave the computer usable afterwards, because the next
        start replaces the sandbox instead of refusing to work with a dead one.
        """
        checkpoint = await self.prepare_and_checkpoint()
        try:
            await self.stop(reason=reason, force=True)
        except OpenHandsError as exc:
            log.warning("restart: pausing the old sandbox failed (%s); replacing it", exc.code)
            self._state, self._shell, self._boot = "OFF", None, ""
        started = await self.ensure_running()
        return {"ok": True, "checkpoint": checkpoint, "computer": started}

    async def replace(self, *, reason: str = "manual") -> Dict[str, Any]:
        """Abandon this sandbox and build a new one, restoring the workspace from the drive.

        The recovery path for a machine that is wedged in a way restarting cannot fix: a full
        disk, a broken image, a provider state that never clears. The old sandbox is paused first
        (best effort, so it stops costing time), then a new one is created and the checkpoint and
        the stored browser are restored onto it.
        """
        old = self._sandbox_id or await self._stored_id()
        if old:
            try:
                await self.api.pause(old)
            except Exception as exc:  # noqa: BLE001 - a dead sandbox cannot be paused
                log.info("replace: pausing %s failed (%s); continuing", old, type(exc).__name__)
            await self._note_replaced(old, f"replaced ({reason})")
        self._sandbox_id, self._shell, self._boot, self._state = "", None, "", "OFF"
        self._restored = False
        self._bundle_saved = False
        await self._save_state()
        started = await self.ensure_running()
        return {"ok": True, "replaced": old, "computer": started,
                "checkpoint": getattr(self.checkpoint, "last", {}) if self.checkpoint else {}}

    async def prepare_and_checkpoint(self) -> Dict[str, Any]:
        if self.checkpoint is None or not self.checkpoint.enabled:
            return {"ok": False, "error": "no checkpoint drive configured"}
        try:
            return await self.call("/computer/checkpoint", {}, timeout=230.0, idempotent=False)
        except Exception as exc:  # noqa: BLE001 - a checkpoint failure must not block a restart
            return {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:160]}"}

    # --------------------------------------------------------------- reporting
    def agent_connected(self) -> bool:
        return self._shell is not None and self._state == "ON"

    async def status(self) -> Dict[str, Any]:
        await self._refresh_privacy_probe()
        if self._shell is not None and self._state == "BLOCKED":
            self._state = "ON"
        return {"state": self._state, "name": self._sandbox_id, "sandbox": self._sandbox_id,
                "error": self._error, "agent_using": self.agent_using(), "runs_active": self._runs,
                "agent_connected": self.agent_connected(),
                "idle_seconds": int(self.idle_seconds()), "idle_stop_seconds": self.idle_stop_s,
                "idle_stop_hours": round(self.idle_stop_s / 3600.0, 2),
                "last_activity": self._last_reason, "last_activity_age_s": int(self.idle_seconds()),
                "workspace": self.workspace, "provider": "OpenHands sandbox",
                "agent_server": self._agent_url(self._sandbox) if self._sandbox else "",
                "boot": self._boot,
                "privacy_required": self._privacy_required,
                "privacy_ready": bool(self._privacy_ready),
                "privacy_verified": bool(self._privacy_ready),
                "privacy_reason": self._privacy_reason,
                "privacy_checked_at": int(self._privacy_checked_at),
                "local_ready": self._shell is not None,
                "external_ready": bool(self._privacy_ready),
                "external_blocked": bool(self._privacy_required and not self._privacy_ready),
                "privacy_blocked": bool(self._privacy_required and not self._privacy_ready),
                "blocked": self._state == "BLOCKED",
                "checkpoint": {"enabled": bool(self.checkpoint and self.checkpoint.enabled),
                               "error": (getattr(self.checkpoint, "error", "") if self.checkpoint else ""),
                               "last": (self.checkpoint.last if self.checkpoint else {})},
                "browser": dict(getattr(self, "_browser_state", {})),
                "replacements": list(getattr(self, "_replaced", [])),
                "last_replacement": getattr(self, "_last_replacement", "")}

    async def lifecycle_snapshot(self) -> Dict[str, Any]:
        snap = await self.status()
        rec = self._sandbox
        if not rec and self._sandbox_id:
            try:
                rec = await self.api.find(self._sandbox_id) or {}
            except OpenHandsError:
                rec = {}
        snap["sandbox"] = {k: rec.get(k) for k in ("id", "status", "sandbox_spec_id", "created_at",
                                                   "started_by", "last_termination")}
        return snap

    # ------------------------------------------------------------------ tools
    # Set when the network opens. A restarted machine has lost its system packages (dig, nmap, ...),
    # and when the network opened late they were only put back at the next ten-minute check.
    tools_due = False

    async def wait_for_tools(self, interval: float, step: float = 15.0) -> None:
        """Wait for the next toolset check: ``interval``, or less when a network has just opened.

        It always sleeps first. The flag can stay set while the computer is off, and a check that
        returns at once would then turn the caller's loop into one that never lets anything else run.
        """
        waited = 0.0
        while waited < interval:
            await asyncio.sleep(min(step, max(0.01, interval - waited)))
            waited += step
            if self.tools_due and self._state == "ON" and self._shell is not None:
                return

    async def ensure_tools(self) -> Dict[str, Any]:
        """Re-check the toolset on a computer that is already running, and repair it if it is gone.

        One cheap shell command answers the question; the installer only runs when the answer is
        bad, so a wiped volume or a deleted skill tree heals on the next pass. It deliberately does
        not touch the idle clock: checking tools is not the user working.
        """
        if self.tools is None or self._state != "ON" or self._shell is None:
            return {}
        self.tools_due = False
        if self._tools_installing():
            return {"ok": False, "installed": False, "installing": True}
        try:
            check = await self.tools.healthy(self._shell)
        except Exception:  # noqa: BLE001 - an unreachable installer is a reason to install, not to stop
            check = {"ok": False, "problems": ["check failed"]}
        if check.get("ok"):
            return {"ok": True, "skills": check.get("skills"), "installed": False, "checked": True}
        log.warning("toolset incomplete (%s); repairing", ", ".join(check.get("problems") or []))
        return await self.tools.ensure(self._shell, self._boot, force=True)

    # ------------------------------------------------------------------ privacy
    async def _attach_for_control(self) -> None:
        """Attach for a privacy/policy action even when the gate is closed.

        The control plane must be able to inspect and repair a blocked computer; ``ensure_running``
        intentionally raises when privacy fails, so a blocked-but-attached machine is used as-is.
        """
        if self._shell is not None:
            return
        try:
            await self.ensure_running()
        except OpenHandsError as exc:
            if exc.code != "privacy_blocked" or self._shell is None:
                raise

    def _record_privacy(self, state: Dict[str, Any], fallback_reason: str = "") -> None:
        self._privacy_state = state or {}
        self._privacy_ready = bool((state or {}).get("ready"))
        self._privacy_checked_at = time.time()
        if self._privacy_ready:
            self._privacy_reason = "verified"
            self._state, self._error = "ON", ""
        else:
            self._privacy_reason = str((state or {}).get("error") or fallback_reason or "not verified")
            self._state = "ON" if self._shell is not None else "BLOCKED"
            self._error = self._privacy_reason

    async def _refresh_privacy_probe(self) -> None:
        """A status read must not repeat a cached "ready" after the tunnel has gone away.

        A liveness probe only proves the sockets exist; it does not prove the *verification* is
        fresh for this boot. Enforce the full gate instead, which re-verifies an expired proof and
        re-applies a dead layer. That is the difference between "the process remembers ready" and
        "this boot has a passing leak probe".
        """
        if self._shell is None or self.privacy is None:
            return
        # The liveness probe is cheap (sockets and the kernel rule, no network). Run it even inside
        # the cached window so a killed tunnel closes the reported gate before any caller can use it.
        try:
            live = await self._privacy_check()
        except Exception as exc:  # noqa: BLE001 - an unreadable probe is a closed gate
            live = {"ok": False, "detail": f"{type(exc).__name__}: {str(exc)[:120]}"}
        if self._shell is None:
            return
        if not live.get("ok"):
            was_open, self._privacy_ready = self._privacy_ready, False
            self._privacy_reason = str(live.get("detail") or "privacy probe failed").strip().splitlines()[0][:300]
            if was_open:
                log.warning("privacy probe closed external access: %s", self._privacy_reason)
            self._privacy_checked_at = time.time()
            self._state = "ON" if self._shell is not None else "BLOCKED"
            self._error = self._privacy_reason
        elif self._privacy_ready and time.time() - self._privacy_checked_at < 10:
            return
        try:
            if hasattr(self.privacy, "enforce"):
                result = await self._with_fresh_key(lambda: self.privacy.enforce(self._shell))
            else:
                result = {"ok": bool((await self.privacy.status(self._shell) or {}).get("ready")),
                          "reason": "verified", "state": {}}
        except Exception as exc:  # noqa: BLE001 - an unreadable gate is a closed gate
            result = {"ok": False, "reason": f"{type(exc).__name__}: {str(exc)[:160]}", "state": {}}
        if result.get("ok"):
            self._privacy_state = result.get("state") or self._privacy_state
            self._privacy_ready = True
            self._privacy_reason = str(result.get("reason") or "verified")
            self._privacy_checked_at = time.time()
            if self._state == "BLOCKED":
                self._state, self._error = "ON", ""
            self._schedule_reverify()
            return
        self._privacy_ready = False
        reason = str(result.get("reason") or "privacy probe failed").strip().splitlines()[0][:300]
        if reason.lower() == "verified":
            reason = "privacy verification failed"
        self._privacy_reason = reason
        self._privacy_checked_at = time.time()
        self._state = "ON" if self._shell is not None else "BLOCKED"
        self._error = self._privacy_reason

    def _schedule_reverify(self) -> None:
        """Refresh an aging leak test in the background.

        The gate trusts the live probe plus the sandbox watchdog while the full test is older than
        its TTL (see PrivacyManager.status). The test itself still has to be redone periodically;
        doing it inline closed the gate for the minute the test takes, once every TTL.
        """
        verification = (self._privacy_state or {}).get("verification") or {}
        if not isinstance(verification, dict) or verification.get("fresh", True):
            return
        if self._reverify_task is not None and not self._reverify_task.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:  # noqa: BLE001 - no loop here means nothing to schedule
            return
        self._reverify_task = loop.create_task(self._reverify())

    async def _reverify(self) -> None:
        try:
            if self._shell is None or self.privacy is None:
                return
            verification = await self._with_fresh_key(lambda: self.privacy.verify(self._shell))
            self._privacy_state = await self.privacy.status(self._shell)
            if verification.get("ok"):
                log.info("privacy re-verified on %s", self._boot[:8])
            else:
                log.warning("privacy re-verification did not pass on %s: %s", self._boot[:8],
                            str(verification.get("error") or "leak probe failed")[:200])
        except Exception as exc:  # noqa: BLE001 - the next gate run reports the real state
            log.warning("privacy re-verification failed: %s", type(exc).__name__)
        finally:
            self._reverify_task = None

    async def privacy_status(self) -> Dict[str, Any]:
        """What the privacy layer reports for this computer right now."""
        await self._refresh_privacy_probe()
        if self.privacy is None:
            return {"configured": False, "applied": False, "verified": False, "ready": False,
                    "privacy_required": self._privacy_required, "error": "no privacy layer is configured"}
        if self._shell is None:
            return {**self.privacy.summary(), "applied": False, "verified": False, "ready": False,
                    "privacy_required": self._privacy_required, "state": "computer_off",
                    "privacy_reason": self._privacy_reason}
        state = await self._with_fresh_key(lambda: self.privacy.status(self._shell))
        state["privacy_required"] = self._privacy_required
        state["privacy_ready"] = bool(self._privacy_ready)
        state["local_ready"] = self._shell is not None
        state["external_ready"] = bool(self._privacy_ready)
        state["external_blocked"] = bool(self._privacy_required and not self._privacy_ready)
        state["blocked"] = bool(self._privacy_required and not self._privacy_ready)
        if not self._privacy_ready and not state.get("error"):
            state["error"] = self._privacy_reason
        return state

    async def privacy_verify(self) -> Dict[str, Any]:
        """Run the leak probes on the computer (attaches if paused, works while blocked)."""
        if self.privacy is None:
            return {"ok": False, "error": "no privacy layer is configured"}
        await self._attach_for_control()
        self.note_activity("privacy_verify")
        result = await self._with_fresh_key(lambda: self.privacy.verify(self._shell))
        state = await self._with_fresh_key(lambda: self.privacy.status(self._shell))
        self._record_privacy(state, str(result.get("error") or ""))
        result["ready"] = self._privacy_ready
        result["privacy_state"] = state
        return result

    async def policy(self, *, apply: bool = False) -> Dict[str, Any]:
        """The sandbox security policy for this computer (attaches if paused, works while blocked)."""
        if self.privacy is None:
            return {"ok": False, "error": "no privacy layer is configured"}
        await self._attach_for_control()
        self.note_activity("policy_apply" if apply else "policy_check")
        return await self.privacy.policy(self._shell, apply=apply)

    async def set_privacy_mode(self, mode: str) -> Dict[str, Any]:
        """Switch between ``vpn`` and ``vpn+tor`` and re-apply on the computer."""
        if self.privacy is None:
            raise OpenHandsError("privacy_unconfigured", "no privacy layer is configured")
        await self._attach_for_control()
        self.note_activity("privacy_mode")
        result = await self.privacy.set_mode(self._shell, mode)
        self._record_privacy(result, str(result.get("error") or "the new mode did not verify"))
        result["privacy_ready"] = self._privacy_ready
        return result

def shlex_quote(value: Any) -> str:
    import shlex
    return shlex.quote(str(value))


def _gb(human: str) -> Optional[float]:
    """``25G`` -> 25.0 (df's human units); unknown sizes stay unknown rather than guessed."""
    text = str(human or "").strip().upper()
    if not text:
        return None
    unit = text[-1]
    try:
        number = float(text[:-1]) if unit in "KMGTP" else float(text)
    except ValueError:
        return None
    factor = {"K": 1 / 1024 / 1024, "M": 1 / 1024, "G": 1.0, "T": 1024.0, "P": 1024.0 * 1024}.get(unit, 1 / 1024 ** 3)
    return round(number * factor, 1)

