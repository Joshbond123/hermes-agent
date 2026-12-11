"""The D1-to-Turso migration: what it copies, what it must never lose, and how it reports a loss.

The migration is run for real against a small export built here, with Turso's executor replaced by
one that speaks the same interface onto a local SQLite file, so the copy, the upserts, the counters
and the read-back verification all execute. The last test in this file, when ``BLACKTHORN_TEST_TURSO_URL``
and ``BLACKTHORN_TEST_TURSO_TOKEN`` are set, runs the same migration against Turso itself.
"""
import asyncio
import base64
import os
import sqlite3
import struct

import pytest
import pytest_asyncio

from blackthorn import migrate as migration
from blackthorn.sql import SqlError, SqliteExecutor, TursoExecutor

URL = os.environ.get("BLACKTHORN_TEST_TURSO_URL", "").strip()
KEY = os.environ.get("BLACKTHORN_TEST_TURSO_TOKEN", "").strip()
needs_turso = pytest.mark.skipif(not (URL and KEY), reason="set BLACKTHORN_TEST_TURSO_URL and BLACKTHORN_TEST_TURSO_TOKEN to a Turso database to run these")

EXPORT = """
CREATE TABLE sessions (id TEXT PRIMARY KEY NOT NULL, source TEXT, title TEXT, started_at REAL, message_count INTEGER);
CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, role TEXT, content TEXT,
                       timestamp REAL, data BLOB, missing TEXT, message_uid TEXT, finish_reason TEXT,
                       display_kind TEXT, display_metadata TEXT);
CREATE TABLE state_meta (key TEXT NOT NULL, value TEXT);
CREATE INDEX idx_messages_session ON messages (session_id);
CREATE TABLE _cf_KV (key TEXT PRIMARY KEY, value BLOB);
INSERT INTO sessions VALUES ('studio-1', 'blackthorn-studio', 'First', 1791246624.4936373, 2);
INSERT INTO sessions VALUES ('studio-2', 'blackthorn-studio', 'Second', 0.1, 0);
INSERT INTO messages (id, session_id, role, content, timestamp, data, missing, message_uid, finish_reason) VALUES
    (1, 'studio-1', 'user', 'hello ? world', 1791246624.4936373, x'00ff10', NULL, 'm-1', NULL),
    (2, 'studio-1', 'assistant', 'hi '' there', 5e-324, NULL, NULL, 'm-2', 'stop'),
    (7, 'studio-2', 'user', 'unicode héllo 😀', -0.0, x'', NULL, 'm-7', NULL);
INSERT INTO state_meta VALUES ('auth:hash', 'pbkdf2-value');
INSERT INTO state_meta VALUES ('model', 'groq/openai/gpt-oss-120b');
INSERT INTO _cf_KV VALUES ('internal', x'01');
"""


class LocalTurso:
    """Turso's executor interface onto a local SQLite file: the migration's own code runs unchanged."""

    def __init__(self, path):
        self.db = SqliteExecutor(str(path))

    async def query(self, sql, params=()):
        return await self.db.query(sql, params)

    async def batch(self, statements):
        return await self.db.batch(statements)

    async def aclose(self):
        await self.db.aclose()


@pytest.fixture
def target(tmp_path, monkeypatch):
    """A migration pointed at a local database instead of Turso."""
    path = tmp_path / "turso.sqlite3"
    made = []

    def factory(url, token="", **kwargs):
        made.append((url, token))
        return LocalTurso(path)

    monkeypatch.setattr(migration, "TursoExecutor", factory)
    return path


@pytest.fixture
def export(tmp_path):
    dump = tmp_path / "d1.sql"
    dump.write_text(EXPORT, encoding="utf-8")
    return dump


def rows(path, sql, params=()):
    conn = sqlite3.connect(path)
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def test_a_dry_run_reports_the_export_and_writes_nothing(export, target):
    out = asyncio.run(migration.migrate(migration.load_dump(export, export.parent), "", dry_run=True))
    tables = {t["table"]: t for t in out["tables"]}
    assert tables["sessions"]["rows"] == 2 and tables["sessions"]["columns"] == 5
    assert tables["messages"]["rows"] == 3 and tables["messages"]["key"] == ["id"]
    assert tables["state_meta"]["key"] == [], "a table with no key is replaced, not upserted"
    assert {o["name"] for o in out["others"]} == {"idx_messages_session"}
    assert out["problems"] == [] and out["dry_run"] is True
    assert not target.exists() or rows(target, "SELECT name FROM sqlite_master") == [], "nothing was created"


def test_the_whole_database_is_copied_verified_and_nothing_is_lost(export, target):
    out = asyncio.run(migration.migrate(migration.load_dump(export, export.parent), "libsql://x", "token"))
    assert out["problems"] == [], out["problems"]
    assert {t["table"]: t["rows"] for t in out["tables"]}["messages"] == 3
    assert all(t["rows"] == t["target_rows"] for t in out["tables"])

    # Every value as it was, including the floats that a bound number would have shortened.
    stored = rows(target, "SELECT id, content, timestamp, data, missing FROM messages ORDER BY id")
    assert stored[0][1] == "hello ? world" and struct.pack("<d", stored[0][2]) == struct.pack("<d", 1791246624.4936373)
    assert stored[0][3] == b"\x00\xff\x10" and stored[0][4] is None
    assert struct.pack("<d", stored[1][2]) == struct.pack("<d", 5e-324)
    assert stored[2][2] == 0.0, "SQLite keeps one zero; a negative zero is stored as zero"
    assert stored[2][1] == "unicode héllo 😀"
    assert rows(target, "SELECT key, value FROM state_meta ORDER BY key") == [
        ("auth:hash", "pbkdf2-value"), ("model", "groq/openai/gpt-oss-120b")]

    # The export's own schema, its index, and the store's own schema all arrived.
    names = {r[0] for r in rows(target, "SELECT name FROM sqlite_master")}
    assert {"sessions", "messages", "state_meta", "idx_messages_session"} <= names
    assert "idx_messages_uid" in names, "the store's index was created by ensure_schema"
    assert "_cf_KV" in out["left_behind"], "D1's own bookkeeping table is reported as left behind"


def test_the_id_counter_follows_so_a_new_message_takes_the_next_id(export, target):
    asyncio.run(migration.migrate(migration.load_dump(export, export.parent), "libsql://x", "token"))
    conn = sqlite3.connect(target)
    try:
        conn.execute("INSERT INTO messages (session_id, role, content) VALUES ('studio-2', 'user', 'next')")
        conn.commit()
        new_id = conn.execute("SELECT max(id) FROM messages").fetchone()[0]
    finally:
        conn.close()
    assert new_id == 8, "the next message continues after the highest id in the export, not from 1"


def test_running_it_again_changes_nothing_and_duplicates_nothing(export, target):
    work = export.parent / "one"
    work.mkdir()
    first = asyncio.run(migration.migrate(migration.load_dump(export, work), "libsql://x", "token"))
    again = export.parent / "again"
    again.mkdir()
    second = asyncio.run(migration.migrate(migration.load_dump(export, again), "libsql://x", "token"))
    assert first["problems"] == [] and second["problems"] == [], second["problems"]
    assert {t["table"]: t["target_rows"] for t in second["tables"]} == {t["table"]: t["rows"] for t in first["tables"]}
    assert rows(target, "SELECT count(*) FROM state_meta")[0][0] == 2, "a table without a key is replaced, not doubled"


def test_a_changed_value_is_reported_with_the_key_and_never_the_content(export, target):
    source = migration.load_dump(export, export.parent)
    asyncio.run(migration.migrate(source, "libsql://x", "token"))
    conn = sqlite3.connect(target)
    try:
        conn.execute("UPDATE messages SET content = 'tampered' WHERE id = 2")
        conn.commit()
    finally:
        conn.close()

    async def check():
        src, tgt = SqliteExecutor(str(source)), LocalTurso(target)
        try:
            return await migration.verify(src, tgt, "messages")
        finally:
            await src.aclose()

    problems = asyncio.run(check())
    assert problems and "messages" in problems[0] and "1 row(s)" in problems[0]
    assert any("differing keys: 2" in p for p in problems), problems
    assert not any("tampered" in p or "hi ' there" in p for p in problems), "a problem names keys, never content"


def test_a_missing_row_is_reported(export, target):
    source = migration.load_dump(export, export.parent)
    asyncio.run(migration.migrate(source, "libsql://x", "token"))
    conn = sqlite3.connect(target)
    try:
        conn.execute("DELETE FROM sessions WHERE id = 'studio-2'")
        conn.commit()
    finally:
        conn.close()

    async def check():
        src, tgt = SqliteExecutor(str(source)), LocalTurso(target)
        try:
            return await migration.verify(src, tgt, "sessions")
        finally:
            await src.aclose()

    problems = asyncio.run(check())
    assert problems == ["sessions: the source holds 2 rows and Turso holds 1"], problems


def test_a_value_is_compared_with_its_type_so_a_number_is_not_taken_for_its_text():
    assert migration._canonical(1) != migration._canonical("1")
    assert migration._canonical(1) != migration._canonical(1.0)
    assert migration._canonical(b"\x00") == ["b", "AA=="]
    assert migration._canonical(None) is None
    assert migration._canonical(1791246624.4936373) == migration._canonical(1791246624.4936373)


@needs_turso
def test_the_migration_runs_on_turso_itself_and_the_rows_read_back_equal(export, tmp_path):
    name = "bt_migrate_probe_" + base64.b16encode(os.urandom(4)).decode("ascii").lower()
    copy = tmp_path / "probe.sqlite3"

    async def flow():
        db = TursoExecutor(URL, KEY)
        try:
            conn = sqlite3.connect(":memory:")
            conn.executescript(EXPORT.replace("sessions", name).replace("messages", name + "_m")
                               .replace("state_meta", name + "_s").replace("_cf_KV", name + "_cf"))
            dest = sqlite3.connect(copy)
            conn.backup(dest)
            dest.close()
            conn.close()
            out = await migration.migrate(copy, URL, KEY)
            assert out["problems"] == [], out["problems"]
            assert {t["table"]: t["rows"] for t in out["tables"]}[name + "_m"] == 3
            row = (await db.query(f"SELECT timestamp FROM {name}_m WHERE id = 1")).rows[0]
            assert struct.pack("<d", row["timestamp"]) == struct.pack("<d", 1791246624.4936373)
        finally:
            for table in (name + "_m", name, name + "_s", name + "_cf"):
                try:
                    await db.query(f"DROP TABLE IF EXISTS {table}")
                except SqlError:
                    pass
            await db.aclose()

    asyncio.run(flow())
