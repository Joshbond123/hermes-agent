"""Move Blackthorn's data from Cloudflare D1 to PostgreSQL, and prove that every row arrived.

    python -m blackthorn.migrate --from-dump d1_export.sql --dry-run
    python -m blackthorn.migrate --from-dump d1_export.sql --to "$BLACKTHORN_DATABASE_URL" [--schema NAME]

The source is a D1 export (``POST .../d1/database/<id>/export`` with ``output_format=file``): a
consistent snapshot and, unlike the query API, not subject to the daily read limit. The export is
plain SQLite, so it is loaded into a temporary SQLite database and read with the ordinary executor.

Only the four tables Blackthorn's store uses are carried over: ``sessions``, ``messages``,
``state_meta`` (settings and the owner's password hash) and ``hermes_memories``. Other tables in the
same D1 database belong to other Hermes components and are left where they are. Rows are upserted, so
the command can be run again on a later export; message ids are kept and the id sequence is moved past
them, so a new message can never collide with a migrated one. Afterwards every migrated row is read
back and compared with its source, and the command fails if any differs. Nothing from the data is
printed: the report holds table names, column names and counts.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sqlite3
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from .sql import PostgresExecutor, SqlError, SqliteExecutor
from .store import ChatStore

TABLES = ("sessions", "messages", "state_meta", "hermes_memories")
KEY: Dict[str, str] = {"sessions": "id", "messages": "id", "state_meta": "key", "hermes_memories": "id"}
UPSERT = ("sessions", "messages", "hermes_memories")  # tables with a primary key to upsert on
FLOAT_TYPES = ("double precision", "real", "numeric")
INT_TYPES = ("integer", "bigint", "smallint")


def load_dump(dump: Path, workdir: Path) -> Path:
    """A D1 export as an ordinary SQLite database file."""
    path = workdir / "d1_export.sqlite3"
    db = sqlite3.connect(path)
    try:
        db.executescript(dump.read_text(encoding="utf-8"))
        db.commit()
    finally:
        db.close()
    os.chmod(path, 0o600)
    return path


async def _source_columns(source: SqliteExecutor, table: str) -> List[str]:
    return [r["name"] for r in (await source.query(f"PRAGMA table_info({table})")).rows]


async def _target_columns(target: PostgresExecutor, table: str) -> Dict[str, str]:
    rows = await target.query(
        "SELECT column_name AS name, data_type AS kind FROM information_schema.columns "
        "WHERE table_schema = current_schema() AND table_name = ?", [table])
    return {r["name"]: r["kind"] for r in rows.rows}


def _convert(value: Any, kind: str) -> Any:
    """A SQLite value as the type of its PostgreSQL column (the driver encodes strictly)."""
    if value is None:
        return None
    if kind in INT_TYPES:
        return int(value)
    if kind in FLOAT_TYPES:
        return float(value)
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value if isinstance(value, str) else str(value)


async def _read(source: SqliteExecutor, table: str, columns: Sequence[str]) -> List[Dict[str, Any]]:
    return (await source.query(f"SELECT {', '.join(columns)} FROM {table}")).rows


async def copy_table(source: SqliteExecutor, target: PostgresExecutor, table: str) -> Dict[str, Any]:
    """Upsert one table. Returns what it did — counts and column names — never what the rows hold."""
    source_cols = await _source_columns(source, table)
    kinds = await _target_columns(target, table)
    columns = [c for c in source_cols if c in kinds]
    report: Dict[str, Any] = {"table": table, "columns": len(columns),
                              "not_carried": [c for c in source_cols if c not in kinds]}
    if not columns:
        report["rows"] = 0
        return report
    rows = await _read(source, table, columns)
    marks = ", ".join("?" * len(columns))
    statements = []
    if table in UPSERT:
        key = KEY[table]
        changes = ", ".join(f"{c} = EXCLUDED.{c}" for c in columns if c != key)
        sql = f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({marks}) ON CONFLICT ({key}) DO UPDATE SET {changes}"
        statements = [(sql, [_convert(row[c], kinds[c]) for c in columns]) for row in rows]
    else:
        # state_meta has no unique constraint: the store itself replaces a key by delete + insert.
        key = KEY[table]
        for row in rows:
            statements.append((f"DELETE FROM {table} WHERE {key} = ?", [_convert(row[key], kinds[key])]))
            statements.append((f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({marks})",
                               [_convert(row[c], kinds[c]) for c in columns]))
    for start in range(0, len(statements), 500):  # a few hundred statements per transaction
        await target.batch(statements[start:start + 500])
    report["rows"] = len(rows)
    return report


async def fix_sequence(target: PostgresExecutor, table: str) -> None:
    """Rows keep their ids, so new rows must take ids after the migrated ones."""
    top = (await target.query(f"SELECT COALESCE(MAX(id), 0) AS top FROM {table}")).rows[0]["top"]
    if top:
        await target.query("SELECT setval(pg_get_serial_sequence(?, 'id'), ?)", [table, int(top)])


async def verify(source: SqliteExecutor, target: PostgresExecutor, table: str) -> List[str]:
    """Read every migrated row back. Returns a description of each difference, without values."""
    kinds = await _target_columns(target, table)
    columns = [c for c in await _source_columns(source, table) if c in kinds]
    key = KEY[table]
    wanted = {row[key]: row for row in await _read(source, table, columns)}
    stored = {row[key]: row for row in await _read(target, table, columns)}
    problems: List[str] = []
    for ident, row in wanted.items():
        other = stored.get(ident)
        if other is None:
            problems.append(f"{table}: a row is missing after the copy")
            continue
        problems += [f"{table}.{c}: a value differs after the copy"
                     for c in columns if _convert(row[c], kinds[c]) != other[c]]
    if len(problems) > 20:
        problems = problems[:20] + [f"{table}: {len(problems) - 20} more differences"]
    return problems


async def migrate(source_path: Path, url: str, *, schema: Optional[str] = None, dry_run: bool = False) -> Dict[str, Any]:
    """Copy the four tables and verify them. The report's ``problems`` lists every difference."""
    target = PostgresExecutor(url, server_settings={"search_path": schema} if schema else None) if url else None
    source = SqliteExecutor(str(source_path))
    out: Dict[str, Any] = {"tables": [], "problems": [], "dry_run": dry_run}
    try:
        for table in TABLES:
            if dry_run:
                cols = await _source_columns(source, table)
                kinds = await _target_columns(target, table) if target else {}
                out["tables"].append({"table": table, "rows": len(await _read(source, table, cols)), "columns": len(cols),
                                      "not_carried": [c for c in cols if kinds and c not in kinds],
                                      "new_table": bool(target) and not kinds})
                continue
            if table == "sessions":  # the application's own schema code creates what is missing
                await ChatStore(target, backend="postgres").ensure_schema()
            report = await copy_table(source, target, table)
            out["tables"].append(report)
        if dry_run:
            return out
        await fix_sequence(target, "messages")
        for table in TABLES:
            out["problems"] += await verify(source, target, table)
        out["target_rows"] = {t["table"]: (await target.query(f"SELECT count(*) AS n FROM {t['table']}")).rows[0]["n"]
                              for t in out["tables"]}
        return out
    finally:
        if target is not None:
            await target.aclose()
        await source.aclose()


def _print_report(out: Dict[str, Any]) -> None:
    for table in out["tables"]:
        line = f"{table['table']:16s} {table['rows']:6d} rows, {table['columns']} columns"
        if not out["dry_run"]:
            line += f"   target now holds {out['target_rows'][table['table']]}"
        print(line)
        if table.get("new_table"):
            print(f"{'':17s}(a new table on the target)")
        if table.get("not_carried"):
            print(f"{'':17s}columns of the source not carried over: {', '.join(table['not_carried'])}")
    if out["problems"]:
        print("\nDIFFERENCES AFTER THE COPY:", file=sys.stderr)
        for problem in out["problems"]:
            print("  " + problem, file=sys.stderr)
    elif not out["dry_run"]:
        print("\nEvery migrated row was read back from PostgreSQL and equals its source.")


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Move Blackthorn's data from a D1 export to PostgreSQL.")
    parser.add_argument("--from-dump", required=True, type=Path, help="a D1 export (.sql), as its export endpoint produces")
    parser.add_argument("--to", help="PostgreSQL connection string (default: BLACKTHORN_DATABASE_URL)")
    parser.add_argument("--schema", help="a PostgreSQL schema other than the default")
    parser.add_argument("--dry-run", action="store_true", help="report what would be copied; write nothing")
    args = parser.parse_args(argv)
    url = args.to or os.environ.get("BLACKTHORN_DATABASE_URL", "")
    if not url and not args.dry_run:
        parser.error("--to or BLACKTHORN_DATABASE_URL is required")
    with tempfile.TemporaryDirectory(prefix="blackthorn-migrate-") as work:
        try:
            path = load_dump(args.from_dump, Path(work))
            out = asyncio.run(migrate(path, url, schema=args.schema, dry_run=args.dry_run))
        except (SqlError, sqlite3.Error, OSError) as exc:
            print(f"migration failed: {str(exc)[:300]}", file=sys.stderr)
            return 1
    _print_report(out)
    return 1 if out["problems"] else 0


if __name__ == "__main__":
    sys.exit(main())
