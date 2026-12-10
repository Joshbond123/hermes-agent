"""The real Blackthorn application on PostgreSQL: over HTTP, across a process restart, and at login.

Like ``test_postgres_store.py`` these need ``BLACKTHORN_TEST_DATABASE_URL`` and each run in a schema of
its own. A "restart" here is a real one: the application and its connection pool are closed, and a
new process opens the same database, so what is asserted has been read back from PostgreSQL.
"""
import os
import uuid
from contextlib import asynccontextmanager

import httpx
import pytest
import pytest_asyncio

from blackthorn.app import build_services, create_app
from blackthorn.auth import HASH_KEY
from blackthorn.config import Settings
from blackthorn.sql import PostgresExecutor, SqlError
from blackthorn.tests.conftest import Stack, fake_computer
from blackthorn.tests.fakes import FakeBackend, ServerThread, finish, say

PG_URL = os.environ.get("BLACKTHORN_TEST_DATABASE_URL", "").strip()
needs_postgres = pytest.mark.skipif(not PG_URL, reason="set BLACKTHORN_TEST_DATABASE_URL to a PostgreSQL server to run these")


@pytest_asyncio.fixture
async def schema():
    """A fresh schema, and the administrator that creates and drops it."""
    name = "bt_test_" + uuid.uuid4().hex[:12]
    admin = PostgresExecutor(PG_URL)
    try:
        await admin.query(f'CREATE SCHEMA "{name}"')
    except SqlError as exc:
        pytest.fail(f"PostgreSQL test server is not usable: {exc}")
    try:
        yield name
    finally:
        await admin.query(f'DROP SCHEMA "{name}" CASCADE')
        await admin.aclose()


async def start(schema, tmp_path) -> Stack:
    """One Blackthorn process on the test schema, with the fake model and the fake computer."""
    backend = FakeBackend()
    backend_srv = ServerThread(backend.app).start()
    executor = PostgresExecutor(PG_URL, server_settings={"search_path": schema})
    settings = Settings(store="postgres", database_url=PG_URL, heartbeat_s=0.5, tool_timeout_s=5.0)
    (tmp_path / "static" / "assets").mkdir(parents=True, exist_ok=True)
    (tmp_path / "static" / "index.html").write_text("<!doctype html><title>t</title>")
    services = build_services(settings, executor=executor, static_dir=tmp_path / "static")
    app_srv = ServerThread(create_app(settings, services=services)).start()
    stack = Stack(backend, backend_srv, app_srv, services, executor)
    stack.power = fake_computer(services, backend_url=backend_srv.url)
    services.computer = stack.power
    await stack.set_model()
    return stack


def stop(stack: Stack) -> None:
    stack.app_srv.stop()        # runs the application's shutdown, which closes the store's connections
    stack.backend_srv.stop()


async def sessions(stack: Stack, client: httpx.AsyncClient) -> list:
    return (await client.get(f"{stack.url}/api/chat/sessions")).json()["sessions"]


def configure_login(monkeypatch) -> str:
    """The owner's login as production configures it: a signing key and a password."""
    monkeypatch.setenv("BLACKTHORN_AUTH_SIGNING_KEY", "s" * 48)
    monkeypatch.setenv("BLACKTHORN_ADMIN_PASSWORD", "bootstrap-password-1234567890")
    return "bootstrap-password-1234567890"


async def login(stack: Stack, client: httpx.AsyncClient, password: str) -> httpx.Response:
    return await client.post(f"{stack.url}/api/auth/login", json={"password": password}, headers={"Origin": stack.url})


@asynccontextmanager
async def reader(schema):
    """The test's own connection.

    A database connection belongs to one event loop. The application's pool lives on its server
    thread's loop, so assertions that look at the database directly use a connection of their own.
    """
    own = PostgresExecutor(PG_URL, server_settings={"search_path": schema})
    try:
        yield own
    finally:
        await own.aclose()


async def transcript(own: PostgresExecutor, session_id: str) -> list:
    return (await own.query(
        "SELECT role, content, finish_reason FROM messages WHERE session_id = ? ORDER BY id", [session_id])).rows


async def setting(own: PostgresExecutor, key: str) -> str:
    rows = (await own.query("SELECT value FROM state_meta WHERE key = ?", [key])).rows
    return str(rows[0]["value"]) if rows else ""


async def put_setting(own: PostgresExecutor, key: str, value: str) -> None:
    await own.batch([("DELETE FROM state_meta WHERE key = ?", [key]), ("INSERT INTO state_meta (key, value) VALUES (?, ?)", [key, value])])


@needs_postgres
async def test_a_streamed_chat_is_saved_to_postgres_and_continues_after_a_restart(schema, tmp_path, monkeypatch):
    # A site whose data lives in a remote store is only served behind the owner's login.
    password = configure_login(monkeypatch)
    first = await start(schema, tmp_path)
    try:
        denied = await first.stream({"message": "Remember this conversation"})
        assert denied.status == 401 and denied.error_body["detail"]["code"] == "unauthorized"   # no owner cookie yet
        async with httpx.AsyncClient(timeout=20) as client:
            assert (await login(first, client, password)).status_code == 200
            first.backend.queue([*say("answer from the first process"), finish("stop")])
            out = await first.stream({"message": "Remember this conversation"}, client=client)
        assert out.status == 200, out.error_body
        session_id = out.session_id
        assert out.text == "answer from the first process"
        assert out.end.get("status") == "stop", out.end
    finally:
        stop(first)

    second = await start(schema, tmp_path)      # a new process: new connections, same database
    try:
        async with reader(schema) as own, httpx.AsyncClient(timeout=20) as client:
            assert (await login(second, client, password)).status_code == 200
            assert (await client.get(f"{second.url}/api/auth/status")).json()["authenticated"] is True
            rows = await sessions(second, client)
            assert (await client.get(f"{second.url}/api/chat/sessions/{session_id}")).status_code == 200
            assert (await client.get(f"{second.url}/api/chat/sessions?q=remember")).json()["sessions"][0]["id"] == session_id
            assert [r["id"] for r in rows] == [session_id]
            assert rows[0]["title"] == "Remember this conversation" and rows[0]["message_count"] == 2
            rows = await transcript(own, session_id)
            assert [(r["role"], r["content"], r["finish_reason"]) for r in rows] == [
                ("user", "Remember this conversation", None), ("assistant", "answer from the first process", "stop")]

            # The earlier turn is sent back to the model as history.
            second.backend.queue([*say("answer from the second process"), finish("stop")])
            assert (await login(second, client, password)).status_code == 200
            again = await second.stream({"message": "And now continue", "session_id": session_id}, client=client)
            assert again.status == 200 and again.session_id == session_id, again.error_body
            sent = [(m["role"], m.get("content")) for m in second.backend.requests[0]["messages"] if m["role"] != "system"]
            assert ("user", "Remember this conversation") in sent and ("assistant", "answer from the first process") in sent
            rows = await transcript(own, session_id)
            assert [r["content"] for r in rows] == ["Remember this conversation", "answer from the first process",
                                                     "And now continue", "answer from the second process"]
            assert [r["role"] for r in rows] == ["user", "assistant", "user", "assistant"]
            assert (await sessions(second, client))[0]["message_count"] == 4
    finally:
        stop(second)


@needs_postgres
async def test_login_uses_the_hash_stored_in_postgres_and_a_new_password_survives_a_restart(schema, tmp_path, monkeypatch):
    password = configure_login(monkeypatch)
    first = await start(schema, tmp_path)
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            origin = {"Origin": first.url}
            status = (await client.get(f"{first.url}/api/auth/status")).json()
            assert status == {"authenticated": False, "configured": True}
            wrong = await client.post(f"{first.url}/api/auth/login", json={"password": "not-the-password"}, headers=origin)
            assert wrong.status_code == 401 and wrong.json()["detail"]["code"] == "invalid"
            ok = await login(first, client, password)
            assert ok.status_code == 200, ok.text
            changed = await client.post(f"{first.url}/api/auth/reset", headers=origin,
                                        json={"current_password": password, "new_password": "private-passphrase-1234567890"})
            assert changed.status_code == 200, changed.text
    finally:
        stop(first)

    second = await start(schema, tmp_path)      # the hash the reset wrote is what the next process reads
    try:
        async with reader(schema) as own, httpx.AsyncClient(timeout=20) as client:
            stored = await setting(own, HASH_KEY)
            assert stored and stored != "private-passphrase-1234567890"      # a hash is stored, never the password
            origin = {"Origin": second.url}
            assert (await client.post(f"{second.url}/api/auth/login", json={"password": "bootstrap-password-1234567890"},
                                      headers=origin)).status_code == 401                  # the old password stays revoked
            assert (await client.get(f"{second.url}/api/auth/status")).json()["authenticated"] is False
            assert (await client.post(f"{second.url}/api/auth/login", json={"password": "private-passphrase-1234567890"},
                                      headers=origin)).status_code == 200
            assert (await client.get(f"{second.url}/api/auth/status")).json()["authenticated"] is True
    finally:
        stop(second)


@needs_postgres
async def test_a_storage_outage_at_login_fails_closed_instead_of_reviving_a_revoked_password(schema, tmp_path, monkeypatch):
    password = configure_login(monkeypatch)
    monkeypatch.delenv("BLACKTHORN_AUTH_REQUIRED", raising=False)
    stack = await start(schema, tmp_path)
    try:
        async with reader(schema) as own:
            # A reset hash is in the database: the bootstrap password is revoked.
            await put_setting(own, HASH_KEY, "hash-of-the-owners-new-password-0123456789")
        store = stack.services.store
        real = store.get_setting

        async def unavailable(key):
            raise SqlError("PostgreSQL connection failed: connection refused")               # the database goes away
        monkeypatch.setattr(store, "get_setting", unavailable)
        async with httpx.AsyncClient(timeout=20) as client:
            down = await client.post(f"{stack.url}/api/auth/login", json={"password": password},
                                     headers={"Origin": stack.url})
            assert down.status_code == 503 and down.json()["detail"]["code"] == "storage"
        monkeypatch.setattr(store, "get_setting", real)                                     # the database is back
        async with httpx.AsyncClient(timeout=20) as client:
            back = await client.post(f"{stack.url}/api/auth/login", json={"password": password},
                                     headers={"Origin": stack.url})
            assert back.status_code == 401                                                  # and the revoked password is still revoked
    finally:
        stop(stack)
