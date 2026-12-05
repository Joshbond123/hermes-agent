"""The Kaggle GPU that serves Blackthorn's own model, reached directly.

The kernel ``black797/vexa-direct-gpu-endpoint`` loads Qwen with llama.cpp on a Kaggle T4 and
publishes it over an ngrok static domain. It speaks the OpenAI API, so the chat path needs nothing
special — only a base URL, a bearer key and the served model id.

Those three facts are *inside the kernel source* (its ``CONFIG`` blob), which is the only place that
stays correct when a key rotates or the domain changes. So the endpoint is discovered by pulling the
kernel, with environment variables as an override, and a health probe decides whether the catalogue
should offer the model at all.

Recovery: Kaggle has no "restart" call, but pushing the same kernel with ``enableGpu`` runs it again.
``ensure`` does exactly that when the probe fails, then waits for the endpoint to answer.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import secrets
import time
from typing import Any, Dict, List, Optional

import httpx

log = logging.getLogger("blackthorn.kaggle_endpoint")

KAGGLE_API = "https://www.kaggle.com/api/v1"
DEFAULT_KERNEL = "black797/vexa-direct-gpu-endpoint"
DEFAULT_MODEL = "qwen3.8-27b-uncensored-q6_k"
HEALTH_TTL_S = float(os.environ.get("KAGGLE_HEALTH_TTL_SECONDS") or 30)
RESTART_COOLDOWN_S = float(os.environ.get("KAGGLE_RESTART_COOLDOWN_SECONDS") or 600)
# Power policy. The GPU is expensive: it stops itself after this much genuine inactivity, and only
# an explicit "on" (or a task that needs the model) brings it back.
IDLE_DEFAULT_MINUTES = int(os.environ.get("KAGGLE_IDLE_MINUTES") or 20)
IDLE_CHOICES = (5, 10, 15, 20, 30, 45, 60)
WEEKLY_HOURS_DEFAULT = float(os.environ.get("KAGGLE_WEEKLY_HOURS") or 30.0)
KAGGLE_WEEKLY_MINIMUM = 30.0
POWER_KEY = "kaggle_gpu_power"
SETTINGS_KEY = "kaggle_gpu_settings"
SESSIONS_KEY = "kaggle_gpu_sessions"
KERNEL_KEY = "kaggle_gpu_control_key"
# A refused run is refused for the whole week, not for a minute: do not retry every loop.
QUOTA_BACKOFF_S = 3600.0
# Kaggle's own accelerator quota RPC (the official client's ``kernels quota_view``). It is the only
# authoritative source for GPU/TPU hours; nothing here may guess a number when it is unreachable.
KAGGLE_QUOTA_URL = "https://api.kaggle.com/v1/kernels.KernelsApiService/GetAcceleratorQuotaStatistics"
QUOTA_TTL_S = float(os.environ.get("KAGGLE_QUOTA_TTL_SECONDS") or 120)


def _hours(value: Any) -> float:
    """Kaggle sends protobuf durations as strings like ``"129600s"``."""
    text = str(value or "0s").strip()
    try:
        return float(text[:-1] if text.endswith("s") else text) / 3600.0
    except ValueError:
        return 0.0


def _quota_block(raw: Any) -> Dict[str, Any]:
    raw = raw if isinstance(raw, dict) else {}
    used = _hours(raw.get("timeUsed"))
    total = _hours(raw.get("totalTimeAllowed"))
    return {"used_hours": round(used, 2), "total_hours": round(total, 2),
            "remaining_hours": round(max(0.0, total - used), 2),
            "reserved_hours": round(_hours(raw.get("timeReserved")), 2),
            "exhausted": total > 0 and used >= total}


class KaggleEndpointError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def _code_from_blob(source: str) -> str:
    """The kernel blob is an ``.ipynb`` JSON document, not plain python; join its code cells.

    Kaggle's pull API returns whatever was pushed, and what is pushed here is the notebook file, so
    a regex over the raw text sees ``\\\"`` where the code has ``\"`` and matches nothing (found live).
    """
    try:
        doc = json.loads(source)
    except ValueError:
        return source
    if not isinstance(doc, dict):
        return source
    cells = doc.get("cells")
    if not isinstance(cells, list):
        return source
    parts = []
    for cell in cells:
        if isinstance(cell, dict) and cell.get("cell_type") == "code":
            body = cell.get("source")
            parts.append("".join(body) if isinstance(body, list) else str(body or ""))
    return "\n".join(parts)


def _config_from_source(source: str) -> Dict[str, Any]:
    """Pull the CONFIG json the kernel is built around out of its notebook source."""
    source = _code_from_blob(source)
    match = re.search(r'_vexa_json\.loads\("((?:[^"\\]|\\.)*)"\)', source)
    if not match:
        return {}
    try:
        return json.loads(json.loads(f'"{match.group(1)}"'))
    except Exception:  # noqa: BLE001 - an unparseable kernel is reported, not fatal
        return {}


def patch_kernel_source(source: str, *, announce_url: str, announce_key: str) -> str:
    """Teach the kernel to ask Blackthorn whether it is still wanted.

    The kernel Kaggle runs has no way to be told to stop: it serves until the session limit,
    whatever we decide here. It already posts to ``announceUrl + /api/direct/announce`` with
    ``x-runtime-key``, so this adds a poller on that same channel whose reply is honoured. Every
    anchor must match exactly once — a half-applied patch would leave a kernel that burns quota,
    so a mismatch raises instead of pushing something unverified.
    """
    try:
        notebook = json.loads(source)
    except ValueError as exc:
        raise KaggleEndpointError("kernel_patch_failed",
                                  f"the kernel source is not notebook JSON: {exc}") from exc
    cells = notebook.get("cells") or []
    for cell in cells:
        body = cell.get("source")
        text = "".join(body) if isinstance(body, list) else str(body or "")
        if "def announce_loop" not in text:
            continue
        patched = _patch_cell(text, announce_url=announce_url, announce_key=announce_key)
        cell["source"] = patched if isinstance(body, str) else patched.splitlines(keepends=True)
        return json.dumps(notebook)
    raise KaggleEndpointError("kernel_patch_failed", "no cell defines announce_loop; nothing was changed")


def _patch_cell(text: str, *, announce_url: str, announce_key: str) -> str:
    url = announce_url.rstrip("/")
    replacements = [
        # 1. Point the kernel's announce channel at this deployment.
        ('\\"announceUrl\\":\\"\\"', f'\\"announceUrl\\":\\"{url}\\"'),
        ('\\"announceKey\\":\\"\\"', f'\\"announceKey\\":\\"{announce_key}\\"'),
        # 2. A poller on that channel; the reply decides whether the GPU is still needed.
        ("def announce_loop(url):\n",
         'def control_loop(url):\n'
         '    """Ask Blackthorn whether this GPU is still wanted; stop when it says no."""\n'
         '    target = str(CONFIG.get("announceUrl") or "").rstrip("/")\n'
         '    key = str(CONFIG.get("announceKey") or "")\n'
         '    if not target or not key:\n'
         '        return\n'
         '    while not stop_event.is_set():\n'
         '        stop_event.wait(30)\n'
         '        if stop_event.is_set():\n'
         '            return\n'
         '        try:\n'
         '            reply = _http(target + "/api/direct/announce",\n'
         '                          {"url": url, "model": CONFIG.get("servedModel")},\n'
         '                          {"x-runtime-key": key}, 20)\n'
         '        except Exception as err:\n'
         '            log(f"control check failed: {err}", "warn")\n'
         '            continue\n'
         '        if reply.get("stop"):\n'
         '            log(f"stop ordered by Blackthorn: {reply.get(\'reason\') or \'idle\'}", "warn")\n'
         '            stop_event.set()\n'
         '            return\n\n\n'
         "def announce_loop(url):\n"),
        # 3. Start it next to the announcer.
        ("    threading.Thread(target=announce_loop, args=(url,), daemon=True).start()\n",
         "    threading.Thread(target=announce_loop, args=(url,), daemon=True).start()\n"
         "    threading.Thread(target=control_loop, args=(url,), daemon=True).start()\n"),
    ]
    for anchor, addition in replacements:
        if text.count(anchor) != 1:
            raise KaggleEndpointError(
                "kernel_patch_failed",
                f"the kernel source no longer contains the anchor {anchor[:40]!r} exactly once")
        text = text.replace(anchor, addition)
    return text


class KaggleDirectEndpoint:
    """Health, discovery and recovery for the directly served Kaggle model."""

    def __init__(self, http: httpx.AsyncClient, *, store: Any = None, url: str = "", key: str = "",
                 model: str = "", label: str = "Qwen3.8 27B (Kaggle GPU)", username: str = "",
                 kaggle_key: str = "", kernel: str = DEFAULT_KERNEL, ttl: float = HEALTH_TTL_S,
                 restarts: Any = None, runs: Any = None, kernel_token: str = "",
                 public_url: str = "", slot: str = ""):
        self.http = http
        # Two endpoints (primary and spare) share one store, so each keeps its own power state,
        # session ledger and control token. The primary keeps the bare keys for backwards compatibility.
        self.slot = (slot or "").strip()
        self.store = store
        self.runs = runs
        self.kernel_token = (kernel_token or "").strip()
        self.public_url = (public_url or os.environ.get("PUBLIC_URL")
                           or os.environ.get("RENDER_EXTERNAL_URL") or "").strip().rstrip("/")
        self.username = (username or "").strip()
        self.kaggle_key = (kaggle_key or "").strip()
        self.kernel = (kernel or DEFAULT_KERNEL).strip()
        self.label = label
        self.ttl = ttl
        self.restarts = restarts
        self.url = (url or "").strip().rstrip("/")
        self.key = (key or "").strip()
        self.model = (model or "").strip() or DEFAULT_MODEL
        self._health: Dict[str, Any] = {}
        self._checked = 0.0
        self._last_restart = 0.0
        self._lock = asyncio.Lock()
        # Mirrors the persisted stop flag so ``live_endpoints`` can answer without awaiting.
        self._stop_flag = False
        self._first_seen = time.time()
        self._start_task: Optional[asyncio.Task] = None
        self._quota_blocked_until = 0.0
        self._quota_message = ""
        self._quota_cache: Dict[str, Any] = {}
        self._quota_checked = 0.0

    def _k(self, base: str) -> str:
        return f"{base}:{self.slot}" if self.slot else base

    @property
    def health_snapshot(self) -> Dict[str, Any]:
        """Last probe result, for readers that must not block (the model picker)."""
        return dict(self._health)

    # ------------------------------------------------------------------ config
    @property
    def configured(self) -> bool:
        return bool(self.url and self.model)

    @property
    def model_key(self) -> str:
        return self.model

    @property
    def live_endpoints(self) -> Dict[str, str]:
        """What ``RouteResolver`` reads: the endpoint is offered only while it answers."""
        if self._stop_flag or not (self._health.get("ok") and self.url):
            return {}
        return {self.model: self.url, f"kaggle/{self.model}": self.url}

    def _headers(self) -> Dict[str, str]:
        headers = {"ngrok-skip-browser-warning": "1", "Accept": "application/json"}
        if self.key:
            headers["Authorization"] = f"Bearer {self.key}"
        return headers

    # -------------------------------------------------------------- discovery
    async def discover(self, *, force: bool = False) -> Dict[str, Any]:
        """Read the endpoint facts out of the kernel source (env still wins)."""
        if not (self.username and self.kaggle_key):
            return {"ok": False, "error": "no Kaggle credentials configured"}
        try:
            resp = await self.http.get(f"{KAGGLE_API}/kernels/pull", timeout=60.0,
                                       params={"userName": self.username, "kernelSlug": self.kernel.split("/")[-1]},
                                       headers={"Authorization": f"Bearer {self.kaggle_key}"})
            if resp.status_code != 200:
                return {"ok": False, "error": f"kernels/pull HTTP {resp.status_code}"}
            payload = resp.json()
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:160]}"}
        source = str((payload.get("blob") or {}).get("source") or "")
        cfg = _config_from_source(source)
        if not cfg:
            return {"ok": False, "error": "the kernel source has no CONFIG block"}
        domain = str(cfg.get("ngrokDomain") or "").strip()
        if domain and not force and not self.url:
            self.url = f"https://{domain}/v1"
        self.key = self.key or str(cfg.get("directApiKey") or "").strip()
        self.kernel_token = self.kernel_token or str(cfg.get("token") or "").strip()
        self.model = str(cfg.get("servedModel") or self.model).strip() or self.model
        self._source = source
        self._kernel_config = cfg
        return {"ok": True, "url": self.url, "model": self.model, "context": cfg.get("ctx"),
                "domain": domain, "key_set": bool(self.key)}

    # ----------------------------------------------------------------- health
    async def health(self, *, force: bool = False) -> Dict[str, Any]:
        if not force and self._health and (time.time() - self._checked) < self.ttl:
            return self._health
        if not self.url:
            await self.discover()
        if not self.url:
            self._health = {"ok": False, "status": "UNCONFIGURED", "model": self.model,
                            "error": "no Kaggle endpoint is known", "checked_at": int(time.time())}
            self._checked = time.time()
            return self._health
        started = time.monotonic()
        try:
            resp = await self.http.get(f"{self.url}/models", headers=self._headers(), timeout=15.0)
            latency = int((time.monotonic() - started) * 1000)
            if resp.status_code == 401:
                self._health = {"ok": False, "status": "UNAUTHORIZED", "model": self.model, "url": self.url,
                                "latency_ms": latency, "error": "the endpoint rejected the API key",
                                "checked_at": int(time.time())}
            elif resp.status_code == 404 and "ERR_NGROK_3200" in (resp.text or ""):
                # ngrok answers 404 with ERR_NGROK_3200 when the tunnel has no agent: the Kaggle
                # session is over, not the path wrong. Saying "HTTP 404" would hide the real cause.
                self._health = {"ok": False, "status": "OFFLINE", "model": self.model, "url": self.url,
                                "latency_ms": latency,
                                "error": "the Kaggle kernel is not running (the ngrok tunnel has no agent)",
                                "checked_at": int(time.time())}
            elif resp.status_code >= 400:
                self._health = {"ok": False, "status": "DOWN", "model": self.model, "url": self.url,
                                "latency_ms": latency, "error": f"HTTP {resp.status_code}",
                                "checked_at": int(time.time())}
            else:
                ids = [str(m.get("id")) for m in (resp.json().get("data") or [])]
                self._health = {"ok": True, "status": "ONLINE", "model": self.model, "url": self.url,
                                "latency_ms": latency, "models": ids,
                                "model_served": (self.model in ids) if ids else None,
                                "checked_at": int(time.time())}
        except Exception as exc:  # noqa: BLE001 - a probe reports; it never raises
            self._health = {"ok": False, "status": "UNREACHABLE", "model": self.model, "url": self.url,
                            "error": f"{type(exc).__name__}: {str(exc)[:160]}",
                            "latency_ms": int((time.monotonic() - started) * 1000),
                            "checked_at": int(time.time())}
        self._checked = time.time()
        return self._health

    # --------------------------------------------------------------- recovery
    async def kernel_control_key(self) -> str:
        """The shared secret the kernel uses to ask us for orders; minted once and kept."""
        if self.kernel_token:
            return self.kernel_token
        existing = await self._read(self._k(KERNEL_KEY), "")
        if isinstance(existing, str) and existing:
            self.kernel_token = existing
            return existing
        minted = "vx-" + secrets.token_urlsafe(24)
        await self._write(self._k(KERNEL_KEY), minted)
        self.kernel_token = minted
        return minted

    async def _push(self, source: str) -> Dict[str, Any]:
        """Create a kernel version. Kaggle answers 200 even when it refuses, so read the body."""
        cfg = getattr(self, "_kernel_config", {}) or {}
        body = {
            "slug": self.kernel,
            "newTitle": self.kernel.split("/")[-1],
            "text": source,
            "kernelType": "notebook",
            "language": "python",
            "enableGpu": True,
            "enableInternet": True,
            "enableTpu": False,
            "machineShape": "NvidiaTeslaT4",
            "datasetDataSources": [cfg["dataset"]] if cfg.get("dataset") else [],
            "kernelDataSources": [],
            "competitionDataSources": [],
            "categoryIds": [],
        }
        try:
            resp = await self.http.post(f"{KAGGLE_API}/kernels/push", json=body, timeout=180.0,
                                        headers={"Authorization": f"Bearer {self.kaggle_key}"})
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:160]}"}
        if resp.status_code >= 400:
            return {"ok": False, "error": f"kernels/push HTTP {resp.status_code}: {(resp.text or '')[:160]}"}
        try:
            reply = resp.json()
        except ValueError:
            reply = {}
        if reply.get("hasError") or reply.get("error"):
            # A quota refusal is not a failure to retry every minute: it lasts until the reset.
            return {"ok": False, "quota": "quota" in str(reply.get("error", "")).lower(),
                    "error": str(reply.get("error") or reply.get("errorNullable") or "kaggle refused the run")}
        return {"ok": True, "version": reply.get("versionNumber")}

    async def restart(self, *, wait_s: float = 900.0, force: bool = False) -> Dict[str, Any]:
        """Re-run the kernel so it serves again. Kaggle's push API is the only restart it has."""
        if not (self.username and self.kaggle_key):
            return {"ok": False, "error": "no Kaggle credentials configured"}
        if not force and time.time() - self._last_restart < RESTART_COOLDOWN_S:
            return {"ok": False, "error": "a restart was requested moments ago; not repeating it yet"}
        if time.time() < self._quota_blocked_until:
            return {"ok": False, "quota": True, "error": self._quota_message or "weekly GPU quota reached"}
        await self.kernel_control_key()
        active, kernel_status = await self._kernel_active()
        if active:
            return {"ok": False, "waiting": True,
                    "error": f"Kaggle reports the kernel is {kernel_status.lower()}; "
                             "not pushing another run"}
        if not getattr(self, "_source", ""):
            found = await self.discover()
            if not found.get("ok"):
                return {"ok": False, "error": f"cannot read the kernel source: {found.get('error')}"}
        source = self._source
        if self.public_url:
            try:
                source = patch_kernel_source(self._source, announce_url=self.public_url,
                                             announce_key=await self.kernel_control_key())
            except KaggleEndpointError as exc:
                # Serving without a stop channel is still better than not serving, but say so.
                log.warning("kernel control channel not installed: %s", exc)
        else:
            log.warning("PUBLIC_URL is not set; the kernel cannot be told to stop by this deployment")
        self._last_restart = time.time()
        pushed = await self._push(source)
        if not pushed.get("ok"):
            if pushed.get("quota"):
                self._quota_blocked_until = time.time() + QUOTA_BACKOFF_S
                self._quota_message = str(pushed.get("error"))
            await self._save_power(last_start_error=str(pushed.get("error"))[:200],
                                   last_start_at=int(time.time()))
            log.warning("kaggle push refused: %s", pushed.get("error"))
            return {"ok": False, "quota": bool(pushed.get("quota")), "error": pushed.get("error")}
        log.info("kaggle kernel %s re-pushed (version %s); waiting for the endpoint",
                 self.kernel, pushed.get("version"))
        await self._save_power(last_start_error="", last_start_at=int(time.time()))
        deadline = time.time() + wait_s
        while time.time() < deadline:
            await asyncio.sleep(20)
            state = await self.health(force=True)
            if state.get("ok"):
                return {"ok": True, "restarted": True, "state": state}
        return {"ok": False, "error": "the kernel was re-run but the endpoint did not answer in time"}

    async def reset(self) -> Dict[str, Any]:
        """Delete a stuck kernel and keep its source, so the next start creates a clean run.

        Kaggle's batch queue has no cancel call. A queued run can outlive its kernel version and
        hold the account's GPU session; deleting the kernel is the only lever the API exposes.
        The source is read before the delete so the replacement can be pushed without a pull.
        """
        if not (self.username and self.kaggle_key):
            return {"ok": False, "error": "no Kaggle credentials configured"}
        if not getattr(self, "_source", ""):
            found = await self.discover(force=True)
            if not found.get("ok"):
                return {"ok": False, "error": f"cannot read the kernel source: {found.get('error')}"}
        user, _, slug = self.kernel.partition("/")
        try:
            resp = await self.http.delete(f"{KAGGLE_API}/kernels/delete/{user}/{slug}", timeout=60.0,
                                          headers={"Authorization": f"Bearer {self.kaggle_key}"})
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:160]}"}
        if resp.status_code not in (200, 204):
            return {"ok": False, "error": f"kernels/delete HTTP {resp.status_code}"}
        self._last_restart = 0.0
        return {"ok": True, "deleted": self.kernel, "source_kept": True}

    async def _kernel_active(self) -> tuple[bool, str]:
        """Whether Kaggle already has a run for this kernel that has not finished.

        A queued kernel is progress, not a failure. Pushing another version while Kaggle reports
        QUEUED/RUNNING creates a second batch session, hits the per-account session cap, and can
        leave the original run stuck behind the duplicate. The health loop must wait for Kaggle's
        own state instead of treating "no tunnel yet" as "start another one".
        """
        try:
            state = await self.kernel_state()
        except Exception:  # noqa: BLE001 - an unreadable state must not block recovery
            return False, ""
        status = str(state.get("status") or "").upper()
        return status in {"QUEUED", "RUNNING", "STARTING"}, status

    async def ensure(self) -> Dict[str, Any]:
        """Probe; recover if the endpoint is down. Never raises."""
        async with self._lock:
            state = await self.health(force=True)
            if state.get("ok"):
                return state
            if not self.configured:
                return state
            if await self._switched_off():
                # The operator turned the GPU off: probing keeps the panel honest, but nothing
                # may spend quota by starting it again behind their back.
                return {**state, "recovery": {"ok": False, "error": "switched off by the operator"}}
            if time.time() < self._quota_blocked_until:
                return {**state, "recovery": {"ok": False, "quota": True,
                                              "error": self._quota_message or "weekly GPU quota reached"}}
            # The kernel authenticates its register/heartbeat with this key. Load it even while
            # waiting for a queued run, otherwise the first registration is rejected as unauthorised.
            await self.kernel_control_key()
            active, kernel_status = await self._kernel_active()
            if active:
                return {**state, "recovery": {"ok": False, "waiting": True,
                                              "error": f"Kaggle reports the kernel is {kernel_status.lower()}; "
                                                       "waiting instead of starting another run"}}
            log.warning("kaggle endpoint %s is %s; attempting recovery", self.url, state.get("status"))
            recovered = await self.restart()
            if recovered.get("ok"):
                return await self.health(force=True)
            if not recovered.get("waiting"):
                log.warning("kaggle recovery for %s failed: %s", self.kernel, recovered.get("error"))
            return {**state, "recovery": recovered}

    # --------------------------------------------------------------- reporting
    async def status(self) -> Dict[str, Any]:
        state = await self.health()
        return {"provider": "kaggle-gpu", "label": self.label, "kernel": self.kernel,
                "model": self.model, "url": self.url, "configured": self.configured,
                "health": state, "restartable": bool(self.username and self.kaggle_key),
                "kernel_state": await self.kernel_state(),
                "quota": await self.quota_official(),
                "last_restart": int(self._last_restart or 0)}

    async def kernel_state(self) -> Dict[str, Any]:
        """What Kaggle says the notebook is doing — the only truth while the tunnel is silent."""
        if not (self.username and self.kaggle_key):
            return {"known": False, "error": "no Kaggle credentials configured"}
        try:
            resp = await self.http.get(f"{KAGGLE_API}/kernels/status", timeout=20.0,
                                       params={"userName": self.username, "kernelSlug": self.kernel.split("/")[-1]},
                                       headers={"Authorization": f"Bearer {self.kaggle_key}"})
            if resp.status_code != 200:
                return {"known": False, "error": f"kernels/status HTTP {resp.status_code}"}
            body = resp.json()
            raw = str(body.get("status") or "")
            return {"known": True, "status": raw.split(".")[-1].upper(),
                    "failure": str(body.get("failureMessage") or "")[:200]}
        except Exception as exc:  # noqa: BLE001 - a status report never breaks the panel
            return {"known": False, "error": f"{type(exc).__name__}: {str(exc)[:120]}"}

    # ------------------------------------------------------------------ power policy
    # The GPU is the expensive part of this deployment: a Kaggle T4 session burns quota every
    # second it runs. So power is explicit — an operator switch, an idle timer, and a cooperative
    # stop that the kernel honours on its next heartbeat. Nothing here can stop a session Kaggle
    # has already begun, which is why the kernel polls instead of being killed.
    async def _read(self, key: str, default: Any) -> Any:
        if self.store is None:
            return default
        try:
            raw = await self.store.get_setting(key)
        except Exception as exc:  # noqa: BLE001 - power state must never break a request
            log.warning("could not read %s: %s", key, type(exc).__name__)
            return default
        if not raw:
            return default
        try:
            return json.loads(raw)
        except ValueError:
            return default

    async def _write(self, key: str, value: Any) -> None:
        if self.store is None:
            return
        try:
            await self.store.set_setting(key, json.dumps(value))
        except Exception as exc:  # noqa: BLE001
            log.warning("could not persist %s: %s", key, type(exc).__name__)

    async def _power(self) -> Dict[str, Any]:
        state = await self._read(self._k(POWER_KEY), {})
        if not isinstance(state, dict):
            state = {}
        self._stop_flag = bool(state.get("stop_requested"))
        return state

    async def _save_power(self, **patch: Any) -> Dict[str, Any]:
        state = await self._power()
        state.update(patch)
        state["updated_at"] = time.time()
        self._stop_flag = bool(state.get("stop_requested"))
        await self._write(self._k(POWER_KEY), state)
        return state

    async def _switched_off(self) -> bool:
        return bool((await self._power()).get("stop_requested"))

    async def settings(self) -> Dict[str, Any]:
        data = await self._read(self._k(SETTINGS_KEY), {})
        if not isinstance(data, dict):
            data = {}
        try:
            idle = int(data.get("idle_minutes") or IDLE_DEFAULT_MINUTES)
        except (TypeError, ValueError):
            idle = IDLE_DEFAULT_MINUTES
        try:
            weekly = float(data.get("weekly_hours") or WEEKLY_HOURS_DEFAULT)
        except (TypeError, ValueError):
            weekly = WEEKLY_HOURS_DEFAULT
        return {"idle_minutes": max(1, min(600, idle)),
                "idle_choices": list(IDLE_CHOICES),
                "weekly_hours": max(1.0, min(200.0, weekly))}

    async def update_settings(self, *, idle_minutes: Optional[int] = None,
                              weekly_hours: Optional[float] = None) -> Dict[str, Any]:
        data = await self.settings()
        if idle_minutes is not None:
            value = int(idle_minutes)
            if value not in IDLE_CHOICES and not (1 <= value <= 600):
                raise KaggleEndpointError(
                    "bad_timer", f"The idle timer must be one of {list(IDLE_CHOICES)} or 1-600 minutes.")
            data["idle_minutes"] = value
        if weekly_hours is not None:
            hours = float(weekly_hours)
            if not (1.0 <= hours <= 200.0):
                raise KaggleEndpointError("bad_quota", "The weekly allowance must be between 1 and 200 GPU hours.")
            data["weekly_hours"] = round(hours, 2)
        await self._write(self._k(SETTINGS_KEY), {"idle_minutes": data["idle_minutes"],
                                         "weekly_hours": data["weekly_hours"]})
        return data

    def busy_reason(self) -> str:
        """Work in flight — a stop must never be issued while a task is running."""
        try:
            active = int(self.runs.active_count()) if self.runs is not None else 0
        except Exception:  # noqa: BLE001
            active = 0
        return f"{active} task(s) running" if active else ""

    async def note_activity(self, reason: str = "") -> None:
        """A real model call happened: restart the idle clock."""
        await self._save_power(last_activity=time.time(), last_activity_reason=reason[:80])
        await self._open_session()

    async def _sessions(self) -> List[Dict[str, Any]]:
        data = await self._read(self._k(SESSIONS_KEY), [])
        return data if isinstance(data, list) else []

    async def _open_session(self) -> None:
        """Record that the GPU is being used, so weekly hours are measured rather than guessed."""
        sessions = await self._sessions()
        if sessions and sessions[-1].get("end") is None:
            return
        sessions.append({"start": time.time(), "end": None})
        await self._write(self._k(SESSIONS_KEY), sessions[-400:])

    async def _close_session(self) -> None:
        sessions = await self._sessions()
        if sessions and sessions[-1].get("end") is None:
            sessions[-1]["end"] = time.time()
            await self._write(self._k(SESSIONS_KEY), sessions)

    async def start(self, *, wait: bool = False) -> Dict[str, Any]:
        """Turn the GPU on: clear any stop order and run the kernel again if it is not serving."""
        now = time.time()
        await self._save_power(stop_requested=False, stop_reason="", stop_requested_at=0,
                               started_at=now, last_activity=now,
                               last_activity_reason="switched on by the operator")
        state = await self.health(force=True)
        if state.get("ok"):
            await self._open_session()
            return {"ok": True, "already": True, "state": "ONLINE", "health": state}
        if time.time() < self._quota_blocked_until:
            await self._save_power(last_start_error=self._quota_message)
            return {"ok": False, "quota": True, "state": "BLOCKED",
                    "error": self._quota_message or "weekly GPU quota reached"}
        if wait:
            return await self.restart(force=True)
        if self._start_task is not None and not self._start_task.done():
            return {"ok": True, "starting": True, "state": "STARTING",
                    "message": "The GPU is already booting."}
        # The kernel takes minutes to load 12.8 GB of weights, so the request must not hold the
        # browser open for it; the health loop reports progress and recovery failures.
        self._start_task = asyncio.create_task(self._start_quietly())
        return {"ok": True, "starting": True, "state": "STARTING",
                "message": "The GPU is booting; this page will show it come online."}

    async def _start_quietly(self) -> None:
        try:
            result = await self.restart(wait_s=1800.0, force=True)
            if not result.get("ok"):
                log.warning("kaggle start failed: %s", result.get("error"))
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - a failed boot must not crash the loop
            log.warning("kaggle start raised: %s", type(exc).__name__)

    async def stop(self, *, reason: str = "switched off by the operator", force: bool = False) -> Dict[str, Any]:
        """Order the kernel to finish. Kaggle cannot cancel a session, so the kernel stops itself."""
        busy = self.busy_reason()
        if busy and not force:
            raise KaggleEndpointError("gpu_busy", f"The GPU is still working ({busy}); it will stop when that finishes.")
        if self._start_task is not None and not self._start_task.done():
            self._start_task.cancel()
        state = await self._save_power(stop_requested=True, stop_reason=reason, stop_requested_at=time.time())
        await self._close_session()
        # Drop the endpoint from the catalogue immediately: nothing may route to a GPU being stopped.
        self._health = {"ok": False, "status": "STOPPING", "model": self.model,
                        "error": reason, "checked_at": int(time.time())}
        self._checked = time.time()
        return {"ok": True, "state": "STOPPING", "reason": reason,
                "stop_requested_at": int(state["stop_requested_at"])}

    async def check_idle(self) -> Dict[str, Any]:
        """Called by the app loop: stop the GPU after the configured idle window, never mid-task."""
        state = await self._power()
        settings = await self.settings()
        if state.get("stop_requested"):
            return await self.panel()
        if not (self._health.get("ok") and self.url):
            return await self.panel()
        last = float(state.get("last_activity") or state.get("started_at") or self._first_seen)
        idle_for = time.time() - last
        if idle_for < settings["idle_minutes"] * 60:
            return await self.panel()
        if self.busy_reason():
            # A running task keeps the GPU: the clock restarts instead of stopping under it.
            await self._save_power(last_activity=time.time(), last_activity_reason="task in progress")
            return await self.panel()
        try:
            await self.stop(reason=f"idle {int(idle_for // 60)} min")
        except KaggleEndpointError:
            pass
        return await self.panel()

    # ------------------------------------------------------- kernel channel (register/heartbeat)
    async def register(self, *, base_url: str = "", session: str = "", **_: Any) -> Dict[str, Any]:
        """The kernel says it is serving. A manual stop stays ordered; a stale idle stop does not."""
        if base_url:
            self.url = base_url.rstrip("/")
        await self._save_power(started_at=time.time(), last_heartbeat=time.time(),
                               last_activity=time.time(), last_activity_reason="kernel registered")
        # While a kernel is queued, check_idle can order an idle stop against the previous
        # session. That order must not kill the run that has just come up, or the GPU can
        # never recover: it registers, reads the stale stop, and exits in the same second.
        state = await self._power()
        if state.get("stop_requested") and str(state.get("stop_reason") or "").startswith("idle"):
            await self._save_power(stop_requested=False, stop_reason="", stop_requested_at=0,
                                   last_activity=time.time(), last_activity_reason="kernel registered")
        await self._open_session()
        await self.health(force=True)
        return {"ok": True, "state": "READY" if self._health.get("ok") else "LOADING"}

    async def heartbeat(self, *, busy: bool = False, base_url: str = "", phase: str = "", **_: Any) -> Dict[str, Any]:
        """The kernel asks whether to stop, and says what it is doing."""
        if base_url:
            self.url = base_url.rstrip("/")
        state = await self._save_power(last_heartbeat=time.time())
        if busy:
            await self._save_power(last_activity=time.time(), last_activity_reason="inference in flight")
        stop = bool(state.get("stop_requested")) and not busy and not self.busy_reason()
        if stop:
            await self._close_session()
        return {"stop": stop, "state": "READY" if self._health.get("ok") else "OFF",
                "reason": state.get("stop_reason", "")}

    # ------------------------------------------------------------------ quota accounting
    async def quota_official(self, *, force: bool = False) -> Dict[str, Any]:
        """Kaggle's own GPU and TPU quota, or ``{"ok": False, ...}`` when it cannot be read.

        This is ``kernels.KernelsApiService/GetAcceleratorQuotaStatistics`` — the RPC behind the
        official client's ``kaggle kernels quota``. Kaggle is the only authority for hours, so a
        failure is reported as unavailable; it never degrades into a guessed number.
        """
        if not self.kaggle_key:
            return {"ok": False, "error": "no Kaggle credentials configured"}
        if self.http is None:
            return {"ok": False, "error": "no HTTP client"}
        if not force and self._quota_cache and time.time() - self._quota_checked < QUOTA_TTL_S:
            return self._quota_cache
        try:
            resp = await self.http.post(KAGGLE_QUOTA_URL, json={}, timeout=30.0,
                                        headers={"Authorization": f"Bearer {self.kaggle_key}",
                                                 "Content-Type": "application/json",
                                                 "Accept": "application/json"})
            if resp.status_code != 200:
                return {"ok": False, "error": f"quota HTTP {resp.status_code}"}
            payload = resp.json()
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:160]}"}
        out = {"ok": True, "checked_at": int(time.time()),
               "refresh_at": str(payload.get("quotaRefreshTime") or ""),
               "source": "Kaggle GetAcceleratorQuotaStatistics",
               "gpu": _quota_block(payload.get("gpuQuota")),
               "tpu": _quota_block(payload.get("tpuQuota"))}
        self._quota_cache, self._quota_checked = out, time.time()
        return out

    async def _quota_refusal(self) -> str:
        """Kaggle's own refusal message when it has said the weekly quota is gone, else ``""``.

        A refusal recorded by an earlier process still holds until the week resets, so the stored
        ``last_start_error`` is checked too — otherwise a restart would silently turn "quota
        exhausted" back into a comfortable "30 h left".
        """
        if time.time() < self._quota_blocked_until:
            return self._quota_message or "weekly GPU quota reached"
        power = await self._power()
        last = str(power.get("last_start_error") or "")
        return last if "quota" in last.lower() else ""

    async def usage(self) -> Dict[str, Any]:
        """Weekly accelerator hours, preferring Kaggle's reported figures over local measurement.

        Kaggle's quota RPC answers for GPU and TPU alike. When it is reachable its numbers are used
        verbatim; when it is not, the hours are the ones measured here and the response says so.
        A measured "0 h used" is never shown as "30 h left" while Kaggle is refusing a run.
        """
        from .kaggle_gpu import kaggle_week

        settings = await self.settings()
        start, end = kaggle_week()
        sessions = await self._sessions()
        used = 0.0
        counted = 0
        for item in sessions:
            try:
                s = float(item.get("start") or 0)
                e = float(item.get("end") or time.time())
            except (TypeError, ValueError):
                continue
            if e <= start or s >= end:
                continue
            counted += 1
            used += max(0.0, min(e, end) - max(s, start))
        current = 0.0
        if sessions and sessions[-1].get("end") is None and self._health.get("ok"):
            current = max(0.0, time.time() - float(sessions[-1].get("start") or time.time()))

        official = await self.quota_official()
        refusal = await self._quota_refusal()
        measured = used / 3600.0
        if official.get("ok"):
            gpu = official["gpu"]
            allowance = gpu["total_hours"] or settings["weekly_hours"]
            total = gpu["used_hours"]
            remaining = gpu["remaining_hours"]
            exhausted = bool(gpu["exhausted"])
            source = "reported by Kaggle (GetAcceleratorQuotaStatistics)"
            basis = ("Kaggle reports GPU and TPU hours directly; the reset time is Kaggle's own "
                     "quotaRefreshTime.")
        else:
            allowance = settings["weekly_hours"]
            total = allowance if refusal else measured
            remaining = max(0.0, allowance - total)
            exhausted = bool(refusal)
            source = ("Kaggle refused a run for the weekly GPU quota; Kaggle exposes no usage "
                      "API, so the week is reported as fully consumed"
                      if refusal else "measured from observed GPU sessions (Kaggle quota unreadable)")
            basis = (f"Kaggle's published minimum is {KAGGLE_WEEKLY_MINIMUM:g} GPU hours per week. "
                     f"The quota RPC could not be read, so the allowance is a labelled setting.")
        return {"provider": "Kaggle GPU",
                "week_start": int(start), "week_end": int(end),
                "week_label": time.strftime("%Y-%m-%d", time.gmtime(start)),
                "hours_total": round(allowance, 2),
                "hours_used": round(total, 2),
                "hours_remaining": round(remaining, 2),
                "percent_used": round(min(100.0, (total / allowance) * 100.0), 1) if allowance else 0.0,
                "quota_exhausted": exhausted,
                "quota_message": refusal[:200],
                "quota_source": source,
                "quota_refresh_at": official.get("refresh_at", "") if official.get("ok") else "",
                "tpu": official.get("tpu") if official.get("ok") else None,
                "current_session_seconds": round(current),
                "sessions_this_week": counted,
                "idle_minutes": settings["idle_minutes"],
                "usage_source": source,
                "hours_basis": basis,
                "updated_at": int(time.time())}

    async def panel(self) -> Dict[str, Any]:
        """Everything the chat's GPU button needs, in one round-trip."""
        status = await self.status()
        power = await self._power()
        settings = await self.settings()
        usage = await self.usage()
        return {**status, "power": {
                    "on": not bool(power.get("stop_requested")),
                    "stop_requested": bool(power.get("stop_requested")),
                    "stop_reason": power.get("stop_reason", ""),
                    "starting": bool(self._start_task is not None and not self._start_task.done()),
                    "last_activity": power.get("last_activity"),
                    "last_activity_reason": power.get("last_activity_reason", ""),
                    "busy": self.busy_reason(),
                    "last_start_error": power.get("last_start_error", ""),
                    "quota_blocked": time.time() < self._quota_blocked_until},
                "settings": settings, "usage": usage}
