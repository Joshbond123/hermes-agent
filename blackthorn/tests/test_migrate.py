"""The D1 → PostgreSQL migration, run against a real PostgreSQL server (``BLACKTHORN_TEST_DATABASE_URL``).

The source here is built to look like a real D1 export: the store's four tables, extra columns that
belong to other components, rows of other products, NULLs, Unicode and JSON.
"""
import asyncio
import json
import os
import sqlite3
import uuid
from pathlib import Path

import pytest
import pytest_asyncio

from blackthorn.migrate import TABLES, load_dump, migrate, verify
from blackthorn.sql import PostgresExecutor, SqliteExecutor
from blackthorn.store import ChatStore, SQLITE_SCHEMA, postgres_ddl

PG_URL = os.environ.get("BLACKTHORN_TEST_DATABASE_URL", "").strip()
needs_postgres = pytest.mark.skipif(not PG_URL, reason="set BLACKTHORN_TEST_DATABASE_URL to a PostgreSQL server to run these")

USER_TEXT = "What's the weather in Ibadan? ☀️ 100% certain — a_b"
META = json.dumps({"v": 1, "parts": [{"type": "text", "text": "Sunny, 31°C."}, {"type": "tool", "name": "run_command", "args": {"command": "ls"}, "status": "ok"}]},
                  ensure_ascii=False, separators=(",", ":"))


def build_source(path: Path) -> None:
    """A SQLite database shaped like the D1 export: Blackthorn's tables with other components' columns."""
    extra = {"sessions": ["user_id TEXT", "cwd TEXT", "input_tokens INTEGER"],
             "messages": ["reasoning_content TEXT", "platform_message_id TEXT", "compacted INTEGER DEFAULT 0"]}
    db = sqlite3.connect(path)
    for table, ddl in zip(("sessions", "messages", "state_meta", "hermes_memories"), SQLITE_SCHEMA):
        db.execute(ddl)
        for column in extra.get(table, []):
            name = column.split()[0]
            db.execute(f"ALTER TABLE {table} ADD COLUMN {column}")
    db.executemany(
        "INSERT INTO sessions (id, source, created_source, session_key, display_name, title, title_source, model, started_at, "
        "last_activity_at, message_count, tool_call_count, pinned, archived, hidden, user_id, cwd, input_tokens) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", [
            ("studio-a", "blackthorn-studio", "blackthorn-studio", "studio-a", "Weather in Ibadan", "Weather in Ibadan", "auto",
             "groq/openai/gpt-oss-120b", 1765400000.123456, 1765400010.5, 4, 2, 1, 0, 0, None, "/workspace/project", 1200),
            ("studio-b", "blackthorn-studio", "blackthorn-studio", "studio-b", "second", None, None, "", 1765400100.0, None, 2, 0, 0, 1, 0,
             None, None, None),
            ("foreign", "other-product", "other-product", "foreign", "private", "private", "user", "", 1765400200.0, None, 2, 0, 0, 0, 0,
             "u1", "/x", 5),
        ])
    db.executemany(
        "INSERT INTO messages (id, session_id, role, content, timestamp, token_count, finish_reason, active, _compressed_summary, "
        "message_uid, display_kind, display_metadata, reasoning_content, platform_message_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", [
            (7, "studio-a", "user", USER_TEXT, 1765400000.25, None, None, 1, 0, "muser1", None, None, None, None),
            (8, "studio-a", "assistant", "Sunny, 31°C.", 1765400000.251, 321, "stop", 1, 0, "masst1", "bt.v1", META, "thinking…", "wamid.1"),
            (9, "studio-a", "user", "and tomorrow?", 1765400005.5, None, None, 1, 0, "muser2", None, None, None, None),
            (10, "studio-a", "assistant", "", 1765400005.501, None, "streaming", 1, 0, "masst2", "bt.v1", '{"v":1,"parts":[]}', None, None),
            (11, "studio-b", "user", "second conversation", 1765400100.0, None, None, 1, 0, "muser3", None, None, None, None),
            (12, "foreign", "user", "secret of another product", 1765400200.0, None, None, 1, 0, "muser4", None, None, None, None),
            (900, "foreign", "assistant", "secret answer", 1765400201.0, None, "stop", 1, 0, "masst4", "bt.v1", None, None, None),
        ])
    db.executemany("INSERT INTO state_meta (key, value) VALUES (?, ?)", [
        ("blackthorn_owner_password_hash", "scrypt$7f3a$salt$hash-of-the-owners-password"),
        ("groq_api_keys", json.dumps([{"id": "g1", "key": "gsk_example_not_a_real_key"}])),
        ("bt_todo:studio-a", json.dumps({"v": 2, "goal": "answer the weather", "todos": [{"title": "look up", "status": "done"}]})),
        ("tavily_api_keys", '["tvy-example"]'),
    ])
    db.execute("INSERT INTO hermes_memories (id, target, content, memory_type, importance, user_id, session_id, profile, created_at, updated_at) "
               "VALUES ('mem-1', 'memory', 'The owner lives in Ibadan.', 'factual', 0.9, 'blackthorn', '', 'default', 1765400000.0, 1765400000.5)")
    db.commit()
    db.close()


@pytest_asyncio.fixture
async def target_schema():
    name = "bt_test_" + uuid.uuid4().hex[:12]
    admin = PostgresExecutor(PG_URL)
    await admin.query(f'CREATE SCHEMA "{name}"')
    try:
        yield name
    finally:
        await admin.query(f'DROP SCHEMA "{name}" CASCADE')
        await admin.aclose()


async def _read(executor, table):
    """Every row of a table, in a stable order."""
    rows = (await executor.query(f"SELECT * FROM {table}")).rows
    return sorted(rows, key=lambda r: (0, r["id"]) if isinstance(r.get("id"), int) else (1, str(r.get("key"))))


@needs_postgres
async def test_rows_are_copied_exactly_and_read_back_identical(tmp_path, target_schema):
    source = tmp_path / "export.sqlite3"
    build_source(source)
    out = await migrate(source, PG_URL, schema=target_schema)
    assert out["problems"] == [], out["problems"]
    assert {t["table"]: t["rows"] for t in out["tables"]} == {"sessions": 3, "messages": 7, "state_meta": 4, "hermes_memories": 1}
    assert out["target_rows"] == {"sessions": 3, "messages": 7, "state_meta": 4, "hermes_memories": 1}
    by_table = {t["table"]: t for t in out["tables"]}
    assert by_table["sessions"]["not_carried"] == ["user_id", "cwd", "input_tokens"]       # named, not silently dropped
    assert by_table["messages"]["not_carried"] == ["reasoning_content", "platform_message_id", "compacted"]

    target = PostgresExecutor(PG_URL, server_settings={"search_path": target_schema})
    try:
        messages = await _read(target, "messages")
        assert [m["id"] for m in messages] == [7, 8, 9, 10, 11, 12, 900]                  # ids are kept, including gaps
        assistant = next(m for m in messages if m["id"] == 8)
        assert assistant["content"] == "Sunny, 31°C." and assistant["token_count"] == 321
        assert json.loads(assistant["display_metadata"])["parts"][1]["args"] == {"command": "ls"}
        user = next(m for m in messages if m["id"] == 7)
        assert user["content"] == USER_TEXT and user["token_count"] is None and user["display_kind"] is None
        sessions = await _read(target, "sessions")
        first = next(s for s in sessions if s["id"] == "studio-a")
        assert first["started_at"] == 1765400000.123456 and first["pinned"] == 1 and first["title"] == "Weather in Ibadan"
        second = next(s for s in sessions if s["id"] == "studio-b")
        assert second["last_activity_at"] is None and second["archived"] == 1 and second["title"] is None
        settings = {r["key"]: r["value"] for r in await _read(target, "state_meta")}
        assert settings["blackthorn_owner_password_hash"].startswith("scrypt$")       # the owner keeps their password
        assert json.loads(settings["groq_api_keys"])[0]["id"] == "g1"                # and their stored keys
        memories = await _read(target, "hermes_memories")
        assert memories[0]["content"] == "The owner lives in Ibadan." and memories[0]["importance"] == 0.9

        # The application reads what was migrated, with its own store code.
        store = ChatStore(target, backend="postgres")
        listed = await store.list_sessions()
        assert [s["id"] for s in listed] == ["studio-a"]                                # the other product's row is invisible
        assert [s["id"] for s in await store.list_sessions(archived=True)] == ["studio-b"]  # and an archived chat stays archived
        assert (await store.get_setting("blackthorn_owner_password_hash")).startswith("scrypt$")
        assert (await store.load_task_state("studio-a"))["goal"] == "answer the weather"
        history = await store.get_messages("studio-a")
        assert [m["role"] for m in history] == ["user", "assistant", "user", "assistant"]
        assert history[1]["parts"][1]["name"] == "run_command"

        # A new message takes an id after the highest migrated one.
        turn = await store.begin_turn("studio-b", "a new turn after the migration", model="m")
        new_ids = [r["id"] for r in (await target.query(
            "SELECT id FROM messages WHERE session_id = 'studio-b' ORDER BY id")).rows]
        assert new_ids == [11, 901, 902]                                                  # after the migrated maximum, never reusing an id
    finally:
        await target.aclose()


@needs_postgres
async def test_rerunning_is_safe_and_brings_a_later_export_up_to_date(tmp_path, target_schema):
    source = tmp_path / "export.sqlite3"
    build_source(source)
    assert (await migrate(source, PG_URL, schema=target_schema))["problems"] == []
    again = await migrate(source, PG_URL, schema=target_schema)                       # the same export twice
    assert again["problems"] == [] and again["target_rows"]["messages"] == 7

    db = sqlite3.connect(source)                                                       # a later export: one row changed, one added
    db.execute("UPDATE sessions SET title = 'Renamed by the owner', pinned = 0 WHERE id = 'studio-a'")
    db.execute("INSERT INTO messages (id, session_id, role, content, timestamp, active, message_uid) VALUES (901, 'studio-a', 'user', 'written after the first copy', 1765400300.0, 1, 'muser9')")
    db.execute("UPDATE state_meta SET value = '[{\"id\": \"g1\"}, {\"id\": \"g2\"}]' WHERE key = 'groq_api_keys'")
    db.commit()
    db.close()
    later = await migrate(source, PG_URL, schema=target_schema)
    assert later["problems"] == [] and later["target_rows"]["messages"] == 8
    target = PostgresExecutor(PG_URL, server_settings={"search_path": target_schema})
    try:
        sessions = {s["id"]: s for s in await _read(target, "sessions")}
        assert sessions["studio-a"]["title"] == "Renamed by the owner" and sessions["studio-a"]["pinned"] == 0
        assert (await target.query("SELECT count(*) AS n FROM messages WHERE id = ?", [8])).rows[0]["n"] == 1   # no duplicate
        keys = json.loads((await target.query("SELECT value FROM state_meta WHERE key = ?", ["groq_api_keys"])).rows[0]["value"])
        assert [k["id"] for k in keys] == ["g1", "g2"]
    finally:
        await target.aclose()


@needs_postgres
async def test_a_dry_run_writes_nothing(tmp_path, target_schema):
    source = tmp_path / "export.sqlite3"
    build_source(source)
    out = await migrate(source, PG_URL, schema=target_schema, dry_run=True)
    assert out["dry_run"] and out["problems"] == []
    assert {t["table"]: (t["rows"], t["new_table"]) for t in out["tables"]} == {
        "sessions": (3, True), "messages": (7, True), "state_meta": (4, True), "hermes_memories": (1, True)}
    admin = PostgresExecutor(PG_URL)
    try:
        assert (await admin.query("SELECT count(*) AS n FROM information_schema.tables WHERE table_schema = ?", [target_schema])).rows[0]["n"] == 0
    finally:
        await admin.aclose()


@needs_postgres
async def test_verification_reports_a_row_that_does_not_match(tmp_path, target_schema):
    source = tmp_path / "export.sqlite3"
    build_source(source)
    assert (await migrate(source, PG_URL, schema=target_schema))["problems"] == []
    target = PostgresExecutor(PG_URL, server_settings={"search_path": target_schema})
    try:
        await target.query("UPDATE messages SET content = 'tampered after the copy' WHERE id = ?", [8])
        await target.query("DELETE FROM state_meta WHERE key = ?", ["tavily_api_keys"])
        sqlite = SqliteExecutor(str(source))
        try:
            problems = await verify(sqlite, target, "messages") + await verify(sqlite, target, "state_meta")
        finally:
            await sqlite.aclose()
        assert problems == ["messages.content: a value differs after the copy", "state_meta: a row is missing after the copy"]
        assert "tampered" not in " ".join(problems) and USER_TEXT not in " ".join(problems)     # never the data itself
    finally:
        await target.aclose()


def test_a_d1_export_is_loaded_as_an_ordinary_sqlite_database(tmp_path):
    dump = tmp_path / "export.sql"
    dump.write_text("PRAGMA defer_foreign_keys=TRUE;\nCREATE TABLE state_meta (key TEXT, value TEXT);\n"
                    "INSERT INTO state_meta VALUES('k','v');\nCREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT);\n"
                    "INSERT INTO messages(session_id) VALUES ('s');\n", encoding="utf-8")
    path = load_dump(dump, tmp_path)
    assert path.stat().st_mode & 0o777 == 0o600                                             # it holds conversations and credentials
    db = sqlite3.connect(path)
    assert db.execute("SELECT key, value FROM state_meta").fetchall() == [("k", "v")]
    assert db.execute("SELECT id, session_id FROM messages").fetchall() == [(1, "s")]
    db.close()
