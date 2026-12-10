"""The store's lookups must use indexes, on a database that existed before the index did.

Cloudflare D1's own analytics showed one statement, the per-flush ``UPDATE messages ... WHERE
message_uid = ?``, reading 6.48 million rows in a day with no index on that column. The free tier's
daily read limit was then exhausted and the owner was locked out ("Login storage unavailable").
"""
import sqlite3

import pytest

from blackthorn.sql import SqlError, SqliteExecutor
from blackthorn.store import ChatStore

SAVE = ("UPDATE messages SET content = ?, display_kind = ?, display_metadata = ?, finish_reason = ?, "
        "token_count = COALESCE(?, token_count) WHERE message_uid = ?")


def _indexes(path) -> set:
    with sqlite3.connect(path) as db:
        return {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name IN ('messages','sessions')")}


def _plan(path, sql) -> str:
    with sqlite3.connect(path) as db:
        return " ".join(row[3] for row in db.execute("EXPLAIN QUERY PLAN " + sql, ("c", "bt.v1", "{}", "stop", 1, "uid-1")[:6]) if len(row) > 3)


@pytest.mark.parametrize("backend", ["sqlite", "d1"])
async def test_the_lookup_every_streamed_save_uses_is_indexed(tmp_path, backend):
    path = str(tmp_path / "store.db")
    store = ChatStore(SqliteExecutor(path), backend=backend)
    await store.ensure_schema()
    assert {"idx_messages_session", "idx_messages_uid", "idx_sessions_source"} <= _indexes(path)
    plan = _plan(path, SAVE)
    assert "USING INDEX idx_messages_uid" in plan, plan
    assert "SCAN" not in plan, f"a save must not read the whole table: {plan}"


async def test_an_existing_database_without_the_index_gets_it_on_the_next_start(tmp_path):
    path = str(tmp_path / "store.db")
    await ChatStore(SqliteExecutor(path)).ensure_schema()
    with sqlite3.connect(path) as db:            # a database written before the index existed
        db.execute("DROP INDEX idx_messages_uid")
        db.execute("INSERT INTO messages (session_id, role, content, message_uid) VALUES ('s', 'user', 'x', 'old-1')")
    assert "idx_messages_uid" not in _indexes(path)
    assert "SCAN" in _plan(path, SAVE)
    store = ChatStore(SqliteExecutor(path), backend="d1")
    await store.ensure_schema()                  # the start of a later deployment
    assert "idx_messages_uid" in _indexes(path)
    assert "USING INDEX idx_messages_uid" in _plan(path, SAVE)


class _RefusingExecutor:
    """A D1-shaped executor over SQLite that refuses index statements, as D1 did at its daily limit."""

    def __init__(self, path, refuse=True):
        self._db = sqlite3.connect(path)
        self._db.row_factory = sqlite3.Row
        self.refuse = refuse

    async def batch(self, statements):
        out = []
        for sql, params in statements:
            cur = self._db.execute(sql, params)
            rows = [dict(r) for r in cur.fetchall()] if cur.description else []
            out.append(type("R", (), {"rows": [{"name": r["name"]} for r in rows]})())
        return out

    async def query(self, sql, params=()):
        if self.refuse and "CREATE INDEX" in sql:
            raise SqlError('D1 HTTP 400: {"errors":[{"code":7500,"message":"exceeded D1\'s free tier daily row read limit"}]}')
        self._db.execute(sql, params)
        self._db.commit()


async def test_a_refused_index_is_retried_on_the_next_use_instead_of_breaking_the_start(tmp_path):
    path = str(tmp_path / "store.db")
    await ChatStore(SqliteExecutor(path), backend="sqlite").ensure_schema()
    with sqlite3.connect(path) as db:
        db.execute("DROP INDEX idx_messages_uid")
    executor = _RefusingExecutor(path)
    store = ChatStore(executor, backend="d1")
    await store.ensure_schema()                  # the database refuses: nothing is raised
    assert "idx_messages_uid" not in _indexes(path) and store._ready is False
    executor.refuse = False                      # the next day
    await store.ensure_schema()
    assert "idx_messages_uid" in _indexes(path) and store._ready is True
