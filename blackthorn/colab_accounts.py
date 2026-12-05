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
