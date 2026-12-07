"""The keep-alive loop must ping while work is in progress and stay quiet when it is not,
unless idle mode is switched on, in which case it keeps pinging on a slower cadence."""

from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from blackthorn.keepalive import KeepAlive, CloudflareKV  # noqa: E402
from blackthorn.runs import RunManager  # noqa: E402


class FakeResponse:
    def __init__(self, status_code: int = 200):
        self.status_code = status_code


class FakeClient:
    def __init__(self, status_code: int = 200, fail: bool = False):
        self.status_code = status_code
        self.fail = fail
        self.calls: list[str] = []

    async def get(self, url, **kwargs):
        self.calls.append(url)
        if self.fail:
            raise RuntimeError("network down")
        return FakeResponse(self.status_code)


class FakeRuns:
    def __init__(self):
        self.active = 0
        self.last = 0.0

    def active_count(self) -> int:
        return self.active

    def last_activity(self) -> float:
        return self.last


@pytest.mark.asyncio
async def test_idle_sends_no_ping():
    runs, client = FakeRuns(), FakeClient()
    ka = KeepAlive(runs, public_url="https://example.test", client=client)
    state = await ka.step()
    assert state["awake"] is False
    assert client.calls == []


@pytest.mark.asyncio
async def test_active_run_pings_the_public_url():
    runs, client = FakeRuns(), FakeClient()
    runs.active, runs.last = 1, time.time()
    ka = KeepAlive(runs, public_url="https://example.test", client=client)
    state = await ka.step()
    assert state["awake"] is True
    assert client.calls == ["https://example.test/api/health"]
    assert state["pings"] == 1


@pytest.mark.asyncio
async def test_pings_are_spaced_by_the_interval():
    runs, client = FakeRuns(), FakeClient()
    runs.active, runs.last = 1, time.time()
    ka = KeepAlive(runs, public_url="https://example.test", interval=240, client=client)
    await ka.step()
    await ka.step()  # same instant: must not ping again
    assert len(client.calls) == 1


@pytest.mark.asyncio
async def test_recent_finish_keeps_the_host_awake_during_grace():
    runs, client = FakeRuns(), FakeClient()
    runs.active, runs.last = 0, time.time() - 60
    ka = KeepAlive(runs, public_url="https://example.test", grace=900, client=client)
    state = await ka.step()
    assert state["awake"] is True
    assert len(client.calls) == 1


@pytest.mark.asyncio
async def test_activity_older_than_the_grace_window_stops_pinging():
    runs, client = FakeRuns(), FakeClient()
    runs.active, runs.last = 0, time.time() - 1000
    ka = KeepAlive(runs, public_url="https://example.test", grace=900, client=client)
    state = await ka.step()
    assert state["awake"] is False
    assert client.calls == []


@pytest.mark.asyncio
async def test_a_failed_ping_is_recorded_and_retried_sooner():
    runs, client = FakeRuns(), FakeClient(fail=True)
    runs.active, runs.last = 1, time.time()
    ka = KeepAlive(runs, public_url="https://example.test", interval=240, client=client)
    state = await ka.step()
    assert state["failures"] == 1
    assert state["last_error"] == "RuntimeError"
    # the retry deadline was pulled in: the next attempt is due within 30s, not a full interval
    remaining = ka.interval - (time.time() - ka._last_attempt)
    assert 0 < remaining <= 31


@pytest.mark.asyncio
async def test_no_public_url_means_no_ping_but_state_is_reported():
    runs, client = FakeRuns(), FakeClient()
    runs.active, runs.last = 1, time.time()
    ka = KeepAlive(runs, public_url="", client=client)
    state = await ka.step()
    assert client.calls == []
    assert state["awake"] is True


@pytest.mark.asyncio
async def test_publish_is_throttled_and_only_while_awake():
    runs = FakeRuns()
    runs.active, runs.last = 1, time.time()
    published: list[float] = []

    async def publisher(deadline: float) -> None:
        published.append(deadline)

    ka = KeepAlive(runs, public_url="", publisher=publisher, publish_interval=300)
    await ka.step()
    await ka.step()  # within the publish window
    assert len(published) == 1
    runs.active, runs.last = 0, time.time() - 5000
    await ka.step()
    assert len(published) == 1  # idle publishes nothing


@pytest.mark.asyncio
async def test_publish_failure_is_contained():
    runs = FakeRuns()
    runs.active, runs.last = 1, time.time()

    async def publisher(deadline: float) -> None:
        raise RuntimeError("kv down")

    ka = KeepAlive(runs, public_url="", publisher=publisher)
    state = await ka.step()
    assert state["last_error"] == "publish: RuntimeError"


def test_run_manager_reports_last_activity():
    runs = RunManager()
    assert runs.last_activity() == 0.0
    run = runs.create("s1", "a1")
    first = runs.last_activity()
    assert first >= run.created
    before = run.last_emit
    run.emit("token", text="hi")
    assert run.last_emit >= before
    assert runs.last_activity() >= first


@pytest.mark.asyncio
async def test_cloudflare_publisher_writes_the_deadline():
    calls = []

    class Resp:
        status_code = 200
        text = "ok"

    class Client:
        async def put(self, url, content=None, headers=None):
            calls.append((url, content, headers))
            return Resp()

    kv = CloudflareKV("acct", "ns", "tok", client=Client())
    await kv(12345.0)
    url, content, headers = calls[0]
    assert url.endswith("/accounts/acct/storage/kv/namespaces/ns/values/keepalive")
    assert b"12345.0" in content
    assert headers["Authorization"] == "Bearer tok"


def test_from_env_uses_the_public_url_and_wires_the_publisher(monkeypatch):
    from blackthorn.keepalive import from_env

    monkeypatch.setenv("BLACKTHORN_PUBLIC_URL", "https://example.test/")
    monkeypatch.setenv("CLOUDFLARE_ACCOUNT_ID", "acct")
    monkeypatch.setenv("CF_KEEPALIVE_KV_NAMESPACE", "ns")
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN", "tok")
    ka = from_env(FakeRuns())
    assert ka.public_url == "https://example.test"
    assert ka.publisher is not None
    assert ka.interval == 240.0 and ka.grace == 900.0


def test_from_env_without_kv_parts_has_no_publisher(monkeypatch):
    from blackthorn.keepalive import from_env

    monkeypatch.setenv("RENDER_EXTERNAL_URL", "https://example.test")
    monkeypatch.delenv("CF_KEEPALIVE_KV_NAMESPACE", raising=False)
    ka = from_env(FakeRuns())
    assert ka.public_url == "https://example.test"
    assert ka.publisher is None


# ---- idle mode: the site opens at once after a quiet spell ---------------------------------------


@pytest.mark.asyncio
async def test_idle_mode_pings_even_when_nothing_is_running():
    runs, client = FakeRuns(), FakeClient()
    ka = KeepAlive(runs, public_url="https://example.test", idle_interval=600, client=client)
    state = await ka.step()
    assert state["awake"] is False, "idle mode does not pretend a run is active"
    assert state["idle_interval_s"] == 600
    assert client.calls == ["https://example.test/api/health"]


@pytest.mark.asyncio
async def test_idle_mode_pings_on_its_own_slower_cadence():
    runs, client = FakeRuns(), FakeClient()
    ka = KeepAlive(runs, public_url="https://example.test", interval=240, idle_interval=600, client=client)
    await ka.step()
    ka._last_attempt -= 300                                    # half way to the idle deadline
    await ka.step()
    assert len(client.calls) == 1, "the run cadence must not apply while idle"
    ka._last_attempt -= 301                                    # past the idle deadline
    await ka.step()
    assert len(client.calls) == 2


@pytest.mark.asyncio
async def test_idle_mode_runs_at_the_run_cadence_while_a_run_is_active():
    runs, client = FakeRuns(), FakeClient()
    runs.active, runs.last = 1, time.time()
    ka = KeepAlive(runs, public_url="https://example.test", interval=240, idle_interval=600, client=client)
    await ka.step()
    ka._last_attempt -= 250                                    # past the run cadence, inside the idle one
    await ka.step()
    assert len(client.calls) == 2, "an active run keeps the four-minute cadence"


@pytest.mark.asyncio
async def test_idle_mode_failure_is_retried_within_thirty_seconds():
    runs, client = FakeRuns(), FakeClient(fail=True)
    ka = KeepAlive(runs, public_url="https://example.test", idle_interval=600, client=client)
    state = await ka.step()
    assert state["failures"] == 1 and state["last_error"] == "RuntimeError"
    remaining = ka.idle_interval - (time.time() - ka._last_attempt)
    assert 0 < remaining <= 31, "a dropped idle ping is retried soon, not after ten minutes"


@pytest.mark.asyncio
async def test_idle_mode_never_publishes_a_deadline():
    published: list[float] = []

    async def publisher(deadline: float) -> None:
        published.append(deadline)

    runs, client = FakeRuns(), FakeClient()
    ka = KeepAlive(runs, public_url="https://example.test", idle_interval=600, publisher=publisher, client=client)
    state = await ka.step()
    assert len(client.calls) == 1
    assert published == [], "the edge Worker's cron must still only cover active runs"
    assert state["published_until"] == 0.0


def test_from_env_idle_interval_is_opt_in(monkeypatch):
    from blackthorn.keepalive import from_env

    monkeypatch.setenv("RENDER_EXTERNAL_URL", "https://example.test")
    monkeypatch.delenv("BLACKTHORN_KEEPALIVE_IDLE_INTERVAL_SECONDS", raising=False)
    assert from_env(FakeRuns()).idle_interval == 0.0, "by default an idle service is left to spin down"
    monkeypatch.setenv("BLACKTHORN_KEEPALIVE_IDLE_INTERVAL_SECONDS", "600")
    assert from_env(FakeRuns()).idle_interval == 600.0
    monkeypatch.setenv("BLACKTHORN_KEEPALIVE_IDLE_INTERVAL_SECONDS", "not a number")
    assert from_env(FakeRuns()).idle_interval == 0.0
    monkeypatch.setenv("BLACKTHORN_KEEPALIVE_IDLE_INTERVAL_SECONDS", "-5")
    assert from_env(FakeRuns()).idle_interval == 0.0
