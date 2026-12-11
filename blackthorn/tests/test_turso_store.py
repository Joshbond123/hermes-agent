"""Turso storage: the requests Blackthorn sends and what it makes of the answers, checked without the
network against a fake of Turso's interface; and, when ``BLACKTHORN_TEST_TURSO_URL`` and
``BLACKTHORN_TEST_TURSO_TOKEN`` name a real database, the same things on Turso itself.

The fake follows what was measured on the service (2026-12-10): one pipeline request carries the
statements; a refused statement comes back inside a successful HTTP answer; a transaction is
``BEGIN`` on one connection (the answer names it), then ``COMMIT`` or ``ROLLBACK`` on that same
connection; a bound float loses a digit, which is why the executor does not send one.
"""
import base64
import json
import math
import os
import struct
import uuid

import httpx
import pytest
import pytest_asyncio

from blackthorn.sql import SqlError, TursoExecutor, _arg, _value, _with_placeholders
from blackthorn.store import ChatStore

ADDRESS = "libsql://db-example.turso.io"
TOKEN = "secret-database-token-0123456789"
URL = os.environ.get("BLACKTHORN_TEST_TURSO_URL", "").strip()
KEY = os.environ.get("BLACKTHORN_TEST_TURSO_TOKEN", "").strip()
needs_turso = pytest.mark.skipif(
    not (URL and KEY),
    reason="set BLACKTHORN_TEST_TURSO_URL and BLACKTHORN_TEST_TURSO_TOKEN to a Turso database to run these")


def cell(value):
    """One cell as Turso sends it: a typed object, integers as text, blobs as base64."""
    if value is None:
        return {"type": "null"}
    if isinstance(value, bool):
        return {"type": "integer", "value": "1" if value else "0"}
    if isinstance(value, int):
        return {"type": "integer", "value": str(value)}
    if isinstance(value, float):
        return {"type": "float", "value": value}
    if isinstance(value, (bytes, bytearray)):
        return {"type": "blob", "base64": base64.b64encode(bytes(value)).decode("ascii")}
    return {"type": "text", "value": str(value)}


def ok_result(rows=(), names=(), changes=0, row_id=None):
    """A result the way Turso sends one."""
    return {"cols": [{"name": name} for name in names], "rows": [[cell(v) for v in row] for row in rows],
            "affected_row_count": changes, "last_insert_rowid": row_id}


def ok(result):
    return {"type": "ok", "response": {"type": "execute", "result": result}}


def error(message, code="SQLITE_ERROR"):
    return {"type": "error", "error": {"message": message, "code": code}}


class FakeTurso:
    """Answers the way Turso does, and remembers every request."""

    def __init__(self):
        self.requests: list = []
        self.pipelines: list = []
        self.baton = "connection-1"
        self.refused: dict = {}      # the start of a statement -> the refusal's text
        self.announce: dict = {}     # the start of a statement -> its result
        self.fail_next: list = []    # ("connect" | "timeout" | "status", code) before the next answer
        self.end_answer: dict = ok(ok_result())

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.fail_next:
            kind, code = self.fail_next.pop(0)
            if kind == "connect":
                raise httpx.ConnectError("no connection", request=request)
            if kind == "timeout":
                raise httpx.ReadTimeout("no answer", request=request)
            return httpx.Response(int(code), text="busy")
        body = json.loads(request.content)
        steps = body["requests"]
        self.pipelines.append(steps)
        if body.get("baton"):
            # The end of a transaction: it must go to the connection that began it.
            assert body["baton"] == self.baton, "the end of a transaction must go to its own connection"
            answered = [self.end_answer if step.get("stmt", {}).get("sql") in ("COMMIT", "ROLLBACK")
                        else self._answer(step) for step in steps]
            return httpx.Response(200, json={"baton": None, "base_url": None, "results": answered})
        if steps[0].get("stmt", {}).get("sql") == "BEGIN":
            # An open transaction: every statement is answered, and the answer names the connection.
            return httpx.Response(200, json={"baton": self.baton, "base_url": None,
                                             "results": [self._answer(step) for step in steps]})
        return httpx.Response(200, json={"baton": None, "base_url": None,
                                         "results": [self._answer(step) for step in steps]})

    def _answer(self, step):
        sql = step.get("stmt", {}).get("sql", "")
        for start, message in self.refused.items():
            if sql.startswith(start):
                return error(message)
        for start, result in self.announce.items():
            if sql.startswith(start):
                return ok(result)
        return ok(ok_result())

    def executor(self, token=TOKEN) -> TursoExecutor:
        return TursoExecutor(ADDRESS, token, client=httpx.AsyncClient(transport=httpx.MockTransport(self.handler)))

    def sql_of(self, index: int) -> list:
        return [step.get("stmt", {}).get("sql") for step in self.pipelines[index]]


def bits(value: float) -> bytes:
    return struct.pack("<d", value)


# ------------------------------------------------------------------------- one statement


async def test_a_query_is_one_request_with_the_statement_its_values_and_a_close():
    fake = FakeTurso()
    fake.announce["SELECT"] = ok_result([[1, "x"]], names=("a", "b"))
    result = await fake.executor().query("SELECT ? AS a, ? AS b", [1, "x"])
    assert result.rows == [{"a": 1, "b": "x"}] and result.changes == 0
    (request,) = fake.requests
    assert str(request.url) == "https://db-example.turso.io/v2/pipeline"
    assert request.headers["authorization"] == f"Bearer {TOKEN}"
    body = json.loads(request.content)
    assert [step["type"] for step in body["requests"]] == ["execute", "close"], "nothing is left open"
    assert body["requests"][0]["stmt"] == {
        "sql": "SELECT ? AS a, ? AS b",
        "args": [{"type": "integer", "value": "1"}, {"type": "text", "value": "x"}]}


async def test_values_travel_with_their_type_and_come_back_as_they_were():
    fake = FakeTurso()
    fake.announce["SELECT"] = ok_result([[2 ** 53 + 1, 0.1, "héllo 😀", b"\x00\x01\x02", None]],
                                        names=("i", "f", "t", "b", "n"))
    row = (await fake.executor().query("SELECT i, f, t, b, n")).rows[0]
    assert row == {"i": 2 ** 53 + 1, "f": 0.1, "t": "héllo 😀", "b": b"\x00\x01\x02", "n": None}
    assert [type(row[name]) for name in ("i", "f", "t", "b", "n")] == [int, float, str, bytes, type(None)]
    assert _arg(None) == {"type": "null"}
    assert _arg(True) == {"type": "integer", "value": "1"} and _arg(False) == {"type": "integer", "value": "0"}
    assert _arg(-7) == {"type": "integer", "value": "-7"}
    assert _arg(bytearray(b"\xff")) == {"type": "blob", "base64": "/w=="}
    assert _arg("it's") == {"type": "text", "value": "it's"}
    with pytest.raises(SqlError, match="cannot be stored"):
        _arg({"not": "a value"})
    # Turso sends blob values without their base64 padding; every length must still decode.
    for data in (b"", b"\x01", b"\x00\xff", b"\x00\xff\x10", b"abcd", b"abcde"):
        padded = base64.b64encode(data).decode("ascii")
        assert _value({"type": "blob", "base64": padded.rstrip("=")}) == data, data
    with pytest.raises(SqlError, match="unknown type"):
        _value({"type": "decimal", "value": "1"})
    with pytest.raises(SqlError, match=r"not understood \(str\)"):
        _value("1")


async def test_changes_and_the_last_row_id_are_read_from_the_answer():
    fake = FakeTurso()
    fake.announce["INSERT"] = ok_result(changes=1, row_id="41")
    result = await fake.executor().query("INSERT INTO t (a) VALUES (?)", [5])
    assert result.last_row_id == 41 and result.changes == 1 and result.rows == []


async def test_a_float_is_sent_as_an_exact_product_of_two_integers():
    fake = FakeTurso()
    value = 1791246624.4936373
    await fake.executor().query("UPDATE messages SET timestamp = ? WHERE id = ?", [value, 7])
    statement = fake.pipelines[0][0]["stmt"]
    assert statement["sql"] == "UPDATE messages SET timestamp = CAST(? AS REAL) * power(2.0, ?) WHERE id = ?"
    whole, power = (int(arg["value"]) for arg in statement["args"][:2])
    assert bits(math.ldexp(float(whole), power)) == bits(value) and abs(whole) < 2 ** 53
    assert statement["args"][2] == {"type": "integer", "value": "7"}
    built = TursoExecutor._statement("SELECT ?", [5e-324])
    assert (int(built["args"][1]["value"]), bits(math.ldexp(float(built["args"][0]["value"]), -1074))) == (-1074, bits(5e-324))
    built = TursoExecutor._statement("SELECT ?", [1.7976931348623157e308])
    assert bits(math.ldexp(float(built["args"][0]["value"]), int(built["args"][1]["value"]))) == bits(1.7976931348623157e308)
    assert TursoExecutor._statement("SELECT ?, ?", [0.0, -0.0]) == {"sql": "SELECT 0.0, -0.0", "args": []}
    assert TursoExecutor._statement("SELECT ?", [float("nan")]) == {"sql": "SELECT ?", "args": [{"type": "null"}]}
    with pytest.raises(SqlError, match="not finite"):
        TursoExecutor._statement("SELECT ?", [float("inf")])


async def test_markers_inside_text_names_and_comments_are_not_values():
    sql = "UPDATE t SET a = ?, b = 'x?y', c = \"q?z\", d = ? /* ? */ -- ?\n WHERE e = ?"
    out = _with_placeholders(sql, lambda value: "2.5" if isinstance(value, float) else None, [1, 2.5, 3])
    assert out == "UPDATE t SET a = ?, b = 'x?y', c = \"q?z\", d = 2.5 /* ? */ -- ?\n WHERE e = ?"
    with pytest.raises(SqlError, match=r"3 value marker\(s\) and was given 2"):
        TursoExecutor._statement("SELECT ?, ?, ?", [1, 2])
    with pytest.raises(SqlError, match=r"1 value marker\(s\) and was given 2"):
        TursoExecutor._statement("SELECT ?", [1, 2])


async def test_a_refused_statement_is_reported_once_with_the_databases_words_and_never_resent():
    fake = FakeTurso()
    fake.refused["INSERT"] = "SQLite error: UNIQUE constraint failed: messages.message_uid"
    with pytest.raises(SqlError, match=r"UNIQUE constraint failed: messages\.message_uid \[SQLITE_ERROR\]"):
        await fake.executor().query("INSERT INTO messages (message_uid) VALUES (?)", ["m-1"])
    assert len(fake.requests) == 1, "a statement the database refused is not sent again"


async def test_a_refused_token_is_reported_without_the_token_and_without_a_retry():
    fake = FakeTurso()
    fake.fail_next.append(("status", "401"))
    with pytest.raises(SqlError, match="Turso HTTP 401") as raised:
        await fake.executor().query("SELECT 1")
    assert TOKEN not in str(raised.value) and len(fake.requests) == 1


async def test_a_busy_service_is_asked_again_a_lost_answer_is_not():
    fake = FakeTurso()
    fake.fail_next += [("connect", None), ("connect", None)]
    assert (await fake.executor().query("SELECT 1")).rows == []
    assert len(fake.requests) == 3, "two refusals that touched nothing, then the answer"

    fake = FakeTurso()
    fake.fail_next += [("connect", None)] * 3
    with pytest.raises(SqlError):
        await fake.executor().query("SELECT 1")
    assert len(fake.requests) == 3, "it gives up after three attempts"

    fake = FakeTurso()
    fake.fail_next += [("connect", None), ("status", "503")]
    assert (await fake.executor().query("SELECT 1")).rows == [] and len(fake.requests) == 3

    fake = FakeTurso()
    fake.fail_next.append(("timeout", None))
    with pytest.raises(SqlError, match="outcome is unknown"):
        await fake.executor().query("UPDATE sessions SET title = 'x'")
    assert len(fake.requests) == 1, "a statement that may have run is never sent twice"

    fake = FakeTurso()
    fake.fail_next.append(("status", "500"))
    with pytest.raises(SqlError, match="Turso HTTP 500"):
        await fake.executor().query("SELECT 1")
    assert len(fake.requests) == 1


async def test_an_answer_that_cannot_be_read_is_an_error_not_a_result():
    fake = FakeTurso()
    db = fake.executor()
    db._client = httpx.AsyncClient(transport=httpx.MockTransport(
        lambda request: httpx.Response(200, json={"error": "JSON parse error"})))
    with pytest.raises(SqlError, match="Turso error: JSON parse error"):
        await db.query("SELECT 1")


# ------------------------------------------------------------------------- a transaction


async def test_a_batch_is_one_transaction_committed_on_the_connection_that_began_it():
    fake = FakeTurso()
    fake.announce["INSERT"] = ok_result(changes=1, row_id="7")
    fake.announce["SELECT count"] = ok_result([[9]], names=("n",))
    results = await fake.executor().batch([
        ("INSERT INTO messages (content) VALUES (?)", ["hello"]),
        ("INSERT INTO messages (content) VALUES (?)", ["again"]),
        ("SELECT count(*) AS n FROM messages", []),
    ])
    assert [(r.changes, r.last_row_id) for r in results[:2]] == [(1, 7), (1, 7)]
    assert results[2].rows == [{"n": 9}]
    assert len(fake.requests) == 2, "one request begins the transaction, one ends it"
    assert fake.sql_of(0) == ["BEGIN", "INSERT INTO messages (content) VALUES (?)",
                              "INSERT INTO messages (content) VALUES (?)",
                              "SELECT count(*) AS n FROM messages"], "nothing is closed while it is open"
    assert fake.pipelines[0][1]["stmt"]["args"] == [{"type": "text", "value": "hello"}]
    assert "baton" not in json.loads(fake.requests[0].content)
    end = json.loads(fake.requests[1].content)
    assert end["baton"] == "connection-1" and [s.get("stmt", {}).get("sql") for s in end["requests"]] == ["COMMIT", None]
    assert [s["type"] for s in end["requests"]] == ["execute", "close"]


async def test_a_batch_with_a_refused_statement_is_rolled_back_as_a_whole():
    fake = FakeTurso()
    fake.refused["INSERT INTO probe (k) VALUES (1)"] = "SQLite error: UNIQUE constraint failed: probe.k"
    with pytest.raises(SqlError, match=r"UNIQUE constraint failed: probe\.k"):
        await fake.executor().batch([("INSERT INTO probe (k) VALUES (?)", [10]),
                                     ("INSERT INTO probe (k) VALUES (1)", []),
                                     ("INSERT INTO probe (k) VALUES (?)", [11])])
    assert len(fake.requests) == 2
    end = json.loads(fake.requests[1].content)
    assert [s.get("stmt", {}).get("sql") for s in end["requests"]] == ["ROLLBACK", None], \
        "a refused statement undoes the whole batch"
    assert not any(sql == "COMMIT" for pipeline in fake.pipelines for sql in
                   [step.get("stmt", {}).get("sql") for step in pipeline])


async def test_an_unconfirmed_commit_is_reported_as_not_committed():
    fake = FakeTurso()
    fake.end_answer = error("SQLite error: disk I/O error")
    with pytest.raises(SqlError, match="did not confirm the commit"):
        await fake.executor().batch([("INSERT INTO probe (k) VALUES (?)", [1])])
    assert len(fake.requests) == 2 and fake.sql_of(1)[0] == "COMMIT", "the commit was asked for and not confirmed"


async def test_an_incomplete_answer_for_a_batch_commits_nothing():
    fake = FakeTurso()
    db = fake.executor()

    def truncated(request):
        fake.requests.append(request)
        return httpx.Response(200, json={"baton": "connection-1", "base_url": None, "results": [ok(ok_result())]})

    db._client = httpx.AsyncClient(transport=httpx.MockTransport(truncated))
    with pytest.raises(SqlError, match="incomplete answer"):
        await db.batch([("INSERT INTO probe (k) VALUES (?)", [1]), ("INSERT INTO probe (k) VALUES (?)", [2])])
    assert len(fake.requests) == 1, "nothing is committed on an answer that cannot be trusted"


async def test_an_empty_batch_is_no_request():
    fake = FakeTurso()
    assert await fake.executor().batch([]) == [] and fake.requests == []


# ------------------------------------------------------------------------- the address and the token


async def test_the_address_forms_turso_prints_are_accepted_and_nothing_unencrypted():
    assert TursoExecutor("https://db-example.turso.io", TOKEN)._url == "https://db-example.turso.io"
    assert TursoExecutor("https://db-example.turso.io/", TOKEN)._url == "https://db-example.turso.io"
    embedded = TursoExecutor("libsql://db-example.turso.io?authToken=from-the-address")
    assert embedded._url == "https://db-example.turso.io" and embedded._token == "from-the-address"
    assert TursoExecutor("turso://db-example.turso.io", "given")._token == "given"
    with pytest.raises(SqlError, match="BLACKTHORN_DATABASE_TOKEN"):
        TursoExecutor("https://db-example.turso.io", "  ")
    for refused in ("http://db-example.turso.io", "db-example.turso.io", "/tmp/x.db", ""):
        with pytest.raises(SqlError, match="BLACKTHORN_DATABASE_URL"):
            TursoExecutor(refused, TOKEN), "a token must never travel without encryption"


async def test_the_token_is_removed_from_the_services_own_words():
    fake = FakeTurso()
    db = TursoExecutor(ADDRESS, TOKEN, client=httpx.AsyncClient(transport=httpx.MockTransport(
        lambda request: httpx.Response(403, text=f"not allowed for {TOKEN}"))))
    with pytest.raises(SqlError, match="not allowed for <token>") as raised:
        await db.query("SELECT 1")
    assert TOKEN not in str(raised.value)


# ------------------------------------------------------------------------- on Turso itself


@pytest_asyncio.fixture
async def live():
    """A real executor on the test database; what this test wrote is removed afterwards."""
    db = TursoExecutor(URL, KEY)
    tag = "bt-test-" + uuid.uuid4().hex[:10]
    try:
        yield db, tag
    finally:
        for sql in ("DELETE FROM messages WHERE session_id = ?", "DELETE FROM sessions WHERE id = ?",
                    "DELETE FROM hermes_memories WHERE session_id = ?"):
            await db.query(sql, [tag])
        await db.query("DROP TABLE IF EXISTS bt_test_probe")
        for n in range(1, 10):
            await db.query(f"DROP TABLE IF EXISTS bt_test_blob_{n}")
        await db.aclose()


@needs_turso
async def test_on_turso_values_come_back_exactly_and_a_failed_batch_leaves_nothing(live):
    db, tag = live
    values = [2 ** 53 + 1, 0.1, 1791246624.4936373, -0.0, 5e-324, "héllo 😀 ' \" ? \n", b"\x00\x01\xff", None]
    blobs = [bytes(range(n)) for n in range(1, 10)]   # every length around a base64 padding boundary
    await db.query("CREATE TABLE IF NOT EXISTS bt_test_probe (id INTEGER PRIMARY KEY, big INTEGER, small REAL, "
                   "ts REAL, zero REAL, tiny REAL, note TEXT, data BLOB, missing TEXT)")
    await db.query("DELETE FROM bt_test_probe")
    await db.batch([("INSERT INTO bt_test_probe (big, small, ts, zero, tiny, note, data, missing) "
                     "VALUES (?, ?, ?, ?, ?, ?, ?, ?)", values)])
    row = (await db.query("SELECT big, small, ts, zero, tiny, note, data, missing FROM bt_test_probe")).rows[0]
    assert [row["big"], row["small"], row["ts"], row["zero"], row["tiny"], row["note"], row["data"],
            row["missing"]] == values
    assert bits(row["ts"]) == bits(1791246624.4936373) and bits(row["tiny"]) == bits(5e-324)
    assert [type(row[name]) for name in ("big", "small", "ts", "note", "data", "missing")] == [
        int, float, float, str, bytes, type(None)]

    # A blob of every length decodes exactly as it was written.
    await db.batch([(f"CREATE TABLE IF NOT EXISTS bt_test_blob_{n} (id INTEGER PRIMARY KEY, data BLOB)", []) for n in range(1, 10)])
    for n, data in enumerate(blobs, start=1):
        await db.query(f"DELETE FROM bt_test_blob_{n}")
        await db.query(f"INSERT INTO bt_test_blob_{n} (data) VALUES (?)", [data])
        assert (await db.query(f"SELECT data FROM bt_test_blob_{n}")).rows[0]["data"] == data, len(data)

    before = (await db.query("SELECT count(*) AS n FROM bt_test_probe")).rows[0]["n"]
    with pytest.raises(SqlError, match="UNIQUE constraint failed"):
        await db.batch([("INSERT INTO bt_test_probe (big) VALUES (?)", [1]),
                        ("INSERT INTO bt_test_probe (id, big) VALUES (1, 2)", []),
                        ("INSERT INTO bt_test_probe (big) VALUES (?)", [3])])
    after = (await db.query("SELECT count(*) AS n FROM bt_test_probe")).rows[0]["n"]
    assert before == after, "a transaction with a refused statement is rolled back as a whole"


@needs_turso
async def test_on_turso_the_store_saves_a_turn_that_another_connection_reads(live):
    db, tag = live
    store = ChatStore(db, backend="turso")
    await store.ensure_schema()
    index = (await db.query("SELECT name FROM sqlite_master WHERE type = 'index' AND name = 'idx_messages_uid'")).rows
    assert index, "the index every streamed save depends on exists"
    turn = await store.begin_turn(None, "Remember this on Turso", model="test/model")
    tag = turn["session_id"]
    assert turn["created"] is True and turn["history"] == []
    await store.update_assistant(turn["assistant_uid"], text="Kept.", parts=[{"t": "text", "text": "Kept."}],
                                status="stop")
    await store.save_todos(tag, [{"step": "one", "status": "done"}])
    await store.set_setting(f"{tag}:setting", "kept")

    # A store on a connection of its own, as a second process would have: all of it was committed.
    other = ChatStore(TursoExecutor(URL, KEY), backend="turso")
    try:
        messages = await other.get_messages(tag)
        assert [(m["role"], m["content"], m["status"]) for m in messages] == [
            ("user", "Remember this on Turso", ""), ("assistant", "Kept.", "stop")]
        listed = {s["id"]: s for s in await other.list_sessions(q="remember this on turso")}
        assert listed[tag]["message_count"] == 2 and listed[tag]["title"] == "Remember this on Turso"
        assert await other.load_todos(tag) == [{"step": "one", "status": "done"}]
        assert await other.get_setting(f"{tag}:setting") == "kept"
        second = await other.begin_turn(tag, "And continue", model="test/model")
        assert [m["content"] for m in second["history"]] == ["Remember this on Turso", "Kept."], \
            "the turn before is the history"
        after = await other.get_messages(tag, limit=500)
        assert len(after) == 4 and len({m["id"] for m in after}) == 4
    finally:
        await other.db.aclose()


@needs_turso
async def test_on_turso_the_store_creates_what_a_new_database_lacks(live):
    db, tag = live
    await ChatStore(db, backend="turso").ensure_schema()
    tables = {r["name"] for r in (await db.query("SELECT name FROM sqlite_master WHERE type = 'table'")).rows}
    assert {"sessions", "messages", "state_meta", "hermes_memories"} <= tables
    for table, wanted in (("sessions", {"title", "pinned", "archived", "last_activity_at"}),
                          ("messages", {"message_uid", "display_kind", "display_metadata", "finish_reason"})):
        have = {r["name"] for r in (await db.query(f"PRAGMA table_info({table})")).rows}
        assert wanted <= have, f"{table} lacks {wanted - have}"


@needs_turso
async def test_on_turso_a_refused_token_is_an_error_that_names_no_token():
    db = TursoExecutor(URL, "this-token-is-not-valid-for-the-database")
    try:
        with pytest.raises(SqlError, match="Turso HTTP 400: .*InvalidToken") as raised:
            await db.query("SELECT 1")
        assert "this-token-is-not-valid" not in str(raised.value)
    finally:
        await db.aclose()


@pytest.mark.parametrize("value", [0.0, -0.0, 0.1, 1 / 3, 1791246624.4936373, 1e16, 5e-324,
                                   1.7976931348623157e308, struct.unpack("<d", bytes.fromhex("3fd5555555555555"))[0]])
def test_every_float_is_written_as_two_integers_whose_product_is_that_float(value):
    statement = TursoExecutor._statement("SELECT ?", [value])
    if value == 0.0:
        assert statement["sql"] == "SELECT " + repr(value) and statement["args"] == []
        return
    whole, power = int(statement["args"][0]["value"]), int(statement["args"][1]["value"])
    assert abs(whole) < 2 ** 53 and -1074 <= power <= 1024
    assert bits(math.ldexp(float(whole), power)) == bits(value)
