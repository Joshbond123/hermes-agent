"""Keep the free-tier host awake while the agent is working.

Render spins a free web service down after 15 minutes without inbound HTTP. A run is detached
from the request that started it, so a closed tab - or a user who was never online - leaves the
agent working with no inbound traffic at all, and the host would stop it mid-task.

This loop sends the service's own public URL a request while, and only while, work is in
progress: an active run, or a run that touched the machine inside the grace window. Idle means
no pings, so free instance hours are not spent on an empty page.

The edge Worker covers the same window from outside. This process publishes the deadline to
Cloudflare KV and the Worker's cron pings only while that deadline is in the future, which keeps
working when this process cannot.

Idle mode (opt-in, BLACKTHORN_KEEPALIVE_IDLE_INTERVAL_SECONDS): with no run active the loop still
pings, on a slower cadence, so the site opens at once for a visitor arriving after a quiet spell
instead of waiting out a cold start. It costs the free instance hours the default saves: a service
kept awake all month uses up to 744 of the plan's 750 hours, so it is only worth it for an account
whose free hours are not shared with other services.
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any, Awaitable, Callable, Dict, Optional

import httpx

# Render's idle window is 15 minutes; a four-minute ping leaves room for one dropped request.
DEFAULT_INTERVAL_S = 240.0
# A finished run keeps the host awake briefly so a follow-up turn does not hit a cold start.
DEFAULT_GRACE_S = 900.0
DEFAULT_TICK_S = 30.0
# KV free tier allows 1000 writes a day; publishing at most every five minutes stays well inside it.
DEFAULT_PUBLISH_S = 300.0
# Idle pings are off unless asked for; ten minutes is well inside Render's fifteen-minute window.
DEFAULT_IDLE_INTERVAL_S = 0.0
RECOMMENDED_IDLE_INTERVAL_S = 600.0


class KeepAlive:
    """Ping our own public URL while runs are active or recently active; in idle mode, while nothing is."""

    def __init__(
        self,
        runs: Any,
        *,
        public_url: str = "",
        interval: float = DEFAULT_INTERVAL_S,
        grace: float = DEFAULT_GRACE_S,
        tick: float = DEFAULT_TICK_S,
        publish_interval: float = DEFAULT_PUBLISH_S,
        idle_interval: float = DEFAULT_IDLE_INTERVAL_S,
        publisher: Optional[Callable[[float], Awaitable[None]]] = None,
        client: Optional[httpx.AsyncClient] = None,
    ):
        self.runs = runs
        self.public_url = (public_url or "").rstrip("/")
        self.interval = max(60.0, float(interval))
        self.grace = max(0.0, float(grace))
        self.tick = max(5.0, float(tick))
        self.idle_interval = max(0.0, float(idle_interval))
        self.publish_interval = max(60.0, float(publish_interval))
        self.publisher = publisher
        self._client = client
        self._owns_client = client is None
        self._last_ping = 0.0
        self._last_attempt = 0.0
        self._pings = 0
        self._failures = 0
        self._last_error = ""
        self._published = 0.0
        self._published_at = 0.0

    # ---- state ---------------------------------------------------------------------------
    def state(self) -> Dict[str, Any]:
        now = time.time()
        active = int(self.runs.active_count())
        last = float(self.runs.last_activity())
        deadline = (last + self.grace) if last else 0.0
        return {
            "active_runs": active,
            "last_activity": last,
            "awake_until": deadline,
            "awake": active > 0 or (deadline > 0 and now < deadline),
            "public_url": self.public_url,
            "interval_s": self.interval,
            "grace_s": self.grace,
            "idle_interval_s": self.idle_interval,
            "pings": self._pings,
            "failures": self._failures,
            "last_ping": self._last_ping,
            "last_error": self._last_error,
            "publisher": self.publisher is not None,
            "published_until": self._published,
            "published_at": self._published_at,
        }

    # ---- one pass ------------------------------------------------------------------------
    async def step(self) -> Dict[str, Any]:
        now = time.time()
        st = self.state()
        if not st["awake"] and not self.idle_interval:
            return st
        # Active or in grace: the run cadence. Otherwise (idle mode only): the slower idle cadence.
        interval = self.interval if st["awake"] else self.idle_interval
        if self.public_url and (now - self._last_attempt) >= interval:
            await self._ping(now, interval)
        if self.publisher is not None:
            if st["awake_until"] > self._published and (now - self._published_at) >= self.publish_interval:
                try:
                    await self.publisher(st["awake_until"])
                    self._published = st["awake_until"]
                    self._published_at = now
                except Exception as exc:  # noqa: BLE001 - the loop must outlive a KV outage
                    self._last_error = f"publish: {type(exc).__name__}"
        return self.state()

    async def _ping(self, now: float, interval: Optional[float] = None) -> None:
        interval = self.interval if interval is None else max(60.0, float(interval))
        self._last_attempt = now
        if self._client is None:
            # trust_env=False: a proxy variable in the host's environment must not turn the ping
            # into a request to somewhere else.
            self._client = httpx.AsyncClient(timeout=15.0, trust_env=False)
        try:
            resp = await self._client.get(self.public_url + "/api/health")
            self._last_ping = time.time()
            if resp.status_code >= 400:
                self._failures += 1
                self._last_error = f"http {resp.status_code}"
            else:
                self._pings += 1
                self._last_error = ""
        except Exception as exc:  # noqa: BLE001 - a failed ping is retried sooner, never fatal
            self._failures += 1
            self._last_error = type(exc).__name__
            # Retry in 30s rather than a full interval: one dropped packet must not cost the
            # 15-minute window.
            self._last_attempt = time.time() - interval + 30.0

    # ---- loop ----------------------------------------------------------------------------
    async def run(self) -> None:
        while True:
            try:
                await self.step()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - never let one bad pass stop the loop
                pass
            await asyncio.sleep(self.tick)

    async def aclose(self) -> None:
        if self._owns_client and self._client is not None:
            await self._client.aclose()
            self._client = None


class CloudflareKV:
    """Publish the keep-alive deadline where the edge Worker's cron can read it.

    The Worker cannot ask this service whether it is busy: that request would itself reset the
    idle timer, so the cron would keep an idle service awake forever. The deadline is written
    here instead, and the cron pings only while it is in the future.
    """

    def __init__(
        self,
        account_id: str,
        namespace_id: str,
        token: str,
        *,
        key: str = "keepalive",
        client: Optional[httpx.AsyncClient] = None,
    ):
        self.account_id = account_id
        self.namespace_id = namespace_id
        self.token = token
        self.key = key
        self._client = client or httpx.AsyncClient(timeout=10.0, trust_env=False)

    @property
    def url(self) -> str:
        return (
            f"https://api.cloudflare.com/client/v4/accounts/{self.account_id}"
            f"/storage/kv/namespaces/{self.namespace_id}/values/{self.key}"
        )

    async def __call__(self, deadline: float) -> None:
        body = json.dumps({"active_until": float(deadline), "updated": time.time(), "source": "render"})
        resp = await self._client.put(
            self.url,
            content=body.encode(),
            headers={"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"},
        )
        if resp.status_code >= 300:
            raise RuntimeError(f"kv publish failed: {resp.status_code} {resp.text[:120]}")

    async def aclose(self) -> None:
        await self._client.aclose()


def from_env(runs: Any) -> KeepAlive:
    """Build from the deployment's environment; the publisher is only wired when all parts exist."""
    import os

    public_url = (os.environ.get("BLACKTHORN_PUBLIC_URL") or os.environ.get("RENDER_EXTERNAL_URL") or "").strip()

    def _f(name: str, default: float) -> float:
        try:
            return float(os.environ.get(name) or default)
        except ValueError:
            return default

    publisher = None
    account = (os.environ.get("CF_ACCOUNT_ID") or os.environ.get("CLOUDFLARE_ACCOUNT_ID") or "").strip()
    namespace = os.environ.get("CF_KEEPALIVE_KV_NAMESPACE", "").strip()
    token = (os.environ.get("CF_KEEPALIVE_TOKEN") or os.environ.get("CLOUDFLARE_API_TOKEN") or "").strip()
    if account and namespace and token:
        publisher = CloudflareKV(account, namespace, token)

    return KeepAlive(
        runs,
        public_url=public_url,
        interval=_f("BLACKTHORN_KEEPALIVE_INTERVAL_SECONDS", DEFAULT_INTERVAL_S),
        grace=_f("BLACKTHORN_KEEPALIVE_GRACE_SECONDS", DEFAULT_GRACE_S),
        tick=_f("BLACKTHORN_KEEPALIVE_TICK_SECONDS", DEFAULT_TICK_S),
        idle_interval=_f("BLACKTHORN_KEEPALIVE_IDLE_INTERVAL_SECONDS", DEFAULT_IDLE_INTERVAL_S),
        publisher=publisher,
    )
