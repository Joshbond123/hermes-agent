"""Test double for the OpenHands computer.

The fake implements only the surface ``api.py`` and the power loop actually call, and it forwards
``/computer/*`` to the scripted fake backend over HTTP — so the route, the manager's translation and
the tool code are all the real ones; only the sandbox is replaced.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any, Dict, List, Optional

import httpx


class FakeSandboxAPI:
    """The slice of the OpenHands sandboxes API the manager uses."""

    def __init__(self, sandbox_id: str = "fakeSandbox0001", status: str = "RUNNING"):
        self.id = sandbox_id
        self.status = status
        self.calls: List[str] = []
        self.key = "fake-session-key"
        self.url = "https://fake-agent.invalid"

    def _row(self) -> Dict[str, Any]:
        return {"id": self.id, "status": self.status, "session_api_key": self.key,
                "sandbox_spec_id": "fake", "started_by": "test",
                "exposed_urls": [{"name": "AGENT_SERVER", "url": self.url}]}

    async def find(self, sandbox_id: str) -> Optional[Dict[str, Any]]:
        self.calls.append("find")
        return self._row() if sandbox_id == self.id else None

    async def create(self) -> Dict[str, Any]:
        self.calls.append("create")
        self.status = "RUNNING"
        return self._row()

    async def resume(self, sandbox_id: str) -> Dict[str, Any]:
        self.calls.append("resume")
        self.status = "RUNNING"
        return {"ok": True}

    async def pause(self, sandbox_id: str) -> Dict[str, Any]:
        self.calls.append("pause")
        self.status = "PAUSED"
        return {"ok": True}


class FakeOpenHandsComputer:
    """Same interface as ``OpenHandsComputer``; the computer is the scripted fake backend."""

    def __init__(self, backend_url: str = "", *, store: Any = None, state: str = "ON",
                 sandbox_id: str = "fakeSandbox0001", idle_stop_s: int = 300, key: str = "test-key"):
        self.backend_url = backend_url.rstrip("/")
        self.store = store
        self._state = state
        self._sandbox_id = sandbox_id
        self.idle_stop_s = idle_stop_s
        self.api = FakeSandboxAPI(sandbox_id, "RUNNING" if state == "ON" else "PAUSED")
        self.capabilities = None
        self.privacy = None
        self._privacy_mode = "vpn+tor"
        self.checkpoint = None
        self.ledger = _FakeLedger()
        self.calls: List[Dict[str, Any]] = []
        self._error = ""
        self._last_activity = time.time()
        self._runs = 0
        self._client = httpx.AsyncClient(timeout=60, headers={"Authorization": f"Bearer {key}"})

    # -- the interface the app and the tools use ------------------------------------------------
    async def call(self, path: str, payload: Optional[Dict[str, Any]] = None, **kwargs: Any) -> Dict[str, Any]:
        payload = payload or {}
        self.calls.append({"path": path, "payload": payload})
        self.note_activity(f"tool:{path}")
        if self._state != "ON":
            await self.ensure_running()
        if path == "/computer/checkpoint":
            return {"ok": True, "published": True}
        route = {"exec": "/computer/exec", "write_file": "/computer/write_file",
                 "read_file": "/computer/read_file", "list_files": "/computer/list_files",
                 "fetch_url": "/computer/fetch_url", "read_sample": "/computer/read_sample"}.get(
            path.rsplit("/", 1)[-1], path)
        resp = await self._client.post(f"{self.backend_url}{route}", json=payload)
        try:
            return resp.json()
        except ValueError:
            return {"ok": False, "error": f"HTTP {resp.status_code}"}

    def note_activity(self, *_a: Any, **_k: Any) -> None:
        self._last_activity = time.time()

    def run_started(self) -> None:
        self._runs += 1
        self.note_activity("run_started")

    def run_touched(self, *_a: Any, **_k: Any) -> None:
        self.note_activity()

    def run_finished(self) -> None:
        self._runs = max(0, self._runs - 1)
        self.note_activity("run_finished")

    def idle_seconds(self) -> float:
        return max(0.0, time.time() - self._last_activity)

    def agent_using(self) -> bool:
        return self._runs > 0

    def agent_connected(self) -> bool:
        return self._state == "ON"

    async def ensure_running(self, **_k: Any) -> Dict[str, Any]:
        if self._state != "ON":
            await self.api.resume(self._sandbox_id)
        self._state = "ON"
        self._error = ""
        self.note_activity()
        return {"ok": True, "sandbox": self._sandbox_id, "state": "ON"}

    async def stop(self, *, reason: str = "idle", force: bool = False) -> Dict[str, Any]:
        if not force and self._runs:
            return {"ok": False, "stopped": False, "reason": "busy"}
        await self.api.pause(self._sandbox_id)
        self._state = "OFF"
        return {"ok": True, "stopped": True, "reason": reason}

    async def maybe_stop(self) -> Dict[str, Any]:
        if self._state != "ON":
            return {"ok": True, "stopped": False, "reason": "already_off"}
        if self._runs:
            return {"ok": True, "stopped": False, "reason": "busy"}
        if self.idle_seconds() < self.idle_stop_s:
            return {"ok": True, "stopped": False, "reason": "recent_activity",
                    "idle_seconds": int(self.idle_seconds())}
        return await self.stop(reason="idle")

    async def ensure_tools(self) -> Dict[str, Any]:
        return {}

    async def wait_for_tools(self, interval: float) -> None:
        await asyncio.sleep(interval)

    async def adopt(self, **_k: Any) -> Dict[str, Any]:
        return {"ok": True, "adopted": False, "reason": "already_on" if self._state == "ON" else "not_running"}

    async def handover(self, **_k: Any) -> Dict[str, Any]:
        await self.stop(reason="manual", force=True)
        return {"ok": True, "computer": await self.ensure_running()}

    async def keepalive(self) -> Dict[str, Any]:
        self.note_activity()
        return {"ok": True}

    async def status(self) -> Dict[str, Any]:
        return {"state": self._state, "name": self._sandbox_id, "sandbox": self._sandbox_id, "error": self._error,
                "agent_using": self.agent_using(), "agent_connected": self.agent_connected(),
                "runs_active": self._runs, "idle_seconds": int(self.idle_seconds()),
                "idle_stop_seconds": self.idle_stop_s, "idle_stop_hours": round(self.idle_stop_s / 3600, 2),
                "last_activity": "test", "workspace": "/workspace", "provider": "OpenHands sandbox",
                "boot": "fake-boot", "checkpoint": {"enabled": False, "last": {}}}

    async def lifecycle_snapshot(self) -> Dict[str, Any]:
        snap = await self.status()
        snap["sandbox"] = {"id": self._sandbox_id, "status": self.api.status}
        return snap

    async def privacy_status(self) -> Dict[str, Any]:
        direct = self._privacy_mode == "direct"
        state = {"configured": True, "applied": self._state == "ON" and not direct,
                 "mode": self._privacy_mode, "verified": self._state == "ON" and not direct,
                 "ready": self._state == "ON" and not direct,
                 "privacy_required": not direct, "privacy_enabled": not direct,
                 "network_mode": self._privacy_mode, "direct_network": direct,
                 "root_ready": self._state == "ON", "root_scope": "sandbox",
                 "kill_switch": not direct, "wireproxy": "up" if not direct else "down",
                 "tor": "up" if not direct else "down", "privoxy": "up" if not direct else "down",
                 "exit_ip": "198.51.100.7" if not direct else "",
                 "tor_exit_ip": "203.0.113.9" if not direct else "",
                 "dns": "127.0.0.1:5353" if not direct else "direct",
                 "endpoint": "198.51.100.1:51820"}
        if direct:
            state.update({"privacy_ready": True, "local_ready": self._state == "ON",
                          "external_ready": True, "external_blocked": False, "blocked": False})
        return state

    async def privacy_verify(self) -> Dict[str, Any]:
        return {"ok": True, "direct_egress": "blocked", "vpn_exit_ip": "198.51.100.7",
                "tor_exit_ip": "203.0.113.9", "tor_confirmed": True, "dns_resolver_ip": "203.0.113.9",
                "ipv6_egress": "blocked", "kill_switch": True, "kill_switch_failover": "held"}

    async def set_privacy_mode(self, mode: str) -> Dict[str, Any]:
        self._privacy_mode = mode
        return await self.privacy_status()


class _FakeLedger:
    def __init__(self) -> None:
        self.opened: List[str] = []

    async def open_interval(self, sandbox: str = "") -> None:
        self.opened.append(sandbox)

    async def close_interval(self) -> None:
        return None

    async def seconds_this_month(self) -> float:
        return 3600.0


def attach_fake_computer(services: Any, backend_url: str = "", *, state: str = "ON",
                         idle_stop_s: int = 300) -> FakeOpenHandsComputer:
    """Wire a fake OpenHands computer onto a Services instance (real routes, fake sandbox)."""
    computer = FakeOpenHandsComputer(backend_url, store=services.store, state=state, idle_stop_s=idle_stop_s)
    services.power = computer
    services.computer = computer
    return computer
