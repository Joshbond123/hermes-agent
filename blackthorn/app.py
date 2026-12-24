"""Application factory: ``uvicorn blackthorn.app:create_app --factory``."""

from __future__ import annotations

import asyncio
import logging
import os
import re
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Optional

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from starlette.datastructures import MutableHeaders

from . import __version__
from .auth import AuthMiddleware, router as auth_router
from .api import Services, router
from .config import Settings, get_settings
from .llm import new_http_client
from .route import RouteResolver
from .runs import RunManager
from .sql import D1Executor, SqliteExecutor, TursoExecutor
from .store import ChatStore
from .tools import default_registry
from .tools.web import TavilyKeys

log = logging.getLogger("blackthorn")
STATIC_DIR = Path(__file__).resolve().parent / "static"
HASHED = re.compile(r"-[A-Za-z0-9_-]{8,}\.[a-z0-9]+$")

CSP = ("default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
       "font-src 'self' data:; connect-src 'self'; object-src 'none'; base-uri 'self'; frame-ancestors 'none'; form-action 'self'")


def _kaggle_fallbacks(env: Any) -> list:
    """A spare Kaggle account, used only when the primary key is refused (keys get rotated)."""
    out = []
    for suffix in ("", "_2", "_BACKUP"):
        user = (env.get(f"KAGGLE_USERNAME{suffix}") or "").strip()
        key = (env.get(f"KAGGLE_KEY{suffix}") or "").strip()
        primary = (env.get("KAGGLE_USERNAME") or "").strip()
        if user and key and user != primary:
            out.append((user, key))
    return out


def build_services(settings: Settings, *, executor: Any = None, http: Any = None, static_dir: Optional[Path] = None) -> Services:
    backend = settings.resolved_store()
    if executor is None:
        if backend == "d1":
            executor = D1Executor(os.environ.get("CLOUDFLARE_ACCOUNT_ID", ""), os.environ.get("CLOUDFLARE_D1_DATABASE_ID", ""),
                                  os.environ.get("CLOUDFLARE_API_TOKEN", ""))
        elif backend == "turso":
            executor = TursoExecutor(settings.database_url, settings.database_token)
        else:
            executor = SqliteExecutor(settings.sqlite_path)
    store = ChatStore(executor, source=settings.session_source, backend=backend)
    http = http or new_http_client()
    resolver = RouteResolver(store)
    runs = RunManager(ttl=settings.run_ttl_s, max_active=settings.max_active_runs)
    # ---------------------------------------------------------------- the computer
    # An OpenHands sandbox is the agent's computer: a full Linux machine with a terminal, a
    # filesystem, Python and a browser tool, reached through its own agent server. It is paused
    # after three hours of genuine inactivity and resumed on the next task; its disk keeps the
    # workspace, the installed software and the privacy layer's keys and binaries.
    from .computer_tools import ToolsProvisioner
    from .openhands_computer import CheckpointStore, OpenHandsComputer, SandboxAPI, UnconfiguredComputer
    from .privacy import DEFAULT_MODE, PrivacyManager

    def _env(*names: str) -> str:
        """First non-empty spelling wins; Proton's config files use the short names."""
        for name in names:
            value = (os.environ.get(name) or "").strip()
            if value:
                return value
        return ""

    oh_key = _env("OPENHANDS_API_KEY")
    privacy = PrivacyManager(
        store=store,
        # Tor is the exit for everything by default (vpn+tor: a Tor circuit carried over the Proton
        # tunnel). A site that refuses Tor exits is the one reason to choose plain "vpn"; that is a
        # single environment variable away, and the layer keeps failing closed either way.
        mode=(os.environ.get("BLACKTHORN_PRIVACY_MODE") or DEFAULT_MODE).strip(),
        kill_switch=(os.environ.get("BLACKTHORN_PRIVACY_KILL_SWITCH") or "1").strip() not in ("0", "false", "no"),
        proton_private_key=_env("PROTON_WG_PRIVATE_KEY", "PROTON_PRIVATE_KEY"),
        proton_peer_public_key=_env("PROTON_WG_PEER_PUBLIC_KEY", "PROTON_PEER_PUBLIC_KEY"),
        proton_endpoint=_env("PROTON_WG_ENDPOINT", "PROTON_ENDPOINT"),
        proton_address=_env("PROTON_WG_ADDRESS", "PROTON_ADDRESS") or "10.2.0.2/32",
        proton_dns=_env("PROTON_WG_DNS", "PROTON_DNS") or "10.2.0.1",
        exclude_nodes=(os.environ.get("BLACKTHORN_PRIVACY_EXCLUDE_NODES") or "{us}").strip(),
        # Optional: "host:port" (SOCKS5) or "http://host:port", comma separated. The last hop the
        # owner wants, tried before anything from a public list.
        exit_proxies=(os.environ.get("BLACKTHORN_EXIT_PROXIES") or "").strip(),
        verify_ttl=int(float(os.environ.get("BLACKTHORN_PRIVACY_VERIFY_TTL_SECONDS") or 600)))
    checkpoint = None
    drive_token = (os.environ.get("COMPUTER_DRIVE_GITHUB_PAT") or "").strip()
    # The deployment sets COMPUTER_DRIVE_GITHUB_REPO; this read only COMPUTER_DRIVE_REPO, so the
    # checkpoint was silently off in production and nothing on the computer survived a replacement.
    drive_repo = (os.environ.get("COMPUTER_DRIVE_REPO") or os.environ.get("COMPUTER_DRIVE_GITHUB_REPO")
                  or "jadeniran21/Computer-drive").strip()
    browser_bundle = None
    if drive_token and drive_repo:
        try:
            from .computer_drive import GitHubComputerDrive
            checkpoint = CheckpointStore(GitHubComputerDrive(drive_repo, drive_token))
            # A refused drive must be visible, not silently empty: verify it once in the background.
            try:
                asyncio.get_running_loop().create_task(checkpoint.verify())
            except RuntimeError:      # built outside a loop (tests): the first save reports instead
                pass
            from .browser_bundle import BrowserBundle
            browser_bundle = BrowserBundle(GitHubComputerDrive(drive_repo, drive_token),
                                           workspace=(os.environ.get("BLACKTHORN_WORKSPACE") or "/workspace").strip())
            log.info("computer drive: %s (workspace checkpoints + stored browser)", drive_repo)
        except Exception as exc:  # noqa: BLE001 - checkpoints are durability, not a startup requirement
            log.warning("checkpoint drive unavailable: %s", type(exc).__name__)
    if oh_key:
        tools = ToolsProvisioner((os.environ.get("BLACKTHORN_WORKSPACE") or "/workspace").strip())
        computer = OpenHandsComputer(
            http, SandboxAPI(http, oh_key, (os.environ.get("OPENHANDS_BASE_URL") or "https://app.all-hands.dev").strip()),
            store=store,
            workspace=(os.environ.get("BLACKTHORN_WORKSPACE") or "/workspace").strip(),
            idle_stop_s=int(float(os.environ.get("BLACKTHORN_IDLE_STOP_SECONDS") or 3 * 60 * 60)),
            busy=lambda: bool(runs.active_count() if hasattr(runs, "active_count") else False),
            sandbox_id=(os.environ.get("OPENHANDS_SANDBOX_ID") or "").strip(),
            checkpoint=checkpoint, privacy=privacy, tools=tools, browser_bundle=browser_bundle)
        power = computer
        log.info("computer: OpenHands sandbox (idle stop %ss)", computer.idle_stop_s)
    else:
        computer = UnconfiguredComputer()
        power = None
        log.warning("computer: no OPENHANDS_API_KEY configured; computer tools will report it unavailable")

    # Skills + tools live in the GitHub drive and are restored onto every computer, so a replaced
    # sandbox never loses its capability catalog.
    capabilities = None
    try:
        from .capabilities import from_env as _capabilities_from_env
        capabilities = _capabilities_from_env(http, store)
    except Exception as exc:  # noqa: BLE001 - discovery must not stop the app
        log.error("capability catalog unavailable: %s", type(exc).__name__)
    if capabilities is not None and hasattr(computer, "capabilities"):
        computer.capabilities = capabilities
    # The malware lab is a separate, on-demand microVM with its OWN provider account.
    # It is constructed here but creates nothing until the agent asks for it.
    lab = None
    try:
        from .keys_role import lab_key as _lab_key
        _dedicated = _lab_key(os.environ)
    except Exception:  # noqa: BLE001
        _dedicated = ""
    if _dedicated:
        from .malware_lab import from_env as _lab_from_env
        try:
            lab = _lab_from_env(http, store, _dedicated, capabilities=capabilities)
        except Exception as exc:  # noqa: BLE001 - a bad lab config must not stop the app
            log.error("malware lab unavailable: %s", type(exc).__name__)
            lab = None
    # ---------------------------------------------------------------- the Kaggle GPU
    # The model Blackthorn serves itself: llama.cpp on a Kaggle T4, reached over its own endpoint.
    # The endpoint is discovered from the kernel source, probed, and re-run when it stops answering.
    from .kaggle_endpoint import KaggleDirectEndpoint

    kaggle = KaggleDirectEndpoint(
        http, store=store,
        url=(os.environ.get("KAGGLE_MODEL_URL") or "").strip(),
        key=(os.environ.get("KAGGLE_MODEL_KEY") or "").strip(),
        model=(os.environ.get("KAGGLE_MODEL_ID") or "").strip(),
        label=(os.environ.get("KAGGLE_MODEL_LABEL") or "").strip() or "Qwen3.8 27B (Kaggle GPU)",
        username=(os.environ.get("KAGGLE_USERNAME") or "").strip(),
        kaggle_key=(os.environ.get("KAGGLE_KEY") or "").strip(),
        kernel=(os.environ.get("KAGGLE_KERNEL") or "black797/vexa-direct-gpu-endpoint").strip(),
        runs=runs)
    # A spare Kaggle account: same model, separate quota. It is started only when the primary
    # cannot serve, and stopped again once the primary answers.
    backup_user = next((v.strip() for v in (os.environ.get("KAGGLE_USERNAME_BACKUP"),
                                            os.environ.get("KAGGLE_USERNAME_2")) if (v or "").strip()), "")
    backup_key = next((v.strip() for v in (os.environ.get("KAGGLE_KEY_BACKUP"),
                                           os.environ.get("KAGGLE_KEY_2")) if (v or "").strip()), "")
    backup = None
    if backup_user and backup_key:
        backup = KaggleDirectEndpoint(
            http, store=store,
            url=(os.environ.get("KAGGLE_MODEL_URL_BACKUP") or "").strip(),
            key=(os.environ.get("KAGGLE_MODEL_KEY_BACKUP") or "").strip(),
            model=(os.environ.get("KAGGLE_MODEL_ID") or "").strip(),
            label="Qwen3.8 27B (Kaggle backup GPU)",
            username=backup_user, kaggle_key=backup_key,
            kernel=(os.environ.get("KAGGLE_KERNEL_BACKUP") or "youmu6/vexa-direct-gpu-endpoint").strip(),
            runs=runs, slot="backup")
    from .health import HealthDashboard
    _dashboard = None
    from .gpu_pool import GpuPool
    pool = GpuPool(kaggle, backup)
    from .colab_accounts import ColabAccounts
    colab = ColabAccounts(store)
    pool.colab = colab
    # Cloudflare WARP is measured on the machine, never assumed: the layer answers with evidence.
    if power is not None:
        from .warp import WarpLayer
        power.warp = WarpLayer()
    # The catalogue resolves the hosted model against the endpoint's live address and health.
    resolver._live = pool
    return Services(settings=settings, store=store, resolver=resolver, registry=default_registry(), http=http,
                    tavily=TavilyKeys(store), computer=computer, runs=runs,
                    power=power, static_dir=static_dir or STATIC_DIR,
                    lab=lab, capabilities=capabilities, gpu=pool, colab=colab,
                    dashboard=None)



def _bind_dashboard(app: Any) -> None:
    """The dashboard needs the finished Services object, so it is bound right after construction."""
    from .health import HealthDashboard
    services = getattr(app.state, "services", None)
    if services is not None and getattr(services, "dashboard", None) is None:
        services.dashboard = HealthDashboard(services)


class SecurityHeadersMiddleware:
    """Adds the security headers without buffering or wrapping the response body."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        path = scope.get("path", "") or ""

        async def send_with_headers(message: Any) -> None:
            if message.get("type") == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers.setdefault("X-Content-Type-Options", "nosniff")
                headers.setdefault("Referrer-Policy", "same-origin")
                headers.setdefault("X-Frame-Options", "DENY")
                if not path.startswith("/api/"):
                    headers.setdefault("Content-Security-Policy", CSP)
                else:
                    headers.setdefault("Cache-Control", "no-store")
            await send(message)

        await self.app(scope, receive, send_with_headers)


def create_app(settings: Optional[Settings] = None, *, services: Optional[Services] = None) -> FastAPI:
    settings = settings or get_settings()
    bt = services or build_services(settings)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        # Scheduled before anything that can fail. A run is a task inside this process, so a deploy
        # or a crash ends it mid-task; the conversation, the plan and every tool result are already
        # stored, so the task is continued instead of being left as an "interrupted" row the owner
        # has to notice. Measured live: hung off the storage block below, it never ran at all when
        # that block raised - the task then waited for ever.
        from .resume import resume_after_restart
        resume_task = asyncio.create_task(resume_after_restart(bt))
        try:
            await bt.store.ensure_schema()
            swept = await bt.store.sweep_interrupted()
            if swept:
                log.warning("marked %s unfinished response(s) from a previous process as interrupted", swept)
        except Exception as exc:  # the UI reports storage trouble per request; the process must still come up
            log.error("storage not ready at startup: %s", exc)
        if bt.colab is not None:
            # The route resolver reads Colab's live endpoint synchronously. Load it before the
            # first model-catalogue request so a persisted serving runtime is never reported as
            # "no endpoint URL is configured" after a deploy or process restart.
            try:
                await bt.colab.hydrate()
            except Exception as exc:  # noqa: BLE001 - a bad saved row must not stop the app
                log.warning("Colab endpoint hydration failed: %s", type(exc).__name__)
        from .version import check_manifest
        integrity = check_manifest()
        if integrity.get("drift"):
            log.error("INTEGRITY: deployed files differ from the committed manifest: %s", integrity["drift"])
        from .version import overlay_status
        if overlay_status().get("active"):
            log.error("INTEGRITY: a code overlay was extracted over the checkout at build time; running code may differ from Git")
        gpu_task = None
        if bt.gpu is not None:
            async def _kaggle_health_loop() -> None:
                """Keep the served model's health current, and recover it when it stops answering.

                The probe result is what the model picker shows, so it must be refreshed even when
                nobody is chatting; and a dead endpoint is re-run on the GPU rather than silently
                failing every request. Nothing here can stop a sandbox or a kernel that is working.
                """
                while True:
                    try:
                        await bt.gpu.ensure()
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:  # noqa: BLE001 - the loop must outlive any failure
                        log.warning("kaggle health check failed: %s", type(exc).__name__)
                    try:
                        # The GPU is billed by the second: stop it after the idle window, but never
                        # while a task is running (check_idle refuses to stop a busy GPU).
                        await bt.gpu.check_idle()
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:  # noqa: BLE001
                        log.warning("kaggle idle check failed: %s", type(exc).__name__)
                    await asyncio.sleep(60)

            gpu_task = asyncio.create_task(_kaggle_health_loop())
        power_task = None
        tools_task = None
        privacy_task = None
        if bt.power is not None:
            async def _computer_power_loop() -> None:
                """Automatic power management: adopt a running sandbox, pause it when genuinely idle.

                ``maybe_stop`` refuses while a run is executing, while a tool call is in flight and
                while the three-hour window has not elapsed, so a task is never cut off mid-command.
                The task starts the computer on demand (any computer tool call does), so this loop
                only ever has to switch it off — and, if a previous process left it running, to
                notice and adopt it.
                """
                interval = 30.0
                try:
                    interval = float(os.environ.get("BLACKTHORN_POWER_INTERVAL_SECONDS") or 30)
                except ValueError:
                    interval = 30.0
                while True:
                    try:
                        # A redeploy forgets which sandbox is ours while OpenHands keeps it running.
                        adopted = await bt.power.adopt()
                        if adopted.get("adopted"):
                            log.info("adopted running sandbox %s", adopted.get("sandbox"))
                        result = await bt.power.maybe_stop()
                        if result.get("stopped"):
                            log.info("sandbox paused automatically (%s idle)", result.get("reason"))
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:  # noqa: BLE001 - the loop must outlive any single failure
                        log.error("computer power check failed: %s", type(exc).__name__)
                    await asyncio.sleep(interval)

            async def _computer_tools_loop() -> None:
                """Keep the security toolset present on a machine that is already running.

                The installer is marker-gated, so a healthy computer costs one shell command per
                interval. This is what makes the toolset permanent inside Blackthorn rather than a
                one-off install: a wiped volume, a replaced sandbox or an upgraded installer is
                repaired on the next pass, whatever model or API key is selected.
                """
                try:
                    interval = float(os.environ.get("BLACKTHORN_TOOLS_INTERVAL_SECONDS") or 600)
                except ValueError:
                    interval = 600.0
                while True:
                    try:
                        state = await bt.power.ensure_tools()
                        if state.get("installed"):
                            log.info("toolset repaired: %s skills", state.get("skills"))
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:  # noqa: BLE001 - the loop must outlive any single failure
                        log.error("toolset check failed: %s", type(exc).__name__)
                    await bt.power.wait_for_tools(interval)

            async def _computer_privacy_loop() -> None:
                """Keep the privacy layer up for the life of the process, whatever the API key.

                The layer runs inside the sandbox, so it dies with a resumed or replaced container
                and with any process that is killed. The in-sandbox watchdog covers a live session;
                this covers what it cannot: a resume, a redeploy, a new key, a crashed daemon.
                """
                try:
                    interval = float(os.environ.get("BLACKTHORN_PRIVACY_INTERVAL_SECONDS") or 45)
                except ValueError:
                    interval = 120.0
                while True:
                    try:
                        # `linked` (not `attached`) so a BLOCKED machine is still watched: that is
                        # exactly the state the watchdog exists to get out of.
                        # A shell is what the repair needs; "linked" was False on a machine that
                        # was attached but had lost its chain, and nothing repaired it.
                        if getattr(bt.power, "_shell", None) is not None:
                            result = await bt.power.privacy_watchdog()
                            if result.get("recovered"):
                                log.info("privacy recovered and re-verified")
                            elif not result.get("ok"):
                                log.warning("privacy gate is closed: %s", result.get("reason"))
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:  # noqa: BLE001 - the loop must outlive any failure
                        log.error("privacy watchdog failed: %s", type(exc).__name__)
                    await asyncio.sleep(interval)

            tools_task = asyncio.create_task(_computer_tools_loop())
            power_task = asyncio.create_task(_computer_power_loop())
            privacy_task = asyncio.create_task(_computer_privacy_loop())
        # Keep the free-tier host awake while a run is working. The run outlives the request that
        # started it, so without this the host spins down 15 minutes into a task nobody is watching.
        from .keepalive import from_env as _keepalive_from_env

        keepalive = _keepalive_from_env(bt.runs)
        bt.keepalive = keepalive
        keepalive_task = None
        if keepalive.public_url:
            keepalive_task = asyncio.create_task(keepalive.run())
            if keepalive.idle_interval:
                log.info("keep-alive: pinging %s every %ss while runs are active and every %ss while idle",
                         keepalive.public_url, int(keepalive.interval), int(keepalive.idle_interval))
            else:
                log.info("keep-alive: pinging %s every %ss while runs are active", keepalive.public_url, int(keepalive.interval))
        else:
            log.warning("keep-alive: no BLACKTHORN_PUBLIC_URL/RENDER_EXTERNAL_URL; a long run can be stopped by the host")
        try:
            yield
        finally:
            for task in (power_task, gpu_task, tools_task, privacy_task, keepalive_task, resume_task):
                if task is None:
                    continue
                task.cancel()
                try:
                    await task
                except __import__("asyncio").CancelledError:
                    pass
        try:
            await bt.keepalive.aclose()
        except Exception:  # noqa: BLE001 - shutdown must not fail on the keep-alive client
            pass
        await bt.runs.shutdown()
        await bt.http.aclose()
        await bt.store.db.aclose()

    app = FastAPI(title="Blackthorn", version=__version__, lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.bt = bt
    app.state.settings = settings
    if getattr(bt, "dashboard", None) is None:
        from .health import HealthDashboard
        bt.dashboard = HealthDashboard(bt)
    app.include_router(router)
    app.include_router(auth_router)

    # Pure ASGI, not @app.middleware("http"): BaseHTTPMiddleware wraps every response in its own
    # stream and does not propagate a client disconnect into a streaming body, which left
    # generators running with nobody reading them. Headers are added on the start message only.
    app.add_middleware(SecurityHeadersMiddleware)
    app.add_middleware(AuthMiddleware)

    def _file(path: Path, *, immutable: bool) -> Response:
        cache = "public, max-age=31536000, immutable" if immutable else "no-cache"
        return FileResponse(path, headers={"Cache-Control": cache})

    @app.api_route("/assets/{name:path}", methods=["GET", "HEAD"])
    async def assets(name: str):
        root = (bt.static_dir / "assets").resolve()
        target = (root / name).resolve()
        if root not in target.parents or not target.is_file():
            return JSONResponse({"detail": {"code": "not_found", "message": "asset not found"}}, status_code=404)
        # Only content-hashed names may be cached forever: a same-name file can then never go stale in a browser.
        return _file(target, immutable=bool(HASHED.search(target.name)))

    @app.api_route("/{full_path:path}", methods=["GET", "HEAD"])
    async def spa(full_path: str):
        if full_path.startswith("api/"):
            return JSONResponse({"detail": {"code": "not_found", "message": "unknown API route"}}, status_code=404)
        root = bt.static_dir.resolve()
        if full_path:
            target = (root / full_path).resolve()
            if root in target.parents and target.is_file():
                return _file(target, immutable=False)
        index = root / "index.html"
        if not index.is_file():
            return JSONResponse({"detail": {"code": "ui_missing", "message": "The web UI build is missing from this deployment."}}, status_code=503)
        return FileResponse(index, headers={"Cache-Control": "no-store"})

    return app
