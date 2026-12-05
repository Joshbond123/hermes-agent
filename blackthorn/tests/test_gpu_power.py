"""The GPU controller: on/off, the 20-minute idle stop, and measured weekly hours.

These exercise the real ``KaggleDirectEndpoint`` power path against an in-memory store and a fake
task registry, so the numbers and decisions asserted here are the ones that ship.
"""

from __future__ import annotations

import json
import time

import httpx
import pytest

from blackthorn import kaggle_endpoint as mod
from blackthorn.kaggle_endpoint import KaggleDirectEndpoint, KaggleEndpointError


class FakeStore:
    def __init__(self):
        self.settings = {}

    async def get_setting(self, key):
        return self.settings.get(key)

    async def set_setting(self, key, value):
        self.settings[key] = value


class FakeRuns:
    def __init__(self, active=0):
        self._active = active

    def active_count(self):
        return self._active


def make_endpoint(*, runs_active=0, serving=True):
    ep = KaggleDirectEndpoint(http=None, store=FakeStore(), url="https://tunnel.example/v1",
                              key="sk-local", model="qwen3.8-27b-uncensored-q6_k",
                              runs=FakeRuns(runs_active), username="u", kaggle_key="k")
    if serving:
        ep._health = {"ok": True, "status": "ONLINE", "model": ep.model, "url": ep.url,
                      "checked_at": int(time.time())}
        ep._checked = time.time()  # inside the TTL: the probe result is reused, not re-run
    return ep


async def test_the_idle_window_defaults_to_twenty_minutes():
    ep = make_endpoint()
    settings = await ep.settings()
    assert settings["idle_minutes"] == 20
    assert 20 in settings["idle_choices"]


async def test_a_gpu_idle_past_the_window_is_told_to_stop():
    ep = make_endpoint()
    await ep._save_power(last_activity=time.time() - 21 * 60)
    await ep.check_idle()
    assert (await ep._power())["stop_requested"] is True
    assert ep.live_endpoints == {}, "a stopped GPU must leave the model catalogue at once"


async def test_a_gpu_inside_the_window_keeps_running():
    ep = make_endpoint()
    await ep._save_power(last_activity=time.time() - 19 * 60)
    await ep.check_idle()
    assert (await ep._power()).get("stop_requested") in (None, False)


async def test_a_running_task_is_never_stopped_and_restarts_the_clock():
    ep = make_endpoint(runs_active=1)
    await ep._save_power(last_activity=time.time() - 21 * 60)
    await ep.check_idle()
    power = await ep._power()
    assert not power.get("stop_requested")
    assert time.time() - float(power["last_activity"]) < 5


async def test_register_clears_a_stale_idle_stop():
    ep = make_endpoint(serving=False)
    await ep._save_power(stop_requested=True, stop_reason="idle 44 min",
                         stop_requested_at=time.time() - 60)
    await ep.register()
    assert (await ep._power())["stop_requested"] is False


async def test_register_preserves_a_manual_stop():
    ep = make_endpoint(serving=False)
    await ep._save_power(stop_requested=True, stop_reason="switched off by the operator",
                         stop_requested_at=time.time() - 60)
    await ep.register()
    assert (await ep._power())["stop_requested"] is True


async def test_the_switch_turns_the_gpu_back_on_and_the_kernel_is_told():
    ep = make_endpoint(serving=False)
    await ep.stop()
    assert ep.live_endpoints == {}
    result = await ep.start()
    assert result["ok"] is True
    assert (await ep._power())["stop_requested"] is False
    assert ep._stop_flag is False


async def test_a_switched_off_gpu_is_not_restarted_by_the_health_loop(monkeypatch):
    ep = make_endpoint(serving=False)
    await ep.stop()
    calls = []

    async def fake_restart(**kwargs):
        calls.append(kwargs)
        return {"ok": True}

    monkeypatch.setattr(ep, "restart", fake_restart)
    state = await ep.ensure()
    assert calls == [], "recovery must not spend quota behind an operator who switched it off"
    assert state["recovery"]["ok"] is False


async def test_a_queued_kernel_is_not_pushed_again(monkeypatch):
    """Kaggle's queue is progress; a second push would consume the account's session slot."""
    ep = make_endpoint(serving=False)
    calls = []

    async def fake_kernel_state():
        return {"known": True, "status": "QUEUED", "failure": ""}

    async def fake_restart(**kwargs):
        calls.append(kwargs)
        return {"ok": True}

    monkeypatch.setattr(ep, "kernel_state", fake_kernel_state)
    monkeypatch.setattr(ep, "restart", fake_restart)
    state = await ep.ensure()
    assert calls == [], "a queued run must be allowed to start before another is pushed"
    assert state["recovery"]["waiting"] is True
    assert "queued" in state["recovery"]["error"].lower()
    assert ep.kernel_token, "the control key must be loaded even while the kernel is queued"


async def test_a_manual_restart_also_waits_for_a_queued_kernel(monkeypatch):
    ep = make_endpoint(serving=False)

    async def fake_kernel_state():
        return {"known": True, "status": "QUEUED", "failure": ""}

    async def fake_push(source):
        raise AssertionError("a queued kernel must not be pushed again")

    monkeypatch.setattr(ep, "kernel_state", fake_kernel_state)
    monkeypatch.setattr(ep, "_push", fake_push)
    out = await ep.restart(force=True)
    assert out["waiting"] is True
    assert "queued" in out["error"].lower()


async def test_a_busy_gpu_refuses_a_stop_unless_it_is_forced():
    ep = make_endpoint(runs_active=1)
    with pytest.raises(KaggleEndpointError):
        await ep.stop()
    await ep.stop(force=True)
    assert (await ep._power())["stop_requested"] is True


async def test_the_kernel_heartbeat_carries_the_stop_order():
    ep = make_endpoint()
    assert (await ep.heartbeat(busy=False))["stop"] is False
    await ep.stop()
    assert (await ep.heartbeat(busy=False))["stop"] is True
    await ep.start()
    assert (await ep.heartbeat(busy=False))["stop"] is False


async def test_a_busy_kernel_is_never_told_to_stop():
    ep = make_endpoint()
    await ep.stop()
    assert (await ep.heartbeat(busy=True))["stop"] is False


async def test_weekly_hours_are_measured_from_observed_sessions():
    ep = make_endpoint()
    now = time.time()
    await ep._write(mod.SESSIONS_KEY, [
        {"start": now - 7200, "end": now - 3600},      # one hour, this week
        {"start": now - 1800, "end": None},            # the session that is open now
    ])
    usage = await ep.usage()
    assert usage["hours_used"] >= 1.0
    assert usage["hours_total"] == 30.0
    assert 0 < usage["hours_remaining"] < 30
    assert usage["sessions_this_week"] == 2
    assert "measured" in usage["usage_source"]


async def test_the_allowance_is_a_labelled_setting_that_can_be_corrected():
    ep = make_endpoint()
    settings = await ep.update_settings(weekly_hours=45.5, idle_minutes=30)
    assert settings["weekly_hours"] == 45.5 and settings["idle_minutes"] == 30
    assert (await ep.settings())["idle_minutes"] == 30
    with pytest.raises(KaggleEndpointError):
        await ep.update_settings(weekly_hours=0)


async def test_the_panel_reports_power_quota_and_settings_together():
    ep = make_endpoint()
    panel = await ep.panel()
    assert panel["power"]["on"] is True
    assert panel["usage"]["hours_total"] == 30.0
    assert panel["settings"]["idle_minutes"] == 20
    assert panel["health"]["ok"] is True


# --------------------------------------------------------------------- stop channel
def _notebook(cell_source: str) -> str:
    return json.dumps({"cells": [{"cell_type": "markdown", "source": "x"},
                                 {"cell_type": "code", "source": cell_source}],
                       "metadata": {}, "nbformat": 4, "nbformat_minor": 5})


KERNEL_CELL = '''CONFIG = _vexa_json.loads("{\\"servedModel\\":\\"m\\",\\"announceUrl\\":\\"\\",\\"announceKey\\":\\"\\"}")


def announce_loop(url):
    while not stop_event.is_set():
        stop_event.wait(300)
        if not stop_event.is_set():
            announce(url)


def direct_main():
    threading.Thread(target=announce_loop, args=(url,), daemon=True).start()
'''


def test_the_patched_kernel_polls_this_deployment_for_a_stop_order():
    out = mod.patch_kernel_source(_notebook(KERNEL_CELL), announce_url="https://app.example/",
                                  announce_key="vx-secret")
    code = "".join(json.loads(out)["cells"][1]["source"])
    assert '\\"announceUrl\\":\\"https://app.example\\"' in code
    assert '\\"announceKey\\":\\"vx-secret\\"' in code
    assert "def control_loop(url):" in code and "target=control_loop" in code
    compile(code, "kernel", "exec")


def test_a_kernel_that_changed_shape_is_refused_instead_of_half_patched():
    with pytest.raises(KaggleEndpointError):
        mod.patch_kernel_source(_notebook("print('hello')\n"), announce_url="https://app.example",
                                announce_key="k")
    with pytest.raises(KaggleEndpointError):
        mod.patch_kernel_source("not json", announce_url="https://app.example", announce_key="k")


async def test_the_control_key_is_minted_once_and_kept():
    ep = make_endpoint()
    first = await ep.kernel_control_key()
    assert first.startswith("vx-")
    ep2 = KaggleDirectEndpoint(http=None, store=ep.store, url=ep.url, key="k", model=ep.model)
    assert await ep2.kernel_control_key() == first


class FakePush(httpx.AsyncClient):
    """Kaggle's push API answers 200 with hasError when the weekly quota is spent."""

    def __init__(self, reply, status=200):
        super().__init__()
        self.reply, self.status, self.calls = reply, status, []

    async def post(self, url, **kwargs):
        self.calls.append(url)
        return httpx.Response(self.status, json=self.reply)


async def test_a_quota_refusal_is_reported_and_not_retried_every_minute():
    http = FakePush({"hasError": True, "error": "Maximum weekly GPU quota of 30.00 hours reached.",
                     "versionNumber": 0})
    ep = KaggleDirectEndpoint(http, store=FakeStore(), url="https://tunnel.example/v1", key="k",
                              model="m", username="u", kaggle_key="k",
                              public_url="https://app.example")
    ep._source = _notebook(KERNEL_CELL)
    ep._kernel_config = {}
    first = await ep.restart(force=True)
    assert first["ok"] is False and first["quota"] is True
    assert "quota" in first["error"]
    calls = len(http.calls)
    second = await ep.restart(force=True)
    assert second["quota"] is True and len(http.calls) == calls, "the week is spent; do not re-push"
    panel = await ep.panel()
    assert panel["power"]["quota_blocked"] is True
    assert "quota" in panel["power"]["last_start_error"]


async def test_a_refused_run_does_not_look_like_a_starting_gpu():
    http = FakePush({"hasError": True, "error": "Maximum weekly GPU quota of 30.00 hours reached."})
    ep = KaggleDirectEndpoint(http, store=FakeStore(), url="", key="k", model="m",
                              username="u", kaggle_key="k", public_url="https://app.example")
    ep._quota_blocked_until = time.time() + 600
    ep._quota_message = "Maximum weekly GPU quota of 30.00 hours reached."
    out = await ep.start()
    assert out["ok"] is False and out["state"] == "BLOCKED"


async def test_a_quota_refusal_is_never_reported_as_thirty_hours_left():
    """Kaggle's refusal is the only authoritative quota fact; a measured 0 h must not read as 30 h."""
    ep = make_endpoint()
    ep._quota_blocked_until = time.time() + 600
    ep._quota_message = "Maximum weekly GPU quota of 30.00 hours reached."
    usage = await ep.usage()
    assert usage["quota_exhausted"] is True
    assert usage["hours_remaining"] == 0.0
    assert usage["percent_used"] == 100.0
    assert "quota" in usage["quota_message"].lower()
    assert "refused" in usage["usage_source"]


async def test_a_quota_refusal_recorded_by_a_previous_process_still_counts():
    """After a restart the in-memory block is gone, but Kaggle keeps refusing until the week resets."""
    ep = make_endpoint()
    await ep._save_power(last_start_error="Maximum weekly GPU quota of 30.00 hours reached.")
    usage = await ep.usage()
    assert usage["quota_exhausted"] is True and usage["hours_remaining"] == 0.0


# ---------------------------------------------------------------- Kaggle's own quota RPC
REAL_QUOTA = {"quotaRefreshTime": "2026-12-05T00:00:00Z",
              "gpuQuota": {"timeUsed": "129600s", "timeReserved": "0s",
                           "totalTimeAllowed": "108000s", "minimumTimeAllowed": "108000s"},
              "tpuQuota": {"timeUsed": "0s", "timeReserved": "0s",
                           "totalTimeAllowed": "72000s", "minimumTimeAllowed": "72000s"}}


class _Resp:
    def __init__(self, payload, status=200):
        self.status_code = status
        self._payload = payload

    def json(self):
        return self._payload


class FakeQuota:
    def __init__(self, payload=REAL_QUOTA, status=200):
        self.payload, self.status, self.calls, self.last = payload, status, 0, None

    async def post(self, url, **kw):
        self.calls += 1
        self.last = (url, kw)
        return _Resp(self.payload, self.status)


def quota_endpoint(fake):
    return KaggleDirectEndpoint(http=fake, store=FakeStore(), url="https://tunnel.example/v1",
                                key="sk-local", model="qwen3.8-27b-uncensored-q6_k",
                                runs=FakeRuns(0), username="black797", kaggle_key="KGAT_x")


async def test_kaggle_reported_quota_beats_local_measurement():
    """Kaggle's RPC is authoritative: 36 h used of a 30 h allowance must read as exhausted."""
    ep = quota_endpoint(FakeQuota())
    usage = await ep.usage()
    assert usage["hours_total"] == 30.0
    assert usage["hours_used"] == 36.0
    assert usage["hours_remaining"] == 0.0
    assert usage["percent_used"] == 100.0
    assert usage["quota_exhausted"] is True
    assert "Kaggle" in usage["quota_source"]
    assert usage["quota_refresh_at"] == "2026-12-05T00:00:00Z"


async def test_tpu_hours_are_reported_separately_from_gpu():
    """The whole point of TPU-first: GPU can be spent while TPU is untouched."""
    ep = quota_endpoint(FakeQuota())
    usage = await ep.usage()
    assert usage["quota_exhausted"] is True, "GPU is spent"
    assert usage["tpu"]["exhausted"] is False, "TPU is not"
    assert usage["tpu"]["remaining_hours"] == 20.0
    assert usage["tpu"]["total_hours"] == 20.0


async def test_quota_calls_the_documented_rpc_with_a_bearer_token():
    fake = FakeQuota()
    ep = quota_endpoint(fake)
    await ep.quota_official()
    url, kw = fake.last
    assert url == mod.KAGGLE_QUOTA_URL
    assert kw["headers"]["Authorization"] == "Bearer KGAT_x"


async def test_quota_is_cached_so_the_api_is_not_hammered():
    fake = FakeQuota()
    ep = quota_endpoint(fake)
    await ep.usage()
    await ep.usage()
    assert fake.calls == 1


async def test_an_unreadable_quota_is_reported_as_unavailable_not_invented():
    ep = quota_endpoint(FakeQuota(status=401))
    usage = await ep.usage()
    assert usage["tpu"] is None
    assert "unreadable" in usage["usage_source"] or "measured" in usage["usage_source"]
