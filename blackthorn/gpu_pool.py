"""Primary GPU first, the spare Kaggle account only when the primary cannot serve.

Two ``KaggleDirectEndpoint`` objects are held side by side. The pool answers every call the rest of
the app already makes (``status``, ``panel``, ``start``, ``stop``, ``ensure``, ``health`` …) against
whichever GPU is currently serving, and adds the rotation facts the controller displays: which GPU
is active, why, and what the other one is doing.

The policy is deliberately boring: the primary wins whenever it can answer. The backup is started
only after the primary has failed a health probe *and* the backup is not already known to be down,
and it is stopped again as soon as the primary answers — a spare that keeps running would burn the
weekly quota the whole point of the spare is to preserve.
"""

from __future__ import annotations

from typing import Any, Dict, Optional


class GpuPool:
    """Routes the app's GPU calls to the primary, or to the backup when the primary is down."""

    def __init__(self, primary: Any, backup: Any = None):
        self.primary = primary
        self.backup = backup
        self._active = "primary"
        self._last_switch = 0.0
        self._history: list = []
        self.colab = None

    # ------------------------------------------------------------------ selection
    @property
    def active_name(self) -> str:
        return self._active

    @property
    def active(self) -> Any:
        """The endpoint that is serving now (the primary unless a failover is in force)."""
        if self._active == "backup" and self.backup is not None:
            return self.backup
        return self.primary

    @property
    def other(self) -> Any:
        return self.primary if self.active is self.backup else self.backup

    def _switch(self, name: str, reason: str) -> None:
        if name != self._active:
            import time
            self._active = name
            self._last_switch = time.time()
            self._history.append({"at": int(self._last_switch), "to": name, "reason": reason})
            del self._history[:-20]

    # ------------------------------------------------------------------ pass-through
    # These mirror ``KaggleDirectEndpoint`` so callers do not need to know a pool exists.
    @property
    def colab_live(self) -> bool:
        return bool(getattr(self.colab, "colab_live", False))

    @property
    def live_endpoints(self) -> Dict[str, str]:
        endpoints = dict(getattr(self.active, "live_endpoints", {}) or {})
        endpoints.update(getattr(self.colab, "live_endpoints", {}) or {})
        return endpoints

    @property
    def key(self) -> str:
        if self.colab_live:
            return "sk-local"
        return getattr(self.active, "key", "")

    @property
    def model(self) -> str:
        if self.colab_live:
            return getattr(self.colab, "model", "")
        return getattr(self.active, "model", "")

    @property
    def url(self) -> str:
        if self.colab_live:
            return getattr(self.colab, "url", "")
        return getattr(self.active, "url", "")

    @property
    def kernel_token(self) -> str:
        return getattr(self.active, "kernel_token", "")

    @property
    def label(self) -> str:
        if self.colab_live:
            return "Qwen3.8 27B (Colab GPU)"
        return getattr(self.active, "label", "")

    def busy_reason(self) -> str:
        return self.active.busy_reason()

    async def note_activity(self, reason: str = "") -> None:
        await self.active.note_activity(reason)

    async def settings(self) -> Dict[str, Any]:
        return await self.active.settings()

    async def update_settings(self, **kwargs: Any) -> Dict[str, Any]:
        return await self.active.update_settings(**kwargs)

    async def usage(self) -> Dict[str, Any]:
        return await self.active.usage()

    async def quota_official(self, *, force: bool = False) -> Dict[str, Any]:
        return await self.active.quota_official(force=force)

    async def register(self, **kwargs: Any) -> Dict[str, Any]:
        return await self.active.register(**kwargs)

    async def heartbeat(self, **kwargs: Any) -> Dict[str, Any]:
        return await self.active.heartbeat(**kwargs)

    async def check_idle(self) -> Dict[str, Any]:
        return await self.active.check_idle()

    # ------------------------------------------------------------------ failover
    async def health(self, *, force: bool = False) -> Dict[str, Any]:
        """The active GPU's health, failing over to the spare when the primary stops answering."""
        state = await self.primary.health(force=force)
        if state.get("ok"):
            self._switch("primary", "primary answered")
            return state
        if self.backup is None:
            return state
        spare = await self.backup.health(force=force)
        if spare.get("ok"):
            self._switch("backup", "primary unreachable")
            return spare
        # Neither is up: report the primary, which is the one that gets started first.
        self._switch("primary", "neither GPU answered")
        return state

    async def ensure(self) -> Dict[str, Any]:
        """Bring a GPU up: the primary if it can, otherwise the spare."""
        result = await self.primary.ensure()
        if result.get("ok") or self.backup is None:
            self._switch("primary", "primary ensured")
            return result
        reason = str(result.get("error") or result.get("status") or "")
        self._share_source()
        spare = await self.backup.ensure()
        if spare.get("ok"):
            self._switch("backup", f"primary failed: {reason}"[:160])
            return spare
        return result

    async def start(self, *, wait: bool = False) -> Dict[str, Any]:
        result = await self.primary.start(wait=wait)
        if result.get("ok") or self.backup is None:
            self._switch("primary", "primary started")
            return result
        self._share_source()
        spare = await self.backup.start(wait=wait)
        if spare.get("ok"):
            self._switch("backup", "primary could not start")
            return spare
        return result

    def _share_source(self) -> None:
        """Give the spare the source the primary already read.

        A spare token can be scoped to push but not to pull. Re-reading the same notebook with it
        then fails before the push, so recovery never happens even though the account is healthy.
        The source is the same notebook; only the control key is patched per slot.
        """
        if self.backup is None or getattr(self.backup, "_source", ""):
            return
        source = getattr(self.primary, "_source", "")
        if source:
            self.backup._source = source

    async def reset(self) -> Dict[str, Any]:
        """Delete the active stuck kernel; the next start pushes a clean version."""
        result = await self.primary.reset()
        if result.get("ok"):
            self._switch("primary", "kernel reset")
            return result
        if self.backup is not None:
            spare = await self.backup.reset()
            if spare.get("ok"):
                self._switch("backup", "primary kernel reset failed")
                return spare
        return result

    async def stop(self, *, reason: str = "switched off by the operator", force: bool = False) -> Dict[str, Any]:
        return await self.active.stop(reason=reason, force=force)

    # ------------------------------------------------------------------ reporting
    async def _side(self, endpoint: Any, name: str) -> Dict[str, Any]:
        if endpoint is None:
            return {"name": name, "configured": False, "active": False}
        state = await endpoint.status()
        usage = await endpoint.usage()
        return {"name": name, "configured": bool(getattr(endpoint, "configured", False)),
                "active": name == self._active,
                "ok": bool((state.get("health") or {}).get("ok")),
                "kernel": getattr(endpoint, "kernel", ""),
                "url": state.get("url", ""),
                "model": state.get("model", ""),
                "health": state.get("health"),
                "power": state.get("power"),
                "hours_remaining": usage.get("hours_remaining"),
                "quota_exhausted": usage.get("quota_exhausted")}

    async def status(self) -> Dict[str, Any]:
        """The active GPU's status, plus both sides and the rotation state."""
        active_status = await self.active.status()
        out = dict(active_status)
        out["active"] = self._active
        out["primary"] = await self._side(self.primary, "primary")
        out["backup"] = await self._side(self.backup, "backup")
        out["rotation"] = {"active": self._active, "backup_configured": self.backup is not None,
                           "last_switch": int(self._last_switch), "history": self._history[-10:]}
        return out

    async def panel(self) -> Dict[str, Any]:
        out = dict(await self.active.panel())
        out["active"] = self._active
        out["primary"] = await self._side(self.primary, "primary")
        out["backup"] = await self._side(self.backup, "backup")
        out["rotation"] = {"active": self._active, "backup_configured": self.backup is not None,
                           "last_switch": int(self._last_switch), "history": self._history[-10:]}
        return out
