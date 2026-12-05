"""Connected Google Colab accounts and the official CLI's interactive OAuth flow.

The Colab CLI authorises with a copy/paste OAuth code rather than a localhost
callback, which makes it usable from a headless host. This module keeps that
flow in one place: start ``colab sessions``, read the URL it prints, accept the
code from the browser, and persist the resulting refresh token per account.

Each account gets its own HOME so the CLI's keyring and session files cannot
collide. The token is stored in the application's durable settings and is never
returned to the browser.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import sys
import time
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

log = logging.getLogger("blackthorn.colab")

SETTING = "colab_accounts"
URL_RE = re.compile(r"https://accounts\.google\.com/o/oauth2/auth\?[^\s]+")
KEYRING_SERVICE = "google-colab-cli"
KEYRING_USER = "oauth_token"
SERVE_SCRIPT = Path(__file__).with_name("scripts") / "colab_serve.py"


class ColabError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


class _Flow:
    """One running ``colab`` process waiting for the user's authorization code."""

    def __init__(self, proc: asyncio.subprocess.Process):
        self.proc = proc
        self.buffer = bytearray()
        self.url = asyncio.Event()
        self.url_text = ""
        self.task: Optional[asyncio.Task] = None

    async def read(self) -> None:
        assert self.proc.stdout is not None
        while True:
            chunk = await self.proc.stdout.read(4096)
            if not chunk:
                return
            self.buffer.extend(chunk)
            match = URL_RE.search(self.buffer.decode("utf-8", "replace"))
            if match and not self.url.is_set():
                self.url_text = match.group(0)
                self.url.set()

    def output(self) -> str:
        return self.buffer.decode("utf-8", "replace")[-6000:]

    async def close(self) -> None:
        if self.task is not None:
            self.task.cancel()
            try:
                await self.task
            except (asyncio.CancelledError, Exception):
                pass
        if self.proc.returncode is None:
            try:
                self.proc.kill()
            except ProcessLookupError:
                pass
            try:
                await self.proc.wait()
            except Exception:  # noqa: BLE001
                pass


class ColabAccounts:
    """Account list + in-flight OAuth flows. One instance per application process."""

    def __init__(self, store: Any, root: Optional[Path] = None):
        self.store = store
        self.root = Path(root or os.environ.get("BLACKTHORN_COLAB_HOME") or "/tmp/blackthorn-colab")
        self._lock = asyncio.Lock()
        self._flows: Dict[str, _Flow] = {}
        self._accounts: Optional[List[Dict[str, Any]]] = None

    # ------------------------------------------------------------------ storage
    async def _load(self) -> List[Dict[str, Any]]:
        if self._accounts is not None:
            return self._accounts
        try:
            raw = await self.store.get_setting(SETTING)
            data = json.loads(raw) if raw else []
            self._accounts = [row for row in data if isinstance(row, dict) and row.get("id")]
        except Exception as exc:  # noqa: BLE001 - a corrupt setting must not break the panel
            log.warning("colab accounts unreadable: %s", exc)
            self._accounts = []
        return self._accounts

    async def _save(self) -> None:
        await self.store.set_setting(SETTING, json.dumps(self._accounts or [], separators=(",", ":")))

    @staticmethod
    def _public(row: Dict[str, Any]) -> Dict[str, Any]:
        return {k: v for k, v in row.items() if k != "token"}

    async def list(self) -> List[Dict[str, Any]]:
        rows = await self._load()
        return [self._public(row) for row in rows]

    async def hydrate(self) -> None:
        """Load persisted accounts before the first model-catalogue read.

        ``live_endpoints`` is a synchronous property because the route resolver is synchronous.
        Without this call a freshly started process has an empty in-memory account list, so a
        perfectly healthy Colab endpoint looks unconfigured until someone opens the Colab panel.
        A saved endpoint that no longer answers is marked unavailable instead of being advertised.
        """
        rows = await self._load()
        for row in rows:
            runtime = row.get("runtime") or {}
            url = str(runtime.get("base_url") or "").rstrip("/")
            if row.get("active") and runtime.get("state") == "serving" and url:
                if not await self._endpoint_alive(url):
                    runtime.update({"state": "error", "detail": "the saved Colab endpoint did not answer"})
                    row["active"] = False
                    log.warning("Colab endpoint for %s did not answer at startup", row.get("id"))
        await self._save()

    @staticmethod
    async def _endpoint_alive(url: str, timeout: float = 8.0) -> bool:
        def probe() -> bool:
            try:
                with urllib.request.urlopen(f"{url}/v1/models", timeout=timeout) as response:
                    return response.status == 200
            except Exception:
                return False
        return await asyncio.to_thread(probe)

    # ------------------------------------------------------------------ CLI plumbing
    @staticmethod
    def _binary() -> Optional[str]:
        found = shutil.which("colab")
        if found:
            return found
        candidate = Path.home() / ".local" / "bin" / "colab"
        return str(candidate) if candidate.exists() else None

    def _home(self, account_id: str) -> Path:
        return self.root / account_id

    @staticmethod
    def _env(home: Path) -> Dict[str, str]:
        env = os.environ.copy()
        env.update({
            "HOME": str(home),
            "XDG_CONFIG_HOME": str(home / ".config"),
            "XDG_DATA_HOME": str(home / ".local" / "share"),
            "PYTHON_KEYRING_BACKEND": "keyrings.alt.file.PlaintextKeyring",
            "PYTHONUNBUFFERED": "1",
            "NO_COLOR": "1",
            "TERM": "dumb",
            "COLUMNS": "4096",
        })
        # Changing HOME moves the user-site path, so carry the interpreter's
        # package locations into the child explicitly.
        paths = [p for p in sys.path if p]
        inherited = env.get("PYTHONPATH", "")
        if inherited:
            paths.append(inherited)
        env["PYTHONPATH"] = os.pathsep.join(dict.fromkeys(paths))
        return env

    async def _keyring(self, home: Path, *, token: Optional[str] = None) -> str:
        if token is None:
            script = ("import keyring; print(keyring.get_password(%r, %r) or '')"
                      % (KEYRING_SERVICE, KEYRING_USER))
            stdin = None
        else:
            script = ("import keyring,sys; keyring.set_password(%r, %r, sys.stdin.read())"
                      % (KEYRING_SERVICE, KEYRING_USER))
            stdin = token.encode()
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-c", script, stdin=asyncio.subprocess.PIPE if stdin is not None else None,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, env=self._env(home))
        out, err = await proc.communicate(stdin)
        if proc.returncode != 0:
            raise ColabError("keyring_failed", err.decode("utf-8", "replace").strip()[-300:] or "keyring helper failed")
        return out.decode("utf-8", "replace").strip()

    async def _email(self, token_json: str) -> str:
        try:
            token = json.loads(token_json)
            access = token.get("token") or ""
            if not access:
                return ""
            req = urllib.request.Request(
                "https://openidconnect.googleapis.com/v1/userinfo",
                headers={"Authorization": f"Bearer {access}", "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=15) as resp:  # noqa: S310 - fixed Google URL
                data = json.loads(resp.read().decode())
            return str(data.get("email") or "")
        except Exception as exc:  # noqa: BLE001 - the email is a label, not authorization
            log.debug("colab userinfo unavailable: %s", type(exc).__name__)
            return ""

    # ------------------------------------------------------------------ runtime control
    async def _row(self, account_id: str) -> Dict[str, Any]:
        for row in await self._load():
            if row.get("id") == account_id:
                return row
        raise ColabError("account_not_found", "That Colab account is no longer connected.")

    async def _ensure(self, row: Dict[str, Any]) -> Path:
        token = str(row.get("token") or "")
        if not token:
            raise ColabError("not_authorized", "This Colab account has no saved OAuth token; connect it again.")
        home = self._home(row["id"])
        home.mkdir(parents=True, exist_ok=True)
        await self._keyring(home, token=token)
        return home

    async def _run(self, account_id: str, args: List[str], *, timeout: float = 180.0,
                   extra_env: Optional[Dict[str, str]] = None) -> tuple[int, str]:
        binary = self._binary()
        if not binary:
            raise ColabError("colab_cli_missing", "The official Colab CLI is not installed on this host.")
        row = await self._row(account_id)
        home = await self._ensure(row)
        env = self._env(home)
        if extra_env:
            env.update(extra_env)
        try:
            proc = await asyncio.create_subprocess_exec(
                binary, *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
                env=env)
        except OSError as exc:
            raise ColabError("colab_launch_failed", str(exc)) from exc
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except asyncio.TimeoutError as exc:
            proc.kill()
            await proc.wait()
            raise ColabError("colab_timeout", f"The Colab CLI did not finish within {int(timeout)}s.") from exc
        text = out.decode("utf-8", "replace")
        return int(proc.returncode or 0), text

    async def _session_name(self, account_id: str) -> str:
        """The CLI ignores ``-s`` when it creates a runtime, so read the name it actually chose."""
        code, text = await self._run(account_id, ["sessions"], timeout=60)
        if code != 0:
            return ""
        for line in text.splitlines():
            match = re.search(r"^\[([^\]]+)\]\s+([^\s|]+)", line.strip())
            if match:
                # The bracketed value is the session id accepted by ``exec``; the long value is
                # the runtime name and is not a valid ``-s`` argument.
                return match.group(1) if match.group(1) != "?" else match.group(2)
        return ""

    async def activate(self, account_id: str, gpu: str = "T4") -> Dict[str, Any]:
        """Start a GPU runtime for one account, keeping only one active runtime."""
        async with self._lock:
            row = await self._row(account_id)
            rows = await self._load()
            for other in rows:
                if other.get("id") != account_id and other.get("active"):
                    session = str((other.get("runtime") or {}).get("session") or "")
                    if session:
                        try:
                            await self._run(other["id"], ["stop", "-s", session], timeout=90)
                        except ColabError:
                            pass
                    other["active"] = False
                    other.setdefault("runtime", {})["state"] = "not_started"
            session = f"blackthorn-{account_id}"
            runtime = row.setdefault("runtime", {})
            runtime.update({"state": "starting", "gpu": gpu, "session": session,
                            "base_url": "", "detail": "requesting runtime"})
            await self._save()
        code, text = await self._run(account_id, ["new", "--gpu", gpu, "-s", session], timeout=600)
        if code != 0:
            runtime.update({"state": "error", "detail": text.strip()[-1200:]})
            await self._save()
            raise ColabError("colab_activate_failed", text.strip()[-1200:] or "The Colab runtime could not be created.")
        actual = await self._session_name(account_id)
        if not actual:
            runtime.update({"state": "error", "detail": "the runtime was created but its session name could not be read"})
            await self._save()
            raise ColabError("colab_session_unknown", "The Colab runtime started but its session name is unknown.")
        session = actual
        runtime.update({"state": "running", "gpu": gpu, "session": session, "detail": "runtime ready"})
        row["active"] = True
        await self._save()
        return self._public(row)

    async def stop(self, account_id: str) -> Dict[str, Any]:
        row = await self._row(account_id)
        session = str((row.get("runtime") or {}).get("session") or f"blackthorn-{account_id}")
        try:
            await self._run(account_id, ["stop", "-s", session], timeout=120)
        except ColabError:
            pass
        row.setdefault("runtime", {}).update({"state": "not_started", "base_url": "",
                                              "detail": "stopped by the operator"})
        row["active"] = False
        await self._save()
        return self._public(row)

    async def serve(self, account_id: str, hf_token: str = "") -> Dict[str, Any]:
        """Start the model server in the background; progress is visible through ``summary``."""
        row = await self._row(account_id)
        runtime = row.setdefault("runtime", {})
        if runtime.get("state") == "serving" and runtime.get("base_url"):
            if await self._endpoint_alive(str(runtime["base_url"])):
                return self._public(row)
            runtime.update({"state": "not_started", "base_url": "",
                            "detail": "the saved endpoint stopped answering; restarting the model"})
            await self._save()
        if runtime.get("state") == "starting_model":
            return self._public(row)
        token = (hf_token or os.environ.get("HF_TOKEN") or os.environ.get("HUGGINGFACE_API_KEY")
                 or os.environ.get("HF_API_KEY") or "").strip()
        if not token:
            raise ColabError("hf_token_missing", "Set HF_TOKEN on the server before starting the Colab model.")
        session = str(runtime.get("session") or "").strip() or await self._session_name(account_id)
        if not session:
            raise ColabError("colab_session_unknown", "Start the Colab GPU runtime before starting the model.")
        runtime.update({"state": "starting_model", "session": session,
                        "detail": "downloading model and starting llama.cpp"})
        row["active"] = True
        await self._save()
        asyncio.create_task(self._serve_task(account_id, token, session))
        return self._public(row)

    async def _serve_task(self, account_id: str, hf_token: str, session: str) -> None:
        try:
            code, text = await self._run(
                account_id, ["exec", "-s", session, "-f", str(SERVE_SCRIPT), "--timeout", "1800",
                             "--env", f"HF_TOKEN={hf_token}"], timeout=2400)
            if "not found" in text.lower() and "session" in text.lower():
                # The Colab CLI keeps its session map under HOME, which a redeploy can lose while
                # the runtime itself is still alive. Recreate the mapping, then run the script.
                row = await self._row(account_id)
                gpu = str((row.get("runtime") or {}).get("gpu") or "T4")
                row = await self.activate(account_id, gpu if gpu.startswith("T4") else "T4")
                session = str((row.get("runtime") or {}).get("session") or session)
                code, text = await self._run(
                    account_id, ["exec", "-s", session, "-f", str(SERVE_SCRIPT), "--timeout", "1800",
                                 "--env", f"HF_TOKEN={hf_token}"], timeout=2400)
            match = re.search(r"BLACKTHORN_URL=(https://\S+)", text)
            if not match:
                raise ColabError("serve_failed", text.strip()[-1600:] or "The Colab model did not publish a URL.")
            url = match.group(1).strip()
            status = re.search(r"BLACKTHORN_STATUS=(\{.*\})", text)
            gpu = ""
            if status:
                try:
                    gpu = str(json.loads(status.group(1)).get("gpu") or "")
                except ValueError:
                    pass
            row = await self._row(account_id)
            detail = "llama.cpp on Colab; OpenAI-compatible endpoint"
            log_tail = []
            if status:
                try:
                    parsed = json.loads(status.group(1))
                    offload = [str(x) for x in (parsed.get("offload") or []) if x]
                    log_tail = [str(x) for x in (parsed.get("log_tail") or [])][-20:]
                    if offload:
                        detail += " · " + " | ".join(offload[-2:])
                    else:
                        detail += " · no GPU offload reported"
                except ValueError:
                    pass
            row.setdefault("runtime", {}).update({
                "state": "serving", "base_url": url, "gpu": gpu,
                "model": "orcarouter/Qwen3.8-27B-Uncensored",
                "detail": detail[:1200], "log_tail": log_tail,
            })
            row["active"] = True
            await self._save()
            log.info("Colab model serving for %s at %s", account_id, url)
        except Exception as exc:  # noqa: BLE001 - surface the reason in the panel
            try:
                row = await self._row(account_id)
                row.setdefault("runtime", {}).update({
                    "state": "error", "detail": f"{type(exc).__name__}: {str(exc)[-1200:]}",
                })
                await self._save()
            except Exception:  # noqa: BLE001
                pass
            log.warning("Colab model start failed for %s: %s", account_id, exc)

    async def register(self, account_id: str, url: str, model: str = "") -> Dict[str, Any]:
        """Register an already-running OpenAI-compatible endpoint (used by recovery/manual paths)."""
        clean = url.strip().rstrip("/")
        if not clean.startswith("https://"):
            raise ColabError("bad_url", "The Colab endpoint must be an https URL.")
        row = await self._row(account_id)
        row.setdefault("runtime", {}).update({
            "state": "serving", "base_url": clean,
            "model": model.strip() or "orcarouter/Qwen3.8-27B-Uncensored",
            "detail": "endpoint registered manually",
        })
        row["active"] = True
        await self._save()
        return self._public(row)

    @property
    def live_endpoints(self) -> Dict[str, str]:
        out: Dict[str, str] = {}
        for row in self._accounts or []:
            runtime = row.get("runtime") or {}
            if row.get("active") and runtime.get("state") == "serving" and runtime.get("base_url"):
                out[str(runtime.get("model") or "orcarouter/Qwen3.8-27B-Uncensored")] = str(runtime["base_url"])
        return out

    @property
    def colab_live(self) -> bool:
        return bool(self.live_endpoints)

    @property
    def url(self) -> str:
        endpoints = self.live_endpoints
        return next(iter(endpoints.values()), "")

    @property
    def model(self) -> str:
        return next(iter(self.live_endpoints), "")

    @property
    def key(self) -> str:
        return "sk-local"

    async def summary(self) -> Dict[str, Any]:
        rows = await self.list()
        return {"accounts": rows, "connected": sum(1 for r in rows if r.get("status") == "connected"),
                "authorizing": sum(1 for r in rows if r.get("status") == "authorizing"),
                "active": next((r["id"] for r in rows if r.get("active")), None),
                "cli_installed": bool(self._binary())}

    # ------------------------------------------------------------------ OAuth flow
    async def connect(self, label: str = "") -> Dict[str, Any]:
        binary = self._binary()
        if not binary:
            raise ColabError("colab_cli_missing",
                             "The official Colab CLI is not installed on this host. Add google-colab-cli to the build.")
        account_id = uuid.uuid4().hex[:12]
        home = self._home(account_id)
        home.mkdir(parents=True, exist_ok=True)
        try:
            proc = await asyncio.create_subprocess_exec(
                binary, "sessions", stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
                env=self._env(home))
        except OSError as exc:
            raise ColabError("colab_start_failed", f"Could not start the Colab CLI: {exc}") from exc
        flow = _Flow(proc)
        flow.task = asyncio.create_task(flow.read())
        self._flows[account_id] = flow
        try:
            await asyncio.wait_for(flow.url.wait(), timeout=60.0)
        except asyncio.TimeoutError as exc:
            await flow.close()
            self._flows.pop(account_id, None)
            shutil.rmtree(home, ignore_errors=True)
            raise ColabError("oauth_url_timeout",
                             "The Colab CLI did not print an authorization URL. Check that google-colab-cli is installed.") from exc
        row = {
            "id": account_id,
            "label": (label or "").strip() or f"Colab {len(await self._load()) + 1}",
            "email": "",
            "status": "authorizing",
            "connected_at": 0,
            "created_at": int(time.time()),
            "oauth_url": flow.url_text,
            "error": "",
            "token": "",
            "active": False,
            "runtime": {"state": "not_started", "gpu": "", "model": "", "detail": ""},
        }
        async with self._lock:
            rows = await self._load()
            rows.append(row)
            await self._save()
        return self._public(row)

    async def submit_code(self, account_id: str, code: str) -> Dict[str, Any]:
        flow = self._flows.get(account_id)
        if flow is None:
            raise ColabError("oauth_session_missing",
                             "This authorization session has expired. Click Connect Colab again.")
        code = (code or "").strip()
        if not code:
            raise ColabError("code_required", "Paste the authorization code Google showed you.")
        if flow.proc.returncode is not None:
            raise ColabError("oauth_process_exited", "The Colab CLI exited before the code was submitted. Click Connect again.")
        assert flow.proc.stdin is not None
        try:
            flow.proc.stdin.write((code + "\n").encode())
            await flow.proc.stdin.drain()
            await asyncio.wait_for(flow.proc.wait(), timeout=120.0)
        except asyncio.TimeoutError as exc:
            await flow.close()
            self._flows.pop(account_id, None)
            raise ColabError("oauth_timeout", "Google did not confirm the authorization in time. Click Connect again.") from exc
        finally:
            if flow.task is not None:
                try:
                    await asyncio.wait_for(flow.task, timeout=5.0)
                except Exception:  # noqa: BLE001
                    flow.task.cancel()
        rows = await self._load()
        row = next((r for r in rows if r.get("id") == account_id), None)
        if row is None:
            raise ColabError("account_missing", "The account disappeared while authorizing.")
        if flow.proc.returncode != 0:
            row.update({"status": "failed", "error": flow.output().strip()[-500:] or "Google rejected the authorization code."})
            await self._save()
            self._flows.pop(account_id, None)
            raise ColabError("oauth_failed", row["error"])
        home = self._home(account_id)
        try:
            token = await self._keyring(home)
        except ColabError:
            token = ""
        if not token:
            row.update({"status": "failed", "error": "The CLI completed but no OAuth token was saved. Install keyrings.alt on the host."})
            await self._save()
            self._flows.pop(account_id, None)
            raise ColabError("token_missing", row["error"])
        email = await self._email(token)
        row.update({"status": "connected", "token": token, "email": email,
                    "connected_at": int(time.time()), "oauth_url": "", "error": ""})
        await self._save()
        self._flows.pop(account_id, None)
        return self._public(row)

    async def remove(self, account_id: str) -> Dict[str, Any]:
        flow = self._flows.pop(account_id, None)
        if flow is not None:
            await flow.close()
        async with self._lock:
            rows = await self._load()
            kept = [r for r in rows if r.get("id") != account_id]
            if len(kept) == len(rows):
                raise ColabError("account_missing", "That Colab account is not connected.")
            self._accounts = kept
            await self._save()
        shutil.rmtree(self._home(account_id), ignore_errors=True)
        return {"ok": True, "removed": account_id}

    async def summary(self) -> Dict[str, Any]:
        rows = await self._load()
        return {
            "accounts": [self._public(r) for r in rows],
            "connected": sum(1 for r in rows if r.get("status") == "connected"),
            "authorizing": sum(1 for r in rows if r.get("status") == "authorizing"),
            "active": next((r.get("id") for r in rows if r.get("active")), None),
            "cli_installed": bool(self._binary()),
        }

    async def shutdown(self) -> None:
        for flow in list(self._flows.values()):
            await flow.close()
        self._flows.clear()
