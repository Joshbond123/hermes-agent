"""Tiny async SQL layer with three interchangeable executors.

* ``D1Executor``     — Cloudflare D1 over its REST API.
* ``TursoExecutor``  — Turso Cloud (libSQL) over its HTTP interface.
* ``SqliteExecutor`` — stdlib sqlite3 in a worker thread (tests / local development).

All three are SQLite, so the store's SQL is written once.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import math
import sqlite3
import threading
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple
from urllib.parse import parse_qs, urlsplit

import httpx

log = logging.getLogger("blackthorn.sql")

Statement = Tuple[str, Sequence[Any]]


@dataclass
class Result:
    rows: List[Dict[str, Any]] = field(default_factory=list)
    last_row_id: int = 0
    changes: int = 0


class SqlError(RuntimeError):
    pass


class D1Executor:
    """Cloudflare D1 REST executor with a pooled keep-alive client and bounded retries."""

    def __init__(self, account_id: str, database_id: str, token: str, *, timeout: float = 25.0,
                 client: Optional[httpx.AsyncClient] = None, base_url: str = "https://api.cloudflare.com/client/v4"):
        if not (account_id and database_id and token):
            raise SqlError("Cloudflare D1 credentials are not configured (CLOUDFLARE_* environment variables)")
        self._url = f"{base_url}/accounts/{account_id}/d1/database/{database_id}/query"
        self._token = token
        self._timeout = timeout
        self._client = client
        self._owns_client = client is None

    def _http(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(self._timeout, connect=10.0),
                limits=httpx.Limits(max_keepalive_connections=8, keepalive_expiry=30.0),
            )
            self._owns_client = True
        return self._client

    async def _post(self, body: Dict[str, Any]) -> Dict[str, Any]:
        last: Optional[Exception] = None
        for attempt in range(3):
            try:
                resp = await self._http().post(
                    self._url, json=body,
                    headers={"Authorization": f"Bearer {self._token}", "Content-Type": "application/json"},
                )
                if resp.status_code in (429, 500, 502, 503, 504):
                    raise SqlError(f"D1 HTTP {resp.status_code}")
                if resp.status_code >= 400:
                    detail = resp.text[:300]
                    raise SqlError(f"D1 HTTP {resp.status_code}: {detail}")
                data = resp.json()
                if not data.get("success"):
                    raise SqlError(f"D1 error: {data.get('errors')}")
                return data
            except (httpx.TransportError, SqlError) as exc:
                last = exc
                transient = isinstance(exc, httpx.TransportError) or "HTTP 4" not in str(exc) or "HTTP 429" in str(exc)
                if attempt == 2 or not transient:
                    break
                await asyncio.sleep(0.4 * (attempt + 1))
        raise SqlError(str(last) if last else "D1 request failed")

    @staticmethod
    def _result(entry: Dict[str, Any]) -> Result:
        meta = entry.get("meta") or {}
        return Result(rows=list(entry.get("results") or []), last_row_id=int(meta.get("last_row_id") or 0),
                      changes=int(meta.get("changes") or 0))

    async def query(self, sql: str, params: Sequence[Any] = ()) -> Result:
        data = await self._post({"sql": sql, "params": list(params)})
        results = data.get("result") or []
        return self._result(results[0]) if results else Result()

    async def batch(self, statements: Sequence[Statement]) -> List[Result]:
        if not statements:
            return []
        body = {"batch": [{"sql": s, "params": list(p)} for s, p in statements]}
        data = await self._post(body)
        return [self._result(r) for r in (data.get("result") or [])]

    async def aclose(self) -> None:
        if self._client is not None and self._owns_client and not self._client.is_closed:
            await self._client.aclose()


def _turso_address(url: str) -> Tuple[str, str]:
    """``(HTTPS base address, token written in the address)`` for a Turso database.

    Turso prints its address as ``libsql://`` (newer databases as ``turso://``); the HTTP interface is the
    same host over HTTPS. A token given inside the address (``?authToken=``) is accepted so the
    connection string from Turso's own output works as it is. Plain ``http://`` is refused: the token
    and every stored conversation would travel unencrypted.
    """
    parts = urlsplit(url.strip())
    if parts.scheme.lower() not in ("https", "libsql", "turso"):
        raise SqlError("The Turso address must start with libsql://, turso:// or https:// (BLACKTHORN_DATABASE_URL)")
    host = parts.netloc
    if not host or any(ch in host for ch in "/?#@"):
        raise SqlError("The Turso address has no host name (BLACKTHORN_DATABASE_URL)")
    token = (parse_qs(parts.query).get("authToken") or [""])[0]
    return f"https://{host}{parts.path.rstrip('/')}", token


def _arg(value: Any) -> Dict[str, Any]:
    """One bound value in the interface's typed form."""
    if value is None:
        return {"type": "null"}
    if isinstance(value, bool):  # before int: SQLite has no boolean
        return {"type": "integer", "value": "1" if value else "0"}
    if isinstance(value, int):
        return {"type": "integer", "value": str(value)}  # as text: a 64-bit value must not pass through a float
    if isinstance(value, float):
        if value != value:
            return {"type": "null"}  # not a number, which SQLite stores as NULL
        if value in (float("inf"), float("-inf")):
            raise SqlError("A number to store is not finite")
        return {"type": "float", "value": value}  # a JSON number: the interface refuses text here
    if isinstance(value, str):
        return {"type": "text", "value": value}
    if isinstance(value, (bytes, bytearray, memoryview)):
        return {"type": "blob", "base64": base64.b64encode(bytes(value)).decode("ascii")}
    raise SqlError(f"A value of type {type(value).__name__} cannot be stored")


def _value(cell: Dict[str, Any]) -> Any:
    """One column value from a row, as the Python value SQLite would have returned."""
    if not isinstance(cell, dict):
        raise SqlError(f"Turso returned a value in a form that is not understood ({type(cell).__name__}); nothing was read")
    kind = cell.get("type")
    if kind == "null":
        return None
    if kind == "integer":
        return int(cell["value"])
    if kind == "float":
        return float(cell["value"])
    if kind == "text":
        return cell["value"]
    if kind == "blob":
        # Turso sends base64 without the padding that a value whose length is not a multiple of
        # three needs (one byte arrives as "AQ"), so the padding is put back before decoding.
        text = cell.get("base64") or ""
        return base64.b64decode(text + "=" * (-len(text) % 4))
    raise SqlError(f"The database returned a value of an unknown type ({kind})")


def _with_placeholders(sql: str, literal, params: Sequence[Any]) -> str:
    """``sql`` with each ``?`` outside string literals, quoted names and comments replaced.

    ``literal(value)`` returns the text to write in place of the placeholder for a parameter that
    must not be bound, or ``None`` to keep the ``?`` for it. Parameters are consumed in order.
    """
    out: List[str] = []
    index = 0
    i, length = 0, len(sql)
    while i < length:
        ch = sql[i]
        if ch == "'" or ch == '"':
            j = i + 1
            while j < length:
                if sql[j] == ch:
                    if j + 1 < length and sql[j + 1] == ch:  # a doubled quote is an escaped quote
                        j += 2
                        continue
                    break
                j += 1
            out.append(sql[i:j + 1])
            i = j + 1
        elif sql.startswith("--", i):
            j = sql.find("\n", i)
            j = length if j < 0 else j
            out.append(sql[i:j])
            i = j
        elif sql.startswith("/*", i):
            j = sql.find("*/", i + 2)
            j = length - 2 if j < 0 else j
            out.append(sql[i:j + 2])
            i = j + 2
        elif ch == "?" and index < len(params):
            text = literal(params[index])
            out.append(text if text is not None else "?")
            index += 1
            i += 1
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def _sqlite_error(error: Dict[str, Any]) -> SqlError:
    """A statement the database refused. Its text names the constraint or the table, never a value."""
    message = str((error or {}).get("message") or "SQLite error")[:300]
    code = (error or {}).get("code")
    return SqlError(message if not code else f"{message} [{code}]")


class TursoExecutor:
    """Turso Cloud over its HTTP interface: the same SQLite statements as D1, sent as one request.

    Every call is one HTTPS request that carries the statements and a ``close``, so no connection is
    left open and any process may serve any request. ``batch`` is a real transaction: the statements
    are sent after ``BEGIN`` on one connection, and the answer decides whether that connection is
    told to ``COMMIT`` or ``ROLLBACK``. (Turso's own "batch" request is not atomic: a statement that
    fails does not undo the ones before it, which was measured on the service.) If the process or
    the connection goes missing in between, the server rolls the open transaction back when it closes
    the idle connection.

    Values travel with their type, so 64-bit integers and binary content arrive unchanged. A
    statement the database refused is reported and never re-sent. A request is repeated only when
    the server certainly did not act on it (no connection could be made, or it answered that it is
    busy); a request that was sent and not answered is reported with its outcome unknown.
    """

    _CLOSE = {"type": "close"}

    def __init__(self, url: str, token: str = "", *, timeout: float = 25.0,
                 client: Optional[httpx.AsyncClient] = None):
        self._url, embedded = _turso_address(url)
        self._token = (token or "").strip() or embedded
        if not self._token:
            raise SqlError("Turso is not configured (BLACKTHORN_DATABASE_TOKEN)")
        self._timeout = timeout
        self._client = client
        self._owns_client = client is None

    def _http(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(self._timeout, connect=10.0),
                limits=httpx.Limits(max_keepalive_connections=8, keepalive_expiry=30.0),
            )
            self._owns_client = True
        return self._client

    def _detail(self, text: str) -> str:
        """The service's own words, shortened, with the access token removed if it ever appears."""
        return text.replace(self._token, "<token>")[:200] if self._token else text[:200]

    async def _post(self, body: Dict[str, Any]) -> Dict[str, Any]:
        last: Optional[Exception] = None
        for attempt in range(3):
            try:
                resp = await self._http().post(
                    f"{self._url}/v2/pipeline", json=body,
                    headers={"Authorization": f"Bearer {self._token}", "Content-Type": "application/json"},
                )
            except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as exc:
                last = exc  # no connection was made, so nothing reached the database
            except httpx.TransportError as exc:
                raise SqlError(f"Turso did not answer; the statement's outcome is unknown ({type(exc).__name__})") from exc
            else:
                if resp.status_code in (429, 503):
                    last = SqlError(f"Turso HTTP {resp.status_code}")  # busy: the request was not processed
                elif resp.status_code >= 400:
                    raise SqlError(f"Turso HTTP {resp.status_code}: {self._detail(resp.text)}")
                else:
                    data = resp.json()
                    if isinstance(data, dict) and isinstance(data.get("results"), list):
                        return data
                    detail = data.get("error") if isinstance(data, dict) else data
                    raise SqlError(f"Turso error: {self._detail(str(detail))}")
            if attempt == 2:
                break
            await asyncio.sleep(0.4 * (attempt + 1))
        raise SqlError(str(last) if last else "Turso request failed")

    @staticmethod
    def _statement(sql: str, params: Sequence[Sequence[Any] | Any]) -> Dict[str, Any]:
        """A statement with its bound values, each one exactly as it was given.

        A float is not sent as a bound number: Turso reads that with one digit less than it was
        given (1791246624.4936373 arrives as 1791246624.493637), which was measured on the service,
        and its number parser for literals in the statement is not exact for every value either.
        So a float is sent as what it is: an integer times a power of two. Both are integers, which
        travel exactly, ``power(2.0, E)`` is exact for every exponent a float can have (measured for
        all of them), and the single multiplication is exact because the product is the value
        itself. A float that is not a number stays a bound NULL, which is how SQLite stores it.
        """
        if not params:
            return {"sql": sql}
        args: List[Dict[str, Any]] = []

        def encode(value: Any) -> Optional[str]:
            if not isinstance(value, float):
                args.append(_arg(value))
                return None
            if value != value:
                args.append({"type": "null"})
                return None
            if value in (float("inf"), float("-inf")):
                raise SqlError("A number to store is not finite")
            if value == 0.0:
                return repr(value)  # 0.0 or -0.0: the sign is kept
            mantissa, exponent = math.frexp(value)  # value = mantissa * 2 ** exponent, mantissa in [0.5, 1)
            power = max(exponent - 53, -1074)  # the smallest power a float can be scaled by
            whole = int(math.ldexp(value, -power))  # an integer below 2 ** 53: exact
            args.append({"type": "integer", "value": str(whole)})
            args.append({"type": "integer", "value": str(power)})
            return "CAST(? AS REAL) * power(2.0, ?)"

        given = len(params)
        if _with_placeholders(sql, lambda value: "\x00", [None] * (given + 1)).count("\x00") != given:
            # The database would refuse a count mismatch with a message about the wrong statement.
            raise SqlError(f"a statement has {_with_placeholders(sql, lambda value: chr(0), [None] * (given + 1)).count(chr(0))}"
                           f" value marker(s) and was given {given} value(s)")
        sql = _with_placeholders(sql, encode, params)
        markers = _with_placeholders(sql, lambda value: "\x00", [None] * (len(args) + 1)).count("\x00")
        if markers != len(args):  # cannot happen: every marker written above carries one value
            raise SqlError(f"a statement has {markers} value marker(s) and was given {len(args)} value(s)")
        return {"sql": sql, "args": args}

    @staticmethod
    def _result(result: Dict[str, Any]) -> Result:
        names = [column.get("name") if isinstance(column, dict) else None for column in result.get("cols") or []]
        rows = [dict(zip(names, (_value(cell) for cell in row))) for row in result.get("rows") or []]
        row_id = result.get("last_insert_rowid")
        return Result(rows=rows, last_row_id=int(row_id) if row_id is not None else 0,
                      changes=int(result.get("affected_row_count") or 0))

    def _outcome(self, entry: Dict[str, Any]) -> Result:
        if entry.get("type") != "ok":
            raise _sqlite_error(entry.get("error") or {})
        return self._result(entry["response"]["result"])

    async def query(self, sql: str, params: Sequence[Any] = ()) -> Result:
        data = await self._post({"requests": [{"type": "execute", "stmt": self._statement(sql, params)}, self._CLOSE]})
        return self._outcome(data["results"][0])

    async def batch(self, statements: Sequence[Statement]) -> List[Result]:
        if not statements:
            return []
        requests: List[Dict[str, Any]] = [{"type": "execute", "stmt": {"sql": "BEGIN"}}]
        requests += [{"type": "execute", "stmt": self._statement(sql, params)} for sql, params in statements]
        data = await self._post({"requests": requests})  # left open: the answer names the connection
        results = data["results"]
        baton = data.get("baton")
        if len(results) != len(requests) or not baton:
            # What ran cannot be told apart here. Nothing is committed: the server rolls the open
            # transaction back when it closes the connection for idleness.
            raise SqlError("Turso gave an incomplete answer for a batch; nothing was committed")
        failed = next((entry for entry in results if entry.get("type") != "ok"), None)
        closing = "ROLLBACK" if failed is not None else "COMMIT"
        end = await self._post({"baton": baton, "requests": [
            {"type": "execute", "stmt": {"sql": closing}}, self._CLOSE]})
        if end["results"][0].get("type") != "ok" and closing == "COMMIT":
            # Not committed unless the server said so. A second connection cannot see it; the next
            # attempt on a new connection would meet the lock of the first, which then rolls back.
            raise SqlError("Turso did not confirm the commit; the batch was not committed")
        if failed is not None:
            raise _sqlite_error(failed.get("error") or {})
        return [self._result(entry["response"]["result"]) for entry in results[1:]]

    async def aclose(self) -> None:
        if self._client is not None and self._owns_client and not self._client.is_closed:
            await self._client.aclose()


class SqliteExecutor:
    """sqlite3 behind a lock, executed in a thread so the event loop never blocks."""

    def __init__(self, path: str = ":memory:"):
        self._conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.Lock()

    def _run(self, statements: Sequence[Statement], transactional: bool) -> List[Result]:
        out: List[Result] = []
        with self._lock:
            try:
                if transactional:
                    self._conn.execute("BEGIN")
                for sql, params in statements:
                    cur = self._conn.execute(sql, list(params))
                    rows = [dict(r) for r in cur.fetchall()] if cur.description else []
                    out.append(Result(rows=rows, last_row_id=cur.lastrowid or 0, changes=max(cur.rowcount, 0)))
                if transactional:
                    self._conn.execute("COMMIT")
            except Exception as exc:
                if transactional:
                    try:
                        self._conn.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
                raise SqlError(str(exc)) from exc
        return out

    async def query(self, sql: str, params: Sequence[Any] = ()) -> Result:
        return (await asyncio.to_thread(self._run, [(sql, params)], False))[0]

    async def batch(self, statements: Sequence[Statement]) -> List[Result]:
        if not statements:
            return []
        return await asyncio.to_thread(self._run, list(statements), True)

    async def aclose(self) -> None:
        with self._lock:
            self._conn.close()


def dumps(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
