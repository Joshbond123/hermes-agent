"""Single-owner web login. Hashes and signing keys live outside Git; the store keeps reset hashes.

Tokens are HttpOnly, same-site, and signed. Password resets revoke previous cookies
across all workers. This gate protects the API, not the public source of the SPA.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import time
from urllib.parse import urlsplit

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

COOKIE = "bt_owner"
HASH_KEY = "blackthorn_owner_password_hash"
MAX_AGE = 365 * 86400
# Fixed salt so bootstrap tokens stay stable across workers when no store/env hash is set.
_BOOTSTRAP_SALT = bytes.fromhex("626c61636b74686f726e2d626f6f7473747261702d7631")  # "blackthorn-bootstrap-v1"
router = APIRouter()


def hash_password(password: str, salt: bytes | None = None) -> str:
    salt = salt or secrets.token_bytes(24)
    key = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 390000)
    return f"pbkdf2_sha256$390000${salt.hex()}${key.hex()}"


def verify(password: str, stored: str) -> bool:
    try:
        scheme, rounds, salt, expected = stored.split("$")
        if scheme != "pbkdf2_sha256" or int(rounds) < 250000:
            return False
        actual = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), int(rounds))
        return hmac.compare_digest(actual, bytes.fromhex(expected))
    except (ValueError, TypeError):
        return False


def _plain_password() -> str:
    # No source-controlled fallback password. Production must supply a secret.
    return (os.environ.get("BLACKTHORN_ADMIN_PASSWORD") or os.environ.get("BLACKTHORN_BOOTSTRAP_PASSWORD") or "").strip()


def active() -> bool:
    """Fail closed when production does not have a signing key and real password."""
    return bool(os.environ.get("BLACKTHORN_AUTH_SIGNING_KEY") and
                (os.environ.get("BLACKTHORN_AUTH_PASSWORD_HASH") or _plain_password()))


def required(request: Request) -> bool:
    """A login whose password hash lives in a durable store must fail closed when that store is down.

    Every hosted store (Cloudflare D1, Turso) holds the owner's current hash; a fallback to the
    environment's bootstrap password would revive one the owner has already changed. SQLite is a
    local file and does not.
    """
    store = request.app.state.settings.resolved_store()
    return (store not in ("sqlite", "") or os.environ.get("BLACKTHORN_AUTH_REQUIRED") == "1")


def _key() -> bytes:
    value = os.environ.get("BLACKTHORN_AUTH_SIGNING_KEY", "")
    if len(value) < 32:
        raise ValueError("BLACKTHORN_AUTH_SIGNING_KEY must be at least 32 characters")
    return value.encode()


async def _hash(request: Request) -> str:
    # Prefer the store's hash, then env hash, then a deterministic hash of the plain password.
    try:
        from_store = await request.app.state.bt.store.get_setting(HASH_KEY)
        if from_store:
            return from_store
    except Exception:
        # A reset hash may live only in the store. If the store is unavailable, falling back
        # to the old bootstrap hash would re-enable a revoked owner password.
        if required(request):
            raise
    env_hash = os.environ.get("BLACKTHORN_AUTH_PASSWORD_HASH", "")
    if env_hash:
        return env_hash
    # Only an explicitly configured password may be used as a bootstrap credential.
    plain = _plain_password()
    return hash_password(plain, salt=_BOOTSTRAP_SALT) if plain else ""


def _version(stored: str) -> str:
    return hashlib.sha256(stored.encode()).hexdigest()[:24]


def _sign(stored: str) -> str:
    payload = json.dumps({"v": _version(stored), "until": int(time.time()) + MAX_AGE}, separators=(",", ":")).encode()
    data = base64.urlsafe_b64encode(payload).rstrip(b"=").decode()
    signature = hmac.new(_key(), data.encode(), hashlib.sha256).hexdigest()
    return data + "." + signature


def _valid(token: str, stored: str) -> bool:
    try:
        data, signature = token.split(".", 1)
        if not hmac.compare_digest(hmac.new(_key(), data.encode(), hashlib.sha256).hexdigest(), signature):
            return False
        value = json.loads(base64.urlsafe_b64decode(data + "=" * (-len(data) % 4)))
        return value.get("v") == _version(stored) and time.time() < value.get("until", 0)
    except (ValueError, TypeError, KeyError):
        return False


def _same_origin(request: Request) -> bool:
    origin = request.headers.get("origin") or request.headers.get("referer", "")
    if not origin:
        # Allow non-browser clients (curl, health probes) for login only when no Origin is sent.
        return True
    try:
        parsed = urlsplit(origin)
        host = request.headers.get("host", "").lower()
        return bool(parsed.hostname) and parsed.netloc.lower() == host and parsed.scheme in ("http", "https")
    except ValueError:
        return False


def _cookie(response: JSONResponse, token: str, request: Request) -> None:
    response.set_cookie(
        COOKIE,
        token,
        max_age=MAX_AGE,
        httponly=True,
        secure=request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https",
        samesite="lax",
        path="/",
    )


class Login(BaseModel):
    password: str = Field(min_length=1, max_length=512)


class Reset(BaseModel):
    current_password: str = Field(min_length=1, max_length=512)
    new_password: str = Field(min_length=16, max_length=512)


@router.get("/api/auth/status")
async def status(request: Request):
    if not required(request):
        return {"authenticated": True, "configured": False}
    if not active():
        return JSONResponse({"authenticated": False, "configured": False})
    try:
        stored = await _hash(request)
        token = request.cookies.get(COOKIE, "")
        authenticated = _valid(token, stored)
    except Exception:
        authenticated = False
    response = JSONResponse({"authenticated": authenticated, "configured": True})
    if authenticated:
        try:
            data = token.split(".", 1)[0]
            expiry = json.loads(base64.urlsafe_b64decode(data + "=" * (-len(data) % 4)))["until"]
            if expiry - time.time() < 30 * 86400:
                _cookie(response, _sign(stored), request)
        except (ValueError, TypeError, KeyError):
            pass
    return response


@router.post("/api/auth/login")
async def login(body: Login, request: Request) -> JSONResponse:
    if not _same_origin(request):
        return JSONResponse({"detail": {"code": "origin", "message": "Same-origin request required."}}, status_code=403)
    if not active():
        return JSONResponse(
            {"detail": {"code": "not_configured", "message": "Login is not configured."}},
            status_code=503,
        )
    try:
        stored = await _hash(request)
        ok = bool(stored) and verify(body.password, stored)
    except Exception:
        return JSONResponse(
            {"detail": {"code": "storage", "message": "Login storage unavailable."}},
            status_code=503,
        )
    if not ok:
        return JSONResponse(
            {"detail": {"code": "invalid", "message": "Incorrect password."}},
            status_code=401,
        )
    response = JSONResponse({"ok": True})
    _cookie(response, _sign(stored), request)
    return response


@router.post("/api/auth/reset")
async def reset(body: Reset, request: Request):
    if not _same_origin(request):
        return JSONResponse({"detail": {"code": "origin", "message": "Same-origin request required."}}, status_code=403)
    stored = await _hash(request)
    ok = bool(stored) and verify(body.current_password, stored)
    if not ok:
        return JSONResponse(
            {"detail": {"code": "invalid", "message": "Incorrect current password."}},
            status_code=401,
        )
    changed = hash_password(body.new_password)
    try:
        await request.app.state.bt.store.set_setting(HASH_KEY, changed)
    except Exception:
        return JSONResponse(
            {"detail": {"code": "storage", "message": "Password change was not saved."}},
            status_code=503,
        )
    response = JSONResponse({"ok": True})
    _cookie(response, _sign(changed), request)
    return response


@router.post("/api/auth/logout")
async def logout(request: Request):
    response = JSONResponse({"ok": True})
    response.delete_cookie(COOKIE, path="/")
    return response


class AuthMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        request = Request(scope, receive=receive)
        path = scope.get("path", "")
        # The GPU kernel and the computer reach these from outside and cannot hold the owner's
        # cookie; each one authenticates itself inside its handler.
        if (
            not path.startswith("/api/")
            # /api/lab is the same kind of signal as /api/health: wiring only, no secrets.
            or path in ("/api/health", "/api/lab", "/api/auth/status", "/api/auth/login", "/api/auth/logout")
            # The Kaggle GPU kernel reaches these two from outside, and cannot hold the owner's
            # cookie. They authenticate themselves with the GPU token instead; a caller without it is
            # refused inside the handler.
            or path.startswith("/api/gpu/register")
            or path.startswith("/api/gpu/heartbeat")
            or path.startswith("/api/direct/announce")
        ):
            await self.app(scope, receive, send)
            return
        if not required(request):
            await self.app(scope, receive, send)
            return
        if not active():
            response = JSONResponse(
                {"detail": {"code": "auth_unconfigured", "message": "Site login is not configured."}},
                status_code=503,
            )
        else:
            try:
                stored = await _hash(request)
                allowed = _valid(request.cookies.get(COOKIE, ""), stored)
            except Exception:
                allowed = False
            if not allowed:
                response = JSONResponse(
                    {"detail": {"code": "unauthorized", "message": "Log in to continue."}},
                    status_code=401,
                )
            elif request.method not in ("GET", "HEAD", "OPTIONS") and not _same_origin(request):
                response = JSONResponse(
                    {"detail": {"code": "origin", "message": "Same-origin request required."}},
                    status_code=403,
                )
            else:
                await self.app(scope, receive, send)
                return
        await response(scope, receive, send)
