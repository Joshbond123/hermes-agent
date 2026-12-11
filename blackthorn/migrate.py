"""Move the Cloudflare D1 database to Turso, and prove that every row arrived.

    python -m blackthorn.migrate --from-dump d1_export.sql --dry-run
    python -m blackthorn.migrate --from-dump d1_export.sql --to "$BLACKTHORN_DATABASE_URL" --token "$TOKEN"

The source is a D1 export (``POST .../d1/database/<id>/export`` with ``output_format=file``): a
consistent snapshot and, unlike the query API, not subject to the daily read limit. The export is
plain SQLite, so it is loaded into a temporary SQLite file and read with the ordinary executor.

Turso is SQLite as well, so the database moves as it is. Every table is created on Turso with the
export's own definition, every column of every table is copied (not only those Blackthorn's store
names), rows keep their ids, and the id counters of tables that use ``AUTOINCREMENT`` are carried
over, so a new row can never reuse an id the old database had issued. Indexes, views and triggers
are created from the export too. D1's internal bookkeeping table (``_cf_KV``) is not data and is
left behind.

Rows are upserted by primary key where a table has one; a table without one is replaced by the
export's content. The command can therefore be run again on a later export. Afterwards every table
is read back and compared with its source, row for row, and the command fails if any row is missing
or differs. Nothing from the data is printed: the report holds table names, column names, counts
and, for a row that differs, its key.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import os
import sqlite3
import sys
import tempfile
from collections import Counter
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from .sql import SqlError, SqliteExecutor, TursoExecutor
from .store import ChatStore

# D1's own table for internal bookkeeping. It is not the user's data.
LEFT_BEHIND = ("_cf_KV",)
# One transaction carries at most this many statements, or this many characters of values, so that
# a batch of long messages stays well inside what one request may hold.
MAX_STATEMENTS = 300
MAX_CHARACTERS = 3_000_000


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


def _q(name: str) -> str:
    """An identifier quoted, as the store quotes nothing else: table and column names come from the export."""
    return '"' + name.replace('"', '""') + '"'


async def objects(source: SqliteExecutor) -> List[Dict[str, Any]]:
    """Everything the export defines, in the order it defines it."""
    rows = (await source.query("SELECT type, name, tbl_name, sql FROM sqlite_master WHERE sql IS NOT NULL ORDER BY rowid")).rows
    return [row for row in rows if row["name"] not in LEFT_BEHIND and not row["name"].startswith("sqlite_")]


async def columns(db: Any, table: str) -> List[Dict[str, Any]]:
    return (await db.query(f"PRAGMA table_info({_q(table)})")).rows


def _primary_key(cols: Sequence[Dict[str, Any]]) -> List[str]:
    return [c["name"] for c in sorted((c for c in cols if c.get("pk")), key=lambda c: c["pk"])]


async def _create_object(target: TursoExecutor, sql: str) -> bool:
    """Run one ``CREATE`` from the export. Returns whether it created something new."""
    try:
        await target.query(sql)
        return True
    except SqlError as exc:
        if "already exists" in str(exc).lower():
            return False
        raise


async def _add_missing_columns(target: TursoExecutor, table: str, cols: Sequence[Dict[str, Any]]) -> List[str]:
    """Columns of the export that a table created earlier on Turso does not have yet."""
    have = {c["name"] for c in await columns(target, table)}
    added: List[str] = []
    for col in cols:
        if col["name"] in have:
            continue
        kind = (col.get("type") or "").strip() or "TEXT"
        default = col.get("dflt_value")
        clause = f"{_q(col['name'])} {kind}" + (f" DEFAULT {default}" if default is not None else "")
        await target.query(f"ALTER TABLE {_q(table)} ADD COLUMN {clause}")
        added.append(col["name"])
    return added


def _chunks(statements: List[Any]) -> List[List[Any]]:
    """Statements grouped into transactions of a bounded count and size."""
    out: List[List[Any]] = []
    current: List[Any] = []
    size = 0
    for statement in statements:
        length = sum(len(str(value)) for value in statement[1]) + len(statement[0])
        if current and (len(current) >= MAX_STATEMENTS or size + length > MAX_CHARACTERS):
            out.append(current)
            current, size = [], 0
        current.append(statement)
        size += length
    if current:
        out.append(current)
    return out


async def copy_table(source: SqliteExecutor, target: TursoExecutor, table: str) -> Dict[str, Any]:
    """Copy one table. Returns what it did — counts and column names — never what the rows hold."""
    cols = await columns(source, table)
    names = [c["name"] for c in cols]
    key = _primary_key(cols)
    rows = (await source.query(f"SELECT {', '.join(_q(n) for n in names)} FROM {_q(table)}")).rows
    marks = ", ".join("?" * len(names))
    columns_sql = ", ".join(_q(n) for n in names)
    statements: List[Any] = []
    if key:
        changes = ", ".join(f"{_q(n)} = excluded.{_q(n)}" for n in names if n not in key)
        conflict = ", ".join(_q(n) for n in key)
        if changes:
            sql = (f"INSERT INTO {_q(table)} ({columns_sql}) VALUES ({marks}) "
                   f"ON CONFLICT ({conflict}) DO UPDATE SET {changes}")
        else:  # every column is part of the key: the row is already there
            sql = f"INSERT INTO {_q(table)} ({columns_sql}) VALUES ({marks}) ON CONFLICT ({conflict}) DO NOTHING"
        statements = [(sql, [row[n] for n in names]) for row in rows]
    else:
        # No key to upsert on: the table takes the export's content. The store replaces a setting
        # the same way (delete, then insert).
        await target.query(f"DELETE FROM {_q(table)}")
        sql = f"INSERT INTO {_q(table)} ({columns_sql}) VALUES ({marks})"
        statements = [(sql, [row[n] for n in names]) for row in rows]
    for chunk in _chunks(statements):
        await target.batch(chunk)
    return {"table": table, "rows": len(rows), "columns": len(names), "key": key}


def _canonical(value: Any) -> Any:
    """A value with its SQLite type, so that ``1`` and ``'1'`` are never taken for the same value."""
    if value is None:
        return None
    if isinstance(value, bool):
        return ["i", str(int(value))]
    if isinstance(value, int):
        return ["i", str(value)]
    if isinstance(value, float):
        return ["f", repr(value)]
    if isinstance(value, (bytes, bytearray, memoryview)):
        return ["b", base64.b64encode(bytes(value)).decode("ascii")]
    return ["t", str(value)]


def _fingerprint(row: Dict[str, Any], names: Sequence[str]) -> str:
    return json.dumps([_canonical(row[name]) for name in names], ensure_ascii=False)


async def verify(source: SqliteExecutor, target: TursoExecutor, table: str) -> List[str]:
    """Read every row of the table back from Turso. Returns a description of each difference."""
    names = [c["name"] for c in await columns(source, table)]
    key = _primary_key(await columns(source, table))
    select = f"SELECT {', '.join(_q(n) for n in names)} FROM {_q(table)}"
    wanted = [row async for row in _rows(source, select)]
    stored = [row async for row in _rows(target, select)]
    if len(wanted) != len(stored):
        return [f"{table}: the source holds {len(wanted)} rows and Turso holds {len(stored)}"]
    missing = Counter(_fingerprint(row, names) for row in wanted)
    extra = Counter(_fingerprint(row, names) for row in stored)
    gone, foreign = missing - extra, extra - missing
    if not gone and not foreign:
        return []
    problems = [f"{table}: {sum(gone.values())} row(s) of the source are missing or differ after the copy"]
    if foreign:
        problems.append(f"{table}: {sum(foreign.values())} row(s) on Turso are not in the source")
    if key:  # name the rows, by key only, never by content
        differing = {tuple(tuple(_canonical(row[name])) for name in key) for row in wanted
                     if missing[_fingerprint(row, names)] > extra[_fingerprint(row, names)]}
        shown = ", ".join("/".join(str(part[1]) for part in k) for k in sorted(differing)[:5])
        problems.append(f"{table}: differing keys: {shown}")
    return problems


async def _rows(db: Any, select: str):
    rows = (await db.query(select)).rows
    for row in rows:
        yield row


async def carry_counters(source: SqliteExecutor, target: TursoExecutor) -> List[str]:
    """The id counters of tables that use AUTOINCREMENT: a new row takes an id after every old one."""
    carried: List[str] = []
    try:
        counters = (await source.query("SELECT name, seq FROM sqlite_sequence")).rows
    except SqlError:  # no table in the export uses AUTOINCREMENT
        return carried
    for row in counters:
        present = (await target.query("SELECT seq FROM sqlite_sequence WHERE name = ?", [row["name"]])).rows
        if present:
            await target.query("UPDATE sqlite_sequence SET seq = ? WHERE name = ?", [int(row["seq"]), row["name"]])
        else:
            await target.query("INSERT INTO sqlite_sequence (name, seq) VALUES (?, ?)", [row["name"], int(row["seq"])])
        carried.append(row["name"])
    return carried


async def migrate(source_path: Path, url: str = "", token: str = "", *, dry_run: bool = False) -> Dict[str, Any]:
    """Copy the database and verify it. The report's ``problems`` lists every difference."""
    target = TursoExecutor(url, token) if url else None
    source = SqliteExecutor(str(source_path))
    out: Dict[str, Any] = {"tables": [], "others": [], "problems": [], "dry_run": dry_run}
    try:
        everything = await objects(source)
        out["left_behind"] = [row["name"] for row in
                              (await source.query("SELECT name FROM sqlite_master WHERE type = 'table'")).rows
                              if row["name"] in LEFT_BEHIND]
        for obj in (o for o in everything if o["type"] == "table"):
            table = obj["name"]
            cols = await columns(source, table)
            count = (await source.query(f"SELECT count(*) AS n FROM {_q(table)}")).rows[0]["n"]
            if dry_run:
                out["tables"].append({"table": table, "rows": count, "columns": len(cols), "key": _primary_key(cols)})
                continue
            created = await _create_object(target, obj["sql"])
            added = await _add_missing_columns(target, table, cols)
            report = await copy_table(source, target, table)
            report.update(created=created, added_columns=added)
            out["tables"].append(report)
        for obj in (o for o in everything if o["type"] != "table"):
            if dry_run:
                out["others"].append({"kind": obj["type"], "name": obj["name"]})
                continue
            created = await _create_object(target, obj["sql"])
            out["others"].append({"kind": obj["type"], "name": obj["name"], "created": created})
        if dry_run:
            return out
        # The application's own checks come last: the columns and indexes its store relies on.
        await ChatStore(target, backend="turso").ensure_schema()
        out["counters"] = await carry_counters(source, target)
        for entry in out["tables"]:
            entry["target_rows"] = (await target.query(f"SELECT count(*) AS n FROM {_q(entry['table'])}")).rows[0]["n"]
            out["problems"] += await verify(source, target, entry["table"])
        return out
    finally:
        if target is not None:
            await target.aclose()
        await source.aclose()


def _print_report(out: Dict[str, Any]) -> None:
    for table in out["tables"]:
        line = f"{table['table']:26s} {table['rows']:6d} rows, {table['columns']} columns"
        if not out["dry_run"]:
            line += f"   Turso now holds {table['target_rows']}"
        print(line)
        notes = []
        if table.get("created"):
            notes.append("table created from the export's definition")
        if table.get("added_columns"):
            notes.append(f"columns added: {', '.join(table['added_columns'])}")
        if notes:
            print(f"{'':27s}({' ; '.join(notes)})")
    if out.get("others"):
        print(f"{'':26s} plus {len(out['others'])} index(es), view(s) and trigger(s) from the export")
    if out.get("counters"):
        print(f"{'':26s}id counters carried over for: {', '.join(out['counters'])}")
    if out.get("left_behind"):
        print(f"{'':26s}not copied (D1's own bookkeeping, not data): {', '.join(out['left_behind'])}")
    if out["problems"]:
        print("\nDIFFERENCES AFTER THE COPY:", file=sys.stderr)
        for problem in out["problems"]:
            print("  " + problem, file=sys.stderr)
    elif not out["dry_run"]:
        print("\nEvery row of every table was read back from Turso and equals its source.")


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Move the Cloudflare D1 database to Turso.")
    parser.add_argument("--from-dump", required=True, type=Path, help="a D1 export (.sql), as its export endpoint produces")
    parser.add_argument("--to", help="Turso database address (default: BLACKTHORN_DATABASE_URL)")
    parser.add_argument("--token", help="Turso database access token (default: BLACKTHORN_DATABASE_TOKEN)")
    parser.add_argument("--dry-run", action="store_true", help="report what would be copied; write nothing")
    args = parser.parse_args(argv)
    url = args.to or os.environ.get("BLACKTHORN_DATABASE_URL", "")
    token = args.token or os.environ.get("BLACKTHORN_DATABASE_TOKEN", "")
    if not url and not args.dry_run:
        parser.error("--to or BLACKTHORN_DATABASE_URL is required")
    with tempfile.TemporaryDirectory(prefix="blackthorn-migrate-") as work:
        try:
            path = load_dump(args.from_dump, Path(work))
            out = asyncio.run(migrate(path, url, token, dry_run=args.dry_run))
        except (SqlError, sqlite3.Error, OSError) as exc:
            print(f"migration failed: {str(exc)[:300]}", file=sys.stderr)
            return 1
    _print_report(out)
    return 1 if out["problems"] else 0


if __name__ == "__main__":
    sys.exit(main())
