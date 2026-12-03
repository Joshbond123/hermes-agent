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
import time
from typing import Any, Dict, List, Optional

import httpx

from .computer_tools import REQUIRED_REPOS
from .privacy import PrivacyManager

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
# Only /workspace survives a pause/resume, so packages the agent installs must land there.
# PIP_USER + PYTHONUSERBASE puts them in /workspace/.local, which Python adds to sys.path itself.
PERSIST_PREFIX = ("export PIP_USER=1 PYTHONUSERBASE=/workspace/.local "
                  "PATH=/workspace/.local/bin:$PATH; ")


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

    def _headers(self) -> Dict[str, str]:
        return {"X-Session-API-Key": self.key, "Accept": "application/json"}

    async def alive(self, timeout: float = 15.0) -> Dict[str, Any]:
        resp = await self.http.get(f"{self.url}/server_info", headers=self._headers(), timeout=timeout)
        if resp.status_code == 401:
            raise OpenHandsError("session_key_stale", "The sandbox rejected its session key")
        if resp.status_code >= 400:
            raise OpenHandsError("sandbox_not_ready", f"agent server answered HTTP {resp.status_code}")
        return resp.json()

    async def exec(self, command: str, *, timeout: float = 60.0) -> Dict[str, Any]:
        body = {"command": command, "timeout": int(max(1, min(timeout, 1800)))}
        resp = await self.http.post(f"{self.url}/api/bash/execute_bash_command", headers=self._headers(),
                                    json=body, timeout=httpx.Timeout(max(30.0, timeout + 30.0), connect=20.0))
        if resp.status_code == 401:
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
                 sandbox_spec: str = "", tools: Any = None):
        self.http = http
        self.api = api
        self.store = store
        self.workspace = workspace or LOGICAL_ROOT
        self.idle_stop_s = int(idle_stop_s)
        self.busy = busy
        self.checkpoint = checkpoint
        self.privacy = privacy
        self.tools = tools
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
                    raise OpenHandsError("sandbox_failed", f"The sandbox is in state {status}")
                return rec
        return await self._create(timeout)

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
        self._state, self._error = "ON", ""

    async def _boot_id(self) -> str:
        """A pod that resumed is a new boot: processes, nftables rules and /etc changes are gone."""
        if self._shell is None:
            return ""
        try:
            res = await self._shell.exec("cat /proc/sys/kernel/random/boot_id 2>/dev/null || echo unknown", timeout=20)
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
        if self.privacy is not None:
            try:
                state = await self.privacy.ensure(self._shell)
                log.info("privacy on %s: %s", self._boot[:8], state.get("mode") or state.get("error"))
            except Exception as exc:  # noqa: BLE001 - privacy must never make the computer unusable
                log.error("privacy apply failed: %s", type(exc).__name__)
        if self.tools is not None:
            try:
                # The toolset belongs to the machine, not to the model: re-created here on every
                # fresh boot so a replaced sandbox is never an empty machine.
                state = await self.tools.ensure(self._shell, self._boot)
                log.info("tools on %s: %s skills", self._boot[:8], state.get("skills"))
            except Exception as exc:  # noqa: BLE001 - a failed install must not take the computer down
                log.error("tool provisioning failed: %s", type(exc).__name__)

    async def ensure_running(self, *, timeout: float = START_TIMEOUT_S) -> Dict[str, Any]:
        """Attach to the sandbox, resuming or creating it, and wait until its agent answers."""
        self.note_activity("ensure_running")
        async with self._lock:
            if self._state == "ON" and self._shell is not None:
                # An attach that was already up (a redeploy, a resumed pod) still owes the browser
                # its warm-up: the marker check is one cheap command and skips it when warm.
                await self.provision_browser()
                return {"ok": True, "sandbox": self._sandbox_id, "state": "ON", "reused": True}
            self._state = "STARTING"
            rec = await self._resolve(timeout)
            await self._attach(rec, timeout)
            await self._after_start()
            # A boot that outlasts the idle window (a fresh sandbox, a slow image) must not be
            # paused the moment it becomes usable: the clock starts when the machine is ready.
            self.note_activity("ready")
            self._state = "ON"
            await self.provision_browser()
            await self.ledger.open_interval(self._sandbox_id)
            await self._save_state()
            return {"ok": True, "sandbox": self._sandbox_id, "state": "ON",
                    "url": self._agent_url(rec), "created": bool(self._created_at)}

    async def provision_browser(self) -> Dict[str, Any]:
        """Warm the browser before anyone asks for it.

        A fresh sandbox has neither the Camoufox package nor its ~200MB bundle; installing both
        inside a browse call outlasts the tool's budget. The warm-up runs detached, so attaching
        does not wait for it.
        """
        if self._shell is None:
            return {"ok": False, "reason": "not attached"}
        try:
            ready = "/workspace/.blackthorn/browser_ready"
            check = await self._shell.exec(f"test -s {ready} && echo ready", timeout=20)
            if "ready" in str(check.get("output") or ""):
                return {"ok": True, "warm": True}
            asset = Path(__file__).with_name("computer_assets") / "browse.py"
            content = base64.b64encode(asset.read_bytes()).decode()
            await self._shell.exec(f"mkdir -p /workspace/.blackthorn/bin && printf %s '{content}' | "
                                   "base64 -d > /workspace/.blackthorn/bin/browse.py", timeout=60)
            bundle = await self._install_browser_bundle()
            cmd = ("nohup bash -c 'env -u LD_PRELOAD timeout 900 python3 /workspace/.blackthorn/bin/browse.py --warm "
                   f"> /tmp/bt_warm.out 2>&1 && touch {ready}' >/dev/null 2>&1 & echo started")
            await self._shell.exec(cmd, timeout=30)
            return {"ok": True, "warm": False, "started": True, "bundle": bundle}
        except Exception as exc:  # noqa: BLE001 - a warm-up must never fail an attach
            log.warning("browser warm-up did not start: %s", type(exc).__name__)
            return {"ok": False, "error": type(exc).__name__}

    async def _install_browser_bundle(self) -> str:
        """Fetch the Camoufox bundle without asking the sandbox to talk to the GitHub API.

        ``camoufox fetch`` resolves the release through ``api.github.com``, and behind the privacy
        layer that call answers 403 rate limit exceeded (shared exit address), so a fresh sandbox
        could never download a browser. The release metadata is resolved here, with this process's
        token, and the sandbox only downloads the public asset — the credential never enters the
        machine the agent can read.
        """
        if self._shell is None:
            return "no-shell"
        prefix = PrivacyManager.env_prefix()
        cache = "/workspace/.cache/camoufox"
        present = await self._shell.exec(f"ls {cache}/browsers/official/*/ 2>/dev/null | head -3", timeout=30)
        if str(present.get("output") or "").strip():
            return "present"
        token = (os.environ.get("COMPUTER_DRIVE_GITHUB_PAT") or os.environ.get("GITHUB_TOKEN") or "").strip()
        pin = await self._shell.exec(
            "cat /workspace/.local/lib/python3*/site-packages/camoufox/browser-pin.json 2>/dev/null", timeout=30)
        tag = ""
        try:
            pin_data = json.loads(str(pin.get("output") or "{}") or "{}")
            ver, build = str(pin_data.get("version") or ""), str(pin_data.get("build") or "")
            tag = str(pin_data.get("tag") or (f"v{ver}-{build}" if ver and build else ""))
        except ValueError:
            tag = ""
        if not tag or not token:
            log.info("browser bundle: no pin or token, leaving camoufox fetch to try")
            return "skipped"
        try:
            resp = await self.http.get(
                f"https://api.github.com/repos/daijro/camoufox/releases/tags/{tag}",
                headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"},
                timeout=60)
            assets = (resp.json() or {}).get("assets") or []
        except Exception as exc:  # noqa: BLE001
            log.warning("browser bundle: release lookup failed (%s)", type(exc).__name__)
            return "lookup-failed"
        candidates = [a for a in assets
                      if ("lin." in str(a.get("name", "")) or "linux" in str(a.get("name", "")))
                      and ("x86_64" in str(a.get("name", "")) or "x86-64" in str(a.get("name", "")))]
        candidates.sort(key=lambda a: 0 if str(a.get("name", "")).endswith(".tar.xz") else 1)
        if not candidates:
            return "no-asset"
        url = str(candidates[0].get("browser_download_url") or "")
        name = str(candidates[0].get("name") or "bundle")
        extract = ("tar -xJf /tmp/cf-bundle -C " + f"{cache}/browsers/official" if name.endswith(".tar.xz")
                   else f"python3 -m zipfile -e /tmp/cf-bundle {cache}/browsers/official")
        cmd = (f"{prefix}mkdir -p {cache}/browsers/official && "
               f"curl -fL --retry 3 --max-time 1500 -o /tmp/cf-bundle '{url}' && {extract} && "
               f"ls {cache}/browsers/official/*/ | head -2")
        res = await self._shell.exec(cmd, timeout=1700)
        ok = str(res.get("exit_code")) == "0"
        log.info("browser bundle %s (%s)", "installed" if ok else "failed", name)
        return "installed" if ok else "failed"

    @property
    def attached(self) -> bool:
        return self._state == "ON" and self._shell is not None

    async def reapply_privacy(self) -> Dict[str, Any]:
        if self.privacy is None or self._shell is None:
            return {"ok": False, "error": "not attached"}
        return await self.privacy.ensure(self._shell)

    async def privacy_probe(self) -> Dict[str, Any]:
        """Is the privacy layer still up on an attached machine? Cheap enough to poll often."""
        if self.privacy is None or self._shell is None:
            return {"ok": False, "detail": "not attached"}
        return await self.privacy.probe(self._shell)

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
        # that describe them are still on disk. Re-applying is idempotent and is what makes the
        # infrastructure independent of the API key, the model and the session that created it.
        if self.privacy is not None and self._shell is not None:
            try:
                state = await self.privacy.ensure(self._shell)
                log.info("privacy on adopt: %s", state.get("mode") or state.get("error"))
            except Exception as exc:  # noqa: BLE001 - privacy must never block the attach
                log.error("privacy apply on adopt failed: %s", type(exc).__name__)
        # A redeploy cannot know when the previous process last saw work; start the idle clock now so
        # an abandoned machine is still stopped after the full window instead of never.
        if self.tools is not None and self._shell is not None:
            try:
                await self.tools.ensure(self._shell, await self._boot_id())
            except Exception as exc:  # noqa: BLE001
                log.error("tool provisioning on adopt failed: %s", type(exc).__name__)
        self.note_activity("adopt")
        await self.ledger.open_interval(sid)
        await self._save_state()
        log.info("adopted running sandbox %s", sid)
        return {"ok": True, "adopted": True, "sandbox": sid}

    # ------------------------------------------------------------- computer API
    async def call(self, path: str, payload: Optional[Dict[str, Any]] = None, *, method: str = "POST",
                   timeout: float = 90, idempotent: bool = True) -> Dict[str, Any]:
        payload = payload or {}
        self.note_activity(f"tool:{path}")
        self._inflight += 1
        try:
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

    async def _dispatch(self, path: str, payload: Dict[str, Any], timeout: float) -> Dict[str, Any]:
        shell = self._shell
        if shell is None:
            raise OpenHandsError("computer_off", "The computer is not attached")
        if path == "/computer/exec":
            cwd = str(payload.get("cwd") or ".").strip() or "."
            command = str(payload.get("command") or "")
            secs = float(payload.get("timeout_seconds") or 60)
            prefix = PrivacyManager.env_prefix() if self.privacy is not None else ""
            wrapped = (f"cd {shlex_quote(cwd)} 2>/dev/null || cd {self.workspace}; {prefix}"
                       f"{PERSIST_PREFIX}{command}")
            res = await shell.exec(wrapped, timeout=min(secs, 1800))
            code = res.get("exit_code")
            return {"ok": code == 0, "output": str(res.get("output") or ""), "exit_code": code}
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
            await shell.exec(f"mkdir -p $(dirname {shlex_quote(target)}) && : > /tmp/btwrite.b64", timeout=60)
            for start in range(0, len(data), MAX_UPLOAD_CHUNK):
                res = await shell.exec(f"printf %s {data[start:start + MAX_UPLOAD_CHUNK]} >> /tmp/btwrite.b64", timeout=60)
                if res.get("exit_code") != 0:
                    return {"ok": False, "error": "write failed while transferring content"}
            res = await shell.exec(f"base64 -d /tmp/btwrite.b64 > {shlex_quote(target)} && rm -f /tmp/btwrite.b64 "
                                   f"&& wc -c < {shlex_quote(target)}", timeout=120)
            if res.get("exit_code") != 0:
                return {"ok": False, "error": f"cannot write {target}: {str(res.get('output'))[:160]}"}
            return {"ok": True, "path": target, "bytes": int(str(res.get("stdout") or "0").strip() or 0)}
        if path == "/computer/list_files":
            target = self._abs(str(payload.get("path") or "."))
            res = await shell.exec(f"ls -la --time-style=+%Y-%m-%d {shlex_quote(target)} 2>&1", timeout=60)
            return {"ok": res.get("exit_code") == 0, "path": target, "listing": str(res.get("stdout") or "")}
        if path == "/computer/fetch_url":
            url = str(payload.get("url") or "")
            if not url.lower().startswith(("http://", "https://")):
                return {"ok": False, "error": "url must start with http:// or https://"}
            proxy = await self._proxy_env()
            res = await shell.exec(
                f"curl -sSL --max-time 60 --compressed -A 'Mozilla/5.0 (X11; Linux x86_64) Blackthorn' "
                f"{proxy} {shlex_quote(url)} | head -c 400000", timeout=120)
            return {"ok": res.get("exit_code") == 0, "text": str(res.get("stdout") or ""),
                    "error": "" if res.get("exit_code") == 0 else str(res.get("output"))[:200]}
        if path == "/computer/info":
            res = await shell.exec(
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

    def _abs(self, path: str) -> str:
        path = (path or "").strip()
        if path.startswith("/"):
            return os.path.normpath(path)
        return os.path.normpath(os.path.join(self.workspace, path.lstrip("./")))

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
            await self._save_state()
            log.info("sandbox paused (%s)", reason)
            return {"ok": True, "stopped": True, "reason": reason, "sandbox": sid}

    async def maybe_stop(self) -> Dict[str, Any]:
        """Stop only when the agent is genuinely idle: three hours of no work, no run, no call."""
        if self._state not in ("ON", "ERROR"):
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
        """Checkpoint, restart, restore: the same computer, a clean boot, nothing lost."""
        checkpoint = await self.prepare_and_checkpoint()
        await self.stop(reason=reason, force=True)
        started = await self.ensure_running()
        return {"ok": True, "checkpoint": checkpoint, "computer": started}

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
        return {"state": self._state, "name": self._sandbox_id, "sandbox": self._sandbox_id,
                "error": self._error, "agent_using": self.agent_using(), "runs_active": self._runs,
                "agent_connected": self.agent_connected(),
                "idle_seconds": int(self.idle_seconds()), "idle_stop_seconds": self.idle_stop_s,
                "idle_stop_hours": round(self.idle_stop_s / 3600.0, 2),
                "last_activity": self._last_reason, "last_activity_age_s": int(self.idle_seconds()),
                "workspace": self.workspace, "provider": "OpenHands sandbox",
                "agent_server": self._agent_url(self._sandbox) if self._sandbox else "",
                "boot": self._boot,
                "checkpoint": {"enabled": bool(self.checkpoint and self.checkpoint.enabled),
                               "last": (self.checkpoint.last if self.checkpoint else {})}}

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
    async def ensure_tools(self) -> Dict[str, Any]:
        """Re-check the toolset on a computer that is already running, and repair it if it is gone.

        One cheap shell command answers the question; the installer only runs when the answer is
        bad, so a wiped volume or a deleted skill tree heals on the next pass. It deliberately does
        not touch the idle clock: checking tools is not the user working.
        """
        if self.tools is None or self._state != "ON" or self._shell is None:
            return {}
        try:
            check = await self.tools.healthy(self._shell)
        except Exception:  # noqa: BLE001 - an unreachable installer is a reason to install, not to stop
            check = {"ok": False, "problems": ["check failed"]}
        if check.get("ok"):
            return {"ok": True, "skills": check.get("skills"), "installed": False, "checked": True}
        log.warning("toolset incomplete (%s); repairing", ", ".join(check.get("problems") or []))
        return await self.tools.ensure(self._shell, self._boot, force=True)

    # ------------------------------------------------------------------ privacy
    async def privacy_status(self) -> Dict[str, Any]:
        """What the privacy layer reports for this computer right now."""
        if self.privacy is None:
            return {"configured": False, "applied": False, "error": "no privacy layer is configured"}
        if self._shell is None:
            return {**self.privacy.summary(), "applied": False, "state": "computer_off"}
        return await self.privacy.status(self._shell)

    async def privacy_verify(self) -> Dict[str, Any]:
        """Run the leak probes on the computer (starts it first if it is paused)."""
        if self.privacy is None:
            return {"ok": False, "error": "no privacy layer is configured"}
        if self._state != "ON" or self._shell is None:
            await self.ensure_running()
        self.note_activity("privacy_verify")
        return await self.privacy.verify(self._shell)

    async def policy(self, *, apply: bool = False) -> Dict[str, Any]:
        """The sandbox security policy for this computer (starts it if it is paused)."""
        if self.privacy is None:
            return {"ok": False, "error": "no privacy layer is configured"}
        if self._state != "ON" or self._shell is None:
            await self.ensure_running()
        self.note_activity("policy_apply" if apply else "policy_check")
        return await self.privacy.policy(self._shell, apply=apply)

    async def set_privacy_mode(self, mode: str) -> Dict[str, Any]:
        """Switch between ``vpn`` and ``vpn+tor`` and re-apply on the computer."""
        if self.privacy is None:
            raise OpenHandsError("privacy_unconfigured", "no privacy layer is configured")
        if self._state != "ON" or self._shell is None:
            await self.ensure_running()
        self.note_activity("privacy_mode")
        return await self.privacy.set_mode(self._shell, mode)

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

