"""The PostgreSQL backend, run against a real PostgreSQL server.

Set ``BLACKTHORN_TEST_DATABASE_URL`` to a server to run them (they skip, visibly, without one):
every test works in a schema of its own, so the suite is safe against any database it is aimed at.
PostgreSQL is not SQLite with another name, so each test pins a difference that would otherwise
be silent: 32-bit floats would blur message order, ``LIKE`` would make search case-sensitive,
``INSERT ... SELECT ?`` types its parameters differently, and a batch must stay one transaction.
"""
import asyncio
import os
import sqlite3
import ssl
import uuid

import pytest
import pytest_asyncio

from blackthorn.sql import PostgresExecutor, SqlError, _tls_context, numbered
from blackthorn.store import ChatStore, KIND, REQUIRED_MESSAGE_COLS, REQUIRED_SESSION_COLS, SQLITE_SCHEMA, NotFound

PG_URL = os.environ.get("BLACKTHORN_TEST_DATABASE_URL", "").strip()
needs_postgres = pytest.mark.skipif(not PG_URL, reason="set BLACKTHORN_TEST_DATABASE_URL to a PostgreSQL server to run these")


def _columns(rows, table):
    return {r["name"]: r["data_type"] for r in rows if r["tbl"] == table}


async def _schema(store):
    """Every column of the store's tables in the test schema, as PostgreSQL reports them."""
    return (await store.db.query(
        "SELECT table_name AS tbl, column_name AS name, data_type AS data_type FROM information_schema.columns "
        "WHERE table_schema = current_schema() AND table_name IN ('sessions', 'messages', 'state_meta', 'hermes_memories') "
        "ORDER BY table_name, ordinal_position")).rows


@pytest_asyncio.fixture
async def pg():
    schema = "bt_test_" + uuid.uuid4().hex[:12]
    admin = PostgresExecutor(PG_URL)
    try:
        await admin.query(f'CREATE SCHEMA "{schema}"')
    except SqlError as exc:
        pytest.fail(f"PostgreSQL test server is not usable: {exc}")
    executor = PostgresExecutor(PG_URL, server_settings={"search_path": schema})
    try:
        yield executor
    finally:
        await executor.aclose()
        await admin.query(f'DROP SCHEMA "{schema}" CASCADE')
        await admin.aclose()


@pytest_asyncio.fixture
async def store(pg):
    return ChatStore(pg, backend="postgres")


# ------------------------------------------------------------------------------- the statements themselves
def test_placeholders_are_numbered_outside_strings_and_comments():
    sql = "SELECT '?' AS q, a FROM t WHERE b = ? AND name = 'O''?' AND c = ? -- ?\n AND d = ? /* ? */ AND e = ?"
    assert numbered(sql) == ("SELECT '?' AS q, a FROM t WHERE b = $1 AND name = 'O''?' AND c = $2 -- ?\n"
                             " AND d = $3 /* ? */ AND e = $4")


def test_the_server_certificate_is_verified_unless_tls_is_explicitly_refused():
    for dsn in ("postgresql://u:p@db.example.com:5432/blackthorn",
                "postgresql://u:p@db.example.com:5432/blackthorn?sslmode=require",
                "postgresql://u:p@db.example.com:5432/blackthorn?sslmode=verify-full"):
        context = _tls_context(dsn)
        assert context.check_hostname is True and context.verify_mode == ssl.CERT_REQUIRED, dsn
    assert _tls_context("postgresql://u:p@db.example.com:5432/blackthorn?sslmode=disable") is None


def test_an_executor_without_a_connection_string_is_a_configuration_error():
    with pytest.raises(SqlError, match="BLACKTHORN_DATABASE_URL"):
        PostgresExecutor("  ")


def test_the_database_driver_is_an_opt_in_extra_that_a_deployment_installs_explicitly():
    """The default build does not carry the driver: a deployment on PostgreSQL installs the ``postgres`` extra.

    This repository keeps backend dependencies out of ``[all]`` on purpose, so nothing else downloads
    them, which also means the build of a PostgreSQL deployment has to ask for this one.
    """
    import tomllib
    from pathlib import Path

    from pm.extras import ANCHORS

    pyproject = tomllib.load((Path(__file__).resolve().parents[2] / "pyproject.toml").open("rb"))
    extras = pyproject["project"]["optional-dependencies"]
    assert extras["postgres"] == ["asyncpg==0.31.0"]
    assert "postgres" not in extras["all"] and not any("postgres" in d for d in extras["all"])
    assert "asyncpg" in ANCHORS["postgres"]


@needs_postgres
class TestSchema:
    async def test_every_table_and_index_is_created_and_the_columns_match_the_sqlite_schema(self, store, tmp_path):
        await store.ensure_schema()
        rows = await _schema(store)
        assert {"sessions", "messages", "state_meta", "hermes_memories"} <= {r["tbl"] for r in rows}
        reference = sqlite3.connect(tmp_path / "reference.db")       # what the SQLite backend creates
        for ddl in SQLITE_SCHEMA:
            reference.execute(ddl)
        for table, ddl in zip(("sessions", "messages", "state_meta", "hermes_memories"), SQLITE_SCHEMA):
            expected = [r[1] for r in reference.execute(f"PRAGMA table_info({table})")]
            assert [r["name"] for r in rows if r["tbl"] == table] == expected, table
        reference.close()
        indexes = {r["indexname"] for r in (await store.db.query(
            "SELECT indexname FROM pg_indexes WHERE schemaname = current_schema()")).rows}
        assert {"idx_sessions_source", "idx_messages_session", "idx_messages_uid"} <= indexes
        assert store._ready is True
        await store.ensure_schema()                      # a second start changes nothing and raises nothing
        assert [r["name"] for r in await _schema(store)] == [r["name"] for r in rows]

    async def test_times_are_64_bit_floats_so_message_order_survives(self, store):
        await store.ensure_schema()
        types = _columns(await _schema(store), "messages")
        assert types["timestamp"] == "double precision"
        assert _columns(await _schema(store), "sessions")["started_at"] == "double precision"
        turn = await store.begin_turn(None, "hello", model="m")
        rows = await store.db.query("SELECT role, timestamp FROM messages WHERE session_id = ? ORDER BY id", [turn["session_id"]])
        assert rows.rows[0]["role"] == "user" and rows.rows[1]["role"] == "assistant"
        assert rows.rows[1]["timestamp"] - rows.rows[0]["timestamp"] == pytest.approx(0.001, abs=1e-5)
        assert rows.rows[1]["timestamp"] > rows.rows[0]["timestamp"]

    async def test_a_table_that_predates_a_column_gains_it_with_the_postgresql_type(self, pg):
        await pg.batch([
            ("CREATE TABLE sessions (id TEXT PRIMARY KEY, source TEXT, started_at REAL)", ()),
            ("CREATE TABLE messages (id BIGSERIAL PRIMARY KEY, session_id TEXT, role TEXT, content TEXT)", ()),
        ])
        store = ChatStore(pg, backend="postgres")
        await store.ensure_schema()
        sessions, messages = _columns(await _schema(store), "sessions"), _columns(await _schema(store), "messages")
        for column in REQUIRED_SESSION_COLS:
            assert column in sessions, column
        for column in REQUIRED_MESSAGE_COLS:
            assert column in messages, column
        assert sessions["last_activity_at"] == "double precision"
        assert sessions["pinned"] == "integer"
        assert messages["token_count"] == "integer"
        assert "state_meta" in {r["tbl"] for r in await _schema(store)}


@needs_postgres
class TestConversations:
    async def test_a_conversation_is_written_read_listed_edited_and_deleted(self, store):
        turn = await store.begin_turn(None, "Tell me about Ibadan", model="groq/openai/gpt-oss-120b")
        assert turn["created"] is True and turn["history"] == []
        await store.update_assistant(turn["assistant_uid"], text="Ibadan is a city in Oyo State.",
                                     parts=[{"type": "text", "text": "Ibadan is a city in Oyo State."}],
                                     status="stop", tokens=42, ledger=[{"n": "run_command", "ok": True}])
        await store.finish_session_activity(turn["session_id"], tool_calls=1)

        session = await store.get_session(turn["session_id"])
        assert session["title"] == "Tell me about Ibadan" and session["message_count"] == 2
        assert session["model"] == "groq/openai/gpt-oss-120b"
        rows = (await store.db.query("SELECT tool_call_count FROM sessions WHERE id = ?", [turn["session_id"]])).rows
        assert rows[0]["tool_call_count"] == 1

        messages = await store.get_messages(turn["session_id"])
        assert [m["role"] for m in messages] == ["user", "assistant"]
        assert messages[0]["seq"] < messages[1]["seq"]
        assert messages[1]["status"] == "stop" and messages[1]["parts"][0]["text"] == "Ibadan is a city in Oyo State."
        stored = (await store.db.query("SELECT content, finish_reason, token_count, display_kind FROM messages WHERE message_uid = ?",
                                       [turn["assistant_uid"]])).rows[0]
        assert stored == {"content": "Ibadan is a city in Oyo State.", "finish_reason": "stop", "token_count": 42,
                          "display_kind": KIND}

        second = await store.begin_turn(None, "SECOND conversation", model="m")
        assert second["session_id"] != turn["session_id"]
        listed = await store.list_sessions()
        assert [s["id"] for s in listed[:2]] == [second["session_id"], turn["session_id"]]  # newest first
        assert {s["title"] for s in listed} >= {"Tell me about Ibadan", "SECOND conversation"}

        # Search keeps SQLite's case-insensitive behaviour on PostgreSQL.
        assert [s["id"] for s in await store.list_sessions(q="ibadan")] == [turn["session_id"]]
        assert [s["id"] for s in await store.list_sessions(q="second conversation")] == [second["session_id"]]
        assert [s["id"] for s in await store.list_sessions(q="a city in oyo")] == [turn["session_id"]]  # searches messages too

        renamed = await store.update_session(turn["session_id"], title="Home town", pinned=True)
        assert renamed["title"] == "Home town" and renamed["pinned"] is True
        assert [s["id"] for s in await store.list_sessions()] == [turn["session_id"], second["session_id"]]  # pinned first
        archived = await store.update_session(turn["session_id"], archived=True)
        assert archived["archived"] is True and archived["pinned"] is False
        assert [s["id"] for s in await store.list_sessions()] == [second["session_id"]]
        assert [s["id"] for s in await store.list_sessions(archived=True)] == [turn["session_id"]]
        with pytest.raises(NotFound):
            await store.update_session("no-such-session", title="x")
        with pytest.raises(ValueError):
            await store.update_session(turn["session_id"], title="   ")

        await store.delete_session(turn["session_id"])
        with pytest.raises(NotFound):
            await store.get_session(turn["session_id"])
        assert (await store.db.query("SELECT count(*) AS n FROM messages WHERE session_id = ?", [turn["session_id"]])).rows[0]["n"] == 0
        with pytest.raises(NotFound):
            await store.delete_session(turn["session_id"])

    async def test_a_second_turn_sees_the_first_including_what_its_tools_did(self, store):
        first = await store.begin_turn(None, "first", model="m")
        await store.update_assistant(first["assistant_uid"], text="ran it", parts=[{"type": "text", "text": "ran it"}],
                                     status="stop", ledger=[{"n": "run_command", "a": "ls", "ok": True, "s": "ok"}])
        second = await store.begin_turn(first["session_id"], "second", model="m")
        assert second["created"] is False
        assert [(t["role"], t["content"]) for t in second["turns"]] == [("user", "first"), ("assistant", "ran it")]
        assert second["turns"][1]["ledger"][0]["n"] == "run_command"
        assert (await store.get_session(first["session_id"]))["message_count"] == 4

    async def test_regeneration_replaces_the_answer_and_keeps_the_count_right(self, store):
        turn = await store.begin_turn(None, "question", model="m")
        await store.update_assistant(turn["assistant_uid"], text="first answer", parts=[{"type": "text", "text": "first answer"}], status="stop")
        again = await store.begin_regeneration(turn["session_id"], model="m")
        assert again["user_text"] == "question" and again["previous_attempt"]["content"] == "first answer"
        assert (await store.get_session(turn["session_id"]))["message_count"] == 2
        messages = await store.get_messages(turn["session_id"])
        assert [(m["role"], m["status"]) for m in messages] == [("user", ""), ("assistant", "streaming")]
        assert messages[0]["seq"] < messages[1]["seq"]
        with pytest.raises(NotFound):
            await store.begin_regeneration("missing", model="m")

    async def test_interrupted_answers_are_marked(self, store):
        turn = await store.begin_turn(None, "cut off", model="m")
        other = await store.begin_turn(None, "also cut off", model="m")
        assert await store.sweep_interrupted(turn["session_id"]) == 1
        assert await store.sweep_interrupted(turn["session_id"]) == 0
        assert await store.sweep_interrupted() == 1
        assert [m["status"] for m in await store.get_messages(other["session_id"])] == ["", "interrupted"]

    async def test_messages_of_another_product_are_invisible(self, store):
        await store.ensure_schema()
        await store.db.batch([
            ("INSERT INTO sessions (id, source, title, message_count) VALUES ('foreign', 'other-product', 'private', 2)", ()),
            ("INSERT INTO messages (session_id, role, content, active) VALUES ('foreign', 'user', 'secret', 1)", ()),
        ])
        assert await store.list_sessions() == []
        with pytest.raises(NotFound):
            await store.get_session("foreign")
        with pytest.raises(NotFound):
            await store.delete_session("foreign")
        assert await store.search_session_messages("secret") == []
        assert (await store.db.query("SELECT count(*) AS n FROM sessions WHERE id = 'foreign'")).rows[0]["n"] == 1


@needs_postgres
class TestTransactionsAndConcurrency:
    async def test_a_batch_is_one_transaction(self, store):
        await store.ensure_schema()
        with pytest.raises(SqlError, match="no such column|does not exist"):
            await store.db.batch([
                ("INSERT INTO state_meta (key, value) VALUES ('kept', 'yes')", ()),
                ("INSERT INTO state_meta (no_such_column, value) VALUES ('x', 'y')", ()),
            ])
        assert await store.get_setting("kept") == ""            # the first statement was rolled back too
        await store.db.batch([("INSERT INTO state_meta (key, value) VALUES ('kept', 'yes')", ())])
        assert await store.get_setting("kept") == "yes"

    async def test_a_statement_the_server_refuses_is_reported_not_resent(self, store):
        with pytest.raises(SqlError, match="does not exist") as caught:
            await store.db.query("UPDATE messages SET finish_reason = 'x' WHERE no_such_column = ?", ["v"])
        assert "connection failed" not in str(caught.value)
        assert (await store.db.query("SELECT 1 AS one")).rows == [{"one": 1}]   # the pool is still usable

    async def test_parallel_turns_each_keep_their_own_order(self, store):
        turns = await asyncio.gather(*(store.begin_turn(None, f"message {i}", model="m") for i in range(10)))
        assert len({t["session_id"] for t in turns}) == 10
        for turn in turns:
            session = await store.get_session(turn["session_id"])
            assert session["message_count"] == 2
            rows = (await store.db.query("SELECT id, role FROM messages WHERE session_id = ? ORDER BY id", [turn["session_id"]])).rows
            assert [r["role"] for r in rows] == ["user", "assistant"]
        ids = (await store.db.query("SELECT id FROM messages ORDER BY id")).rows
        assert len({r["id"] for r in ids}) == 20 and [r["id"] for r in ids] == sorted(r["id"] for r in ids)


@needs_postgres
class TestSettingsAndMemory:
    async def test_settings_and_task_state_round_trip(self, store):
        await store.ensure_schema()
        await store.set_setting("groq_api_keys", '[{"id": "k1"}]')
        await store.set_setting("groq_api_keys", '[{"id": "k1"}, {"id": "k2"}]')      # a second save replaces
        assert await store.get_setting("groq_api_keys") == '[{"id": "k1"}, {"id": "k2"}]'
        assert await store.get_setting("never-set") == ""
        await store.save_task_state("s1", [{"title": "step", "status": "done"}], "the goal")
        state = await store.load_task_state("s1")
        assert state == {"goal": "the goal", "todos": [{"title": "step", "status": "done"}]}
        await store.set_setting("bt_todo:legacy", '[{"title": "old"}]')
        assert (await store.load_task_state("legacy"))["todos"] == [{"title": "old"}]
        await store.delete_setting("groq_api_keys")
        assert await store.get_setting("groq_api_keys") == ""

    async def test_search_treats_wildcards_as_text_and_escapes_quotes(self, store):
        turn = await store.begin_turn(None, "progress is 100% done; a_b is an identifier. It's O'Brien's file", model="m")
        await store.update_assistant(turn["assistant_uid"], text="nothing here", parts=[{"type": "text", "text": "nothing here"}], status="stop")
        text = "progress is 100% done; a_b is an identifier. It's O'Brien's file"
        assert [r["content"] for r in await store.search_session_messages("100%")] == [text]
        assert [r["content"] for r in await store.search_session_messages("o'brien")] == [text]       # case-insensitive too
        assert await store.search_session_messages("%") == []                       # a lone wildcard is not "everything"
        assert len(await store.search_session_messages("a_b")) == 1                  # the underscore is literal
        assert await store.search_session_messages("zzz") == []
        assert len(await store.search_session_messages("O'Brien")) == 1
        assert [r["session_id"] for r in await store.search_session_messages("progress", session_id=turn["session_id"])] == [turn["session_id"]]
        assert await store.search_session_messages("progress", session_id="other") == []

    async def test_memories_are_shared_by_table_but_scoped_to_this_product(self, store):
        await store.ensure_schema()
        await store.db.batch([
            ("INSERT INTO hermes_memories (id, target, content, user_id, session_id, importance, updated_at) "
             "VALUES ('x', 'memory', 'private note of another profile', 'someone-else', '', 0.9, 1)", ()),
            ("INSERT INTO hermes_memories (id, target, content, user_id, session_id, importance, updated_at) "
             "VALUES ('y', 'memory', 'global note', 'default', '', 0.5, 1)", ()),
        ])
        assert await store.list_memories() == ["global note"]
        await store.add_memory("blackthorn's own note")
        assert await store.list_memories() == ["blackthorn's own note", "global note"]   # most important first
