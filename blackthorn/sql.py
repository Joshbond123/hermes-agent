"""Tiny async SQL layer with three interchangeable executors.

* ``D1Executor``        — Cloudflare D1 over its REST API.
* ``PostgresExecutor``  — PostgreSQL through asyncpg (the managed database on hostless.cloud).
* ``SqliteExecutor``    — stdlib sqlite3 in a worker thread (tests / local development).

All speak the same dialect subset, so the store's SQL is written once.
"""

from __future__ import annotations

import asyncio
import json
import logging
import ssl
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


def numbered(sql: str) -> str:
    """The store's ``?`` placeholders as PostgreSQL's ``$1 .. $n``.

    Placeholders inside string literals, quoted identifiers and comments are left alone: a question
    mark that is data must never become a parameter.
    """
    out: List[str] = []
    count = 0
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
        elif ch == "?":
            count += 1
            out.append(f"${count}")
            i += 1
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def _tls_context(dsn: str) -> Optional[ssl.SSLContext]:
    """TLS with the server's certificate and host name verified.

    ``sslmode=require``, the default in hosted connection strings, encrypts but accepts any
    certificate, so a machine on the network path could read the database password and every
    stored conversation. Only an explicit ``sslmode=disable`` opts out of TLS.
    """
    mode = (parse_qs(urlsplit(dsn).query).get("sslmode") or [""])[-1].lower()
    if mode in ("disable", "allow"):
        return None
    context = ssl.create_default_context(ssl.Purpose.SERVER_AUTH)
    try:
        import certifi  # the sealed runtime's own CA bundle; absent on some interpreters

        context.load_verify_locations(cafile=certifi.where())
    except Exception:  # noqa: BLE001 - the interpreter's default roots remain in use
        pass
    return context


def _changes(status: str) -> int:
    """Rows affected, from PostgreSQL's command tag (``UPDATE 3``, ``INSERT 0 1``)."""
    try:
        return max(0, int(status.rsplit(" ", 1)[-1]))
    except (AttributeError, IndexError, ValueError):
        return 0


def _asyncpg() -> Any:
    """asyncpg is an optional dependency: only the PostgreSQL backend needs it."""
    try:
        import asyncpg
    except ImportError as exc:
        raise SqlError("PostgreSQL storage needs the asyncpg package (install the postgres extra)") from exc
    return asyncpg


class PostgresExecutor:
    """PostgreSQL through asyncpg, lazily pooled.

    ``batch`` is one transaction, as on the other executors. The pool is created on first use rather
    than in the constructor, so a database that is unreachable at startup is retried on the next
    request instead of taking the process down. Only connection-level failures are retried (once,
    on a fresh connection): a statement the server refused, or that timed out with its outcome
    unknown, is reported and never re-sent. A connection lost inside a transaction has rolled that
    transaction back. ``statement_cache_size=0`` keeps it working through PgBouncer in
    transaction-pooling mode, where a named prepared statement does not survive the pooled server
    connection.
    """

    _READS = ("SELECT", "WITH", "VALUES", "SHOW", "EXPLAIN")

    def __init__(self, dsn: str, *, min_size: int = 1, max_size: int = 4, timeout: float = 25.0,
                 server_settings: Optional[Dict[str, str]] = None):
        if not (dsn or "").strip():
            raise SqlError("PostgreSQL is not configured (BLACKTHORN_DATABASE_URL)")
        self._dsn = dsn.strip()
        self._min_size = max(0, int(min_size))
        self._max_size = max(self._min_size, int(max_size))
        self._timeout = timeout
        self._server_settings = dict(server_settings or {})  # session parameters sent at connect
        self._ssl = _tls_context(self._dsn)
        self._pool: Any = None
        self._lock = asyncio.Lock()

    async def _connect(self) -> Any:
        async with self._lock:
            if self._pool is None or self._pool.is_closing():
                asyncpg = _asyncpg()
                try:
                    self._pool = await asyncpg.create_pool(
                        dsn=self._dsn, ssl=self._ssl, min_size=self._min_size, max_size=self._max_size,
                        timeout=self._timeout, command_timeout=self._timeout, statement_cache_size=0,
                        server_settings=self._server_settings)
                except Exception as exc:  # noqa: BLE001 - any failure to reach the database is a storage error
                    raise SqlError(f"PostgreSQL connection failed: {str(exc).splitlines()[0][:200]}") from exc
            return self._pool

    async def _execute(self, conn: Any, sql: str, params: Sequence[Any]) -> Result:
        text = numbered(sql)
        args = list(params)
        if text.lstrip()[:8].upper().startswith(self._READS):
            rows = await conn.fetch(text, *args)
            return Result(rows=[dict(row) for row in rows])
        status = await conn.execute(text, *args)
        return Result(changes=_changes(status))

    async def _run(self, statements: Sequence[Statement], transactional: bool) -> List[Result]:
        asyncpg = _asyncpg()
        last: Optional[BaseException] = None
        for attempt in range(2):
            pool = conn = None
            try:
                pool = await self._connect()
                conn = await pool.acquire()
                if transactional:
                    async with conn.transaction():
                        return [await self._execute(conn, sql, params) for sql, params in statements]
                return [await self._execute(conn, sql, params) for sql, params in statements]
            except TimeoutError as exc:
                # The server may or may not have applied it: never re-sent.
                raise SqlError(f"PostgreSQL statement timed out: {str(exc)[:200]}") from exc
            except (asyncpg.PostgresConnectionError, asyncpg.InterfaceError, OSError) as exc:
                # The connection failed. In this driver's hierarchy the connection errors are
                # PostgresError subclasses too, so they are classified before everything else.
                last = exc
                if attempt == 1:
                    break
                await asyncio.sleep(0.2)
            except Exception as exc:  # noqa: BLE001 - refused by the server, or a bad parameter
                raise SqlError(str(exc).splitlines()[0][:300]) from exc
            finally:
                if conn is not None and pool is not None:
                    try:
                        await pool.release(conn)
                    except Exception:  # noqa: BLE001 - a dead connection is simply dropped
                        pass
        raise SqlError(f"PostgreSQL connection failed: {str(last).splitlines()[0][:200] if last else 'unavailable'}")

    async def query(self, sql: str, params: Sequence[Any] = ()) -> Result:
        return (await self._run([(sql, params)], False))[0]

    async def batch(self, statements: Sequence[Statement]) -> List[Result]:
        if not statements:
            return []
        return await self._run(list(statements), True)

    async def aclose(self) -> None:
        pool, self._pool = self._pool, None
        if pool is not None:
            await pool.close()


def dumps(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
