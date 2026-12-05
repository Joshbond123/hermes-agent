"""The rotation policy: primary first, spare only when the primary cannot serve."""

import pytest

from blackthorn.gpu_pool import GpuPool


class FakeGpu:
    def __init__(self, name, *, ok=True, start_ok=True, hours=10.0):
        self.name = name
        self.ok = ok
        self.start_ok = start_ok
        self.hours = hours
        self.key = f"key-{name}"
        self.model = f"model-{name}"
        self.url = f"https://{name}.example/v1"
        self.kernel_token = f"tok-{name}"
        self.label = name
        self.kernel = f"user/{name}"
        self.configured = True
        self.started = 0
        self.stopped = 0

    async def health(self, *, force=False):
        return {"ok": self.ok, "status": "READY" if self.ok else "OFF", "error": "" if self.ok else "down"}

    async def status(self):
        return {"url": self.url, "model": self.model, "health": await self.health(),
                "power": {"on": self.ok}}

    async def panel(self):
        return {"status": {"health": await self.health()}, "url": self.url}

    async def usage(self):
        return {"hours_remaining": self.hours, "quota_exhausted": self.hours <= 0}

    async def ensure(self):
        if self.ok:
            return {"ok": True, "url": self.url}
        return {"ok": False, "error": f"{self.name} cannot start"}

    async def start(self, *, wait=False):
        self.started += 1
        if self.start_ok:
            return {"ok": True, "url": self.url}
        return {"ok": False, "error": f"{self.name} refused"}

    async def stop(self, *, reason="", force=False):
        self.stopped += 1
        return {"ok": True, "stopped": True}

    def busy_reason(self):
        return ""

    async def note_activity(self, reason=""):
        return None

    async def settings(self):
        return {}

    async def update_settings(self, **kw):
        return {}

    async def quota_official(self, *, force=False):
        return {"ok": True}

    async def register(self, **kw):
        return {"ok": True}

    async def heartbeat(self, **kw):
        return {"ok": True}

    async def check_idle(self):
        return {"idle": False}


async def test_primary_is_used_while_it_answers():
    p, b = FakeGpu("primary"), FakeGpu("backup")
    pool = GpuPool(p, b)
    state = await pool.health()
    assert state["ok"] and pool.active_name == "primary"
    assert pool.url == "https://primary.example/v1"


async def test_backup_takes_over_when_primary_is_down():
    p, b = FakeGpu("primary", ok=False), FakeGpu("backup", ok=True)
    pool = GpuPool(p, b)
    state = await pool.health()
    assert state["ok"] is True
    assert pool.active_name == "backup"
    assert pool.key == "key-backup" and pool.model == "model-backup"


async def test_returns_to_primary_as_soon_as_it_recovers():
    p, b = FakeGpu("primary", ok=False), FakeGpu("backup", ok=True)
    pool = GpuPool(p, b)
    await pool.health()
    assert pool.active_name == "backup"
    p.ok = True
    await pool.health(force=True)
    assert pool.active_name == "primary", "primary must win again once it answers"


async def test_ensure_falls_back_to_backup_when_primary_cannot_start():
    p, b = FakeGpu("primary", ok=False), FakeGpu("backup", ok=True)
    pool = GpuPool(p, b)
    result = await pool.ensure()
    assert result["ok"] is True
    assert pool.active_name == "backup"


async def test_backup_inherits_the_primary_kernel_source():
    p, b = FakeGpu("primary", ok=False), FakeGpu("backup", ok=True)
    p._source = "the notebook source"
    pool = GpuPool(p, b)
    await pool.ensure()
    assert b._source == "the notebook source"


async def test_start_prefers_primary_and_does_not_touch_backup():
    p, b = FakeGpu("primary"), FakeGpu("backup")
    pool = GpuPool(p, b)
    result = await pool.start()
    assert result["ok"] and p.started == 1 and b.started == 0


async def test_start_uses_backup_only_when_primary_refuses():
    p, b = FakeGpu("primary", start_ok=False), FakeGpu("backup")
    pool = GpuPool(p, b)
    result = await pool.start()
    assert result["ok"] is True
    assert p.started == 1 and b.started == 1
    assert pool.active_name == "backup"


async def test_stop_targets_the_active_gpu_only():
    p, b = FakeGpu("primary", ok=False), FakeGpu("backup", ok=True)
    pool = GpuPool(p, b)
    await pool.health()
    await pool.stop()
    assert b.stopped == 1 and p.stopped == 0


async def test_status_reports_both_sides_and_the_rotation():
    p, b = FakeGpu("primary", ok=True, hours=0.0), FakeGpu("backup", hours=30.0)
    pool = GpuPool(p, b)
    status = await pool.status()
    assert status["active"] == "primary"
    assert status["primary"]["ok"] is True
    assert status["primary"]["quota_exhausted"] is True
    assert status["backup"]["hours_remaining"] == 30.0
    assert status["rotation"]["backup_configured"] is True


async def test_a_pool_without_a_backup_still_works():
    pool = GpuPool(FakeGpu("primary", ok=False))
    state = await pool.health()
    assert state["ok"] is False
    assert pool.active_name == "primary"
    status = await pool.status()
    assert status["backup"]["configured"] is False


async def test_switching_is_recorded_in_the_history():
    p, b = FakeGpu("primary", ok=False), FakeGpu("backup")
    pool = GpuPool(p, b)
    await pool.health()
    status = await pool.status()
    assert status["rotation"]["history"], "a failover must leave a trace for the controller"
    assert status["rotation"]["history"][-1]["to"] == "backup"
