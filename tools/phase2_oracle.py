#!/usr/bin/env python3
"""Installed-schema oracle for the Phase 2 structural exit gate.

Reads the PostgreSQL catalog of a migrated database and builds a deterministic snapshot of the pieces
the structural gates care about, independent of row data:

* every non-partition table and its columns (excluding ``public.alembic_version``);
* every local FK constraint (``conparentid = 0``): child, name, columns, target, target columns, on-delete;
* every UNIQUE/PRIMARY KEY constraint on non-partition tables;
* every CHECK constraint on non-partition tables;
* every index on non-partition tables (name, uniqueness, primary flag, owning constraint, predicate,
  definition);
* partition catalog for **all six** partitioned parents (P4-4a / 0043):
  - ``fixed_month_partitions`` — the 72 absolute monthly partitions for the fixed-window parents
    (``costing.cost_ledger_entry`` and ``costing.cost_layer_consumption`` on ``effective_date`` /
    ``created_at``; ``replenishment.demand_history`` on ``bucket_date``: 3 parents x 24 months
    2026-01..2027-12). Maintenance extensions (contiguous months before/after the fixed window) are
    accepted by ``--check`` when their name/bound is a valid monthly partition of a fixed parent;
  - ``anchored_month_partitions`` — the monthly partitions of the migration-anchored parents
    (``traceability.serial_number_history`` on ``occurred_at``; ``platform.audit_event`` /
    ``platform.outbox_event`` on ``occurred_at``). Names are anchored at migration-apply month, so
    the frozen snapshot stores only their policy (``anchored_partition_parents``: minimum 6/4/4
    contiguous months); ``--check`` validates minimum contiguous coverage and accepts extensions;
  - ``default_partitions`` — exactly one DEFAULT partition per parent (6 total).

The frozen snapshot is written by ``--write`` (fixed baseline months + policy + installed
tables/FKs/constraints/indexes/defaults; anchored names are never frozen). ``--check`` exits 1 on any
difference/missing baseline coverage/invalid extension.

Usage:
    python3 tools/phase2_oracle.py --dsn postgresql://... --write inventory-data-model/phase2/expected-head-catalog.json
    python3 tools/phase2_oracle.py --dsn postgresql://... --check inventory-data-model/phase2/expected-head-catalog.json
    python3 tools/phase2_oracle.py --dsn postgresql://... --json

``--check`` exits 1 on any difference; the tool is read-only (SELECTs only).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
from collections import defaultdict
from datetime import date
from pathlib import Path
from typing import Any

import asyncpg

SCHEMA_VERSION = "phase2-head-catalog/2"
EXPECTED_HEAD = "0045_defaults_approval_rounds"

#: Fixed-window parents: parent -> (partition-key cast, first required month, last required month).
FIXED_PARENT_WINDOWS: dict[str, tuple[str, tuple[int, int], tuple[int, int]]] = {
    "costing.cost_ledger_entry": ("date", (2026, 1), (2027, 12)),
    "costing.cost_layer_consumption": ("timestamptz", (2026, 1), (2027, 12)),
    "replenishment.demand_history": ("date", (2026, 1), (2027, 12)),
}
#: Anchored parents: parent -> minimum contiguous month partitions from migration time.
ANCHORED_PARENT_MIN_MONTHS: dict[str, int] = {
    "platform.audit_event": 4,
    "platform.outbox_event": 4,
    "traceability.serial_number_history": 6,
}
FIXED_PARENTS: tuple[str, ...] = tuple(FIXED_PARENT_WINDOWS)
ANCHORED_PARENTS: tuple[str, ...] = tuple(ANCHORED_PARENT_MIN_MONTHS)
ALL_PARTITION_PARENTS: tuple[str, ...] = tuple(sorted((*FIXED_PARENTS, *ANCHORED_PARENTS)))

_TABLES_SQL = """
SELECT n.nspname AS schema, c.relname AS name
  FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
 WHERE c.relkind IN ('r', 'p')
   AND NOT c.relispartition
   AND n.nspname NOT IN ('pg_catalog', 'information_schema', 'pg_toast')
   AND n.nspname NOT LIKE 'pg_temp%'
   AND NOT (n.nspname = 'public' AND c.relname = 'alembic_version')
 ORDER BY 1, 2
"""

_COLUMNS_SQL = """
SELECT n.nspname AS schema, c.relname AS table_name, a.attname AS column_name, a.attnum
  FROM pg_attribute a
  JOIN pg_class c ON c.oid = a.attrelid
  JOIN pg_namespace n ON n.oid = c.relnamespace
 WHERE a.attnum > 0 AND NOT a.attisdropped
   AND c.relkind IN ('r', 'p') AND NOT c.relispartition
   AND n.nspname NOT IN ('pg_catalog', 'information_schema', 'pg_toast')
   AND NOT (n.nspname = 'public' AND c.relname = 'alembic_version')
 ORDER BY 1, 2, 4
"""

_FKS_SQL = """
SELECT n.nspname || '.' || c.relname AS child,
       con.conname AS name,
       rn.nspname || '.' || rc.relname AS target,
       ARRAY(SELECT a.attname FROM unnest(con.conkey) WITH ORDINALITY k(attnum, ord)
               JOIN pg_attribute a ON a.attrelid = con.conrelid AND a.attnum = k.attnum
              ORDER BY k.ord) AS columns,
       ARRAY(SELECT a.attname FROM unnest(con.confkey) WITH ORDINALITY k(attnum, ord)
               JOIN pg_attribute a ON a.attrelid = con.confrelid AND a.attnum = k.attnum
              ORDER BY k.ord) AS target_columns,
       con.confdeltype::text AS on_delete_code
  FROM pg_constraint con
  JOIN pg_class c ON c.oid = con.conrelid
  JOIN pg_namespace n ON n.oid = c.relnamespace
  JOIN pg_class rc ON rc.oid = con.confrelid
  JOIN pg_namespace rn ON rn.oid = rc.relnamespace
 WHERE con.contype = 'f' AND con.conparentid = 0
 ORDER BY 1, 2
"""

_UNIQUES_SQL = """
SELECT n.nspname || '.' || c.relname AS table_name,
       con.conname AS name,
       con.contype::text AS type,
       con.condeferrable AS deferrable,
       ARRAY(SELECT a.attname FROM unnest(con.conkey) WITH ORDINALITY k(attnum, ord)
               JOIN pg_attribute a ON a.attrelid = con.conrelid AND a.attnum = k.attnum
              ORDER BY k.ord) AS columns
  FROM pg_constraint con
  JOIN pg_class c ON c.oid = con.conrelid
  JOIN pg_namespace n ON n.oid = c.relnamespace
 WHERE con.contype IN ('u', 'p') AND NOT c.relispartition
   AND n.nspname NOT IN ('pg_catalog', 'information_schema', 'pg_toast')
   AND NOT (n.nspname = 'public' AND c.relname = 'alembic_version')
 ORDER BY 1, 2
"""

_CHECKS_SQL = """
SELECT n.nspname || '.' || c.relname AS table_name,
       con.conname AS name,
       pg_get_constraintdef(con.oid) AS definition
  FROM pg_constraint con
  JOIN pg_class c ON c.oid = con.conrelid
  JOIN pg_namespace n ON n.oid = c.relnamespace
 WHERE con.contype = 'c' AND NOT c.relispartition
   AND n.nspname NOT IN ('pg_catalog', 'information_schema', 'pg_toast')
 ORDER BY 1, 2
"""

_INDEXES_SQL = """
SELECT n.nspname || '.' || c.relname AS table_name,
       ic.relname AS name,
       i.indisunique AS is_unique,
       i.indisprimary AS is_primary,
       con.conname AS constraint_name,
       pg_get_expr(i.indpred, i.indrelid) AS predicate,
       pg_get_indexdef(i.indexrelid) AS definition
  FROM pg_index i
  JOIN pg_class c ON c.oid = i.indrelid
  JOIN pg_namespace n ON n.oid = c.relnamespace
  JOIN pg_class ic ON ic.oid = i.indexrelid
  LEFT JOIN pg_constraint con ON con.conindid = i.indexrelid AND con.contype IN ('u', 'p', 'x')
 WHERE NOT c.relispartition
   AND n.nspname NOT IN ('pg_catalog', 'information_schema', 'pg_toast')
   AND NOT (n.nspname = 'public' AND c.relname = 'alembic_version')
 ORDER BY 1, 2
"""

_PARTITIONS_SQL = """
SELECT pn.nspname || '.' || p.relname AS parent,
       c.relname AS name,
       pg_get_expr(c.relpartbound, c.oid) AS bound
  FROM pg_inherits i
  JOIN pg_class c ON c.oid = i.inhrelid
  JOIN pg_class p ON p.oid = i.inhparent
  JOIN pg_namespace pn ON pn.oid = p.relnamespace
 WHERE pn.nspname || '.' || p.relname = ANY($1::text[])
 ORDER BY 1, 2
"""

_MONTH_NAME = re.compile(r"_(?P<year>\d{4})(?P<month>\d{2})$")


def _on_delete(code: str | None) -> str | None:
    return {"a": "NO ACTION", "r": "RESTRICT", "c": "CASCADE", "n": "SET NULL", "d": "SET DEFAULT"}.get(code)


def _strip(raw: Any) -> Any:
    """Convert asyncpg Record/arrays to plain JSON values."""
    if isinstance(raw, dict):
        return {key: _strip(value) for key, value in raw.items()}
    if isinstance(raw, list | tuple):
        return [_strip(item) for item in raw]
    return raw


def _next_month(year: int, month: int) -> tuple[int, int]:
    return (year + 1, 1) if month == 12 else (year, month + 1)


def expected_partition_bound(parent: str, year: int, month: int) -> str:
    """Expected ``pg_get_expr(relpartbound, oid)`` for a monthly partition of a fixed parent."""
    start = date(year, month, 1)
    end_year, end_month = _next_month(year, month)
    end = date(end_year, end_month, 1)
    if FIXED_PARENT_WINDOWS[parent][0] == "date":
        return f"FOR VALUES FROM ('{start.isoformat()}') TO ('{end.isoformat()}')"
    return (
        f"FOR VALUES FROM ('{start.isoformat()} 00:00:00+00') "
        f"TO ('{end.isoformat()} 00:00:00+00')"
    )


def expected_partition_bound_for(parent: str, name: str, bound: str) -> tuple[int, int] | None:
    """Return ``(year, month)`` if ``name``/``bound`` is a valid month partition for ``parent``."""
    match = _MONTH_NAME.search(name)
    if match is None:
        return None
    year, month = int(match.group("year")), int(match.group("month"))
    if not 1 <= month <= 12:
        return None
    if parent not in FIXED_PARENT_WINDOWS:
        return None
    _schema, table = parent.split(".", 1)
    if name != f"{table}_{year:04d}{month:02d}":
        return None
    if bound != expected_partition_bound(parent, year, month):
        return None
    return (year, month)


def expected_fixed_partitions() -> list[dict[str, str]]:
    """The 72 required fixed-window month partitions (3 parents x 24 months, 2026-01..2027-12)."""
    out: list[dict[str, str]] = []
    for parent, (_cast, start_ym, end_ym) in FIXED_PARENT_WINDOWS.items():
        schema, table = parent.split(".", 1)
        year, month = start_ym
        while (year, month) <= end_ym:
            out.append(
                {
                    "parent": parent,
                    "name": f"{table}_{year:04d}{month:02d}",
                    "bound": expected_partition_bound(parent, year, month),
                }
            )
            year, month = _next_month(year, month)
    return sorted(out, key=lambda row: (row["parent"], row["name"]))


def anchored_partition_parents() -> list[dict[str, Any]]:
    return [
        {"parent": parent, "min_months": ANCHORED_PARENT_MIN_MONTHS[parent]}
        for parent in sorted(ANCHORED_PARENT_MIN_MONTHS)
    ]


async def build_catalog(conn: Any) -> dict[str, Any]:
    tables = [dict(row) for row in await conn.fetch(_TABLES_SQL)]
    columns: dict[str, list[str]] = {}
    for row in await conn.fetch(_COLUMNS_SQL):
        key = f"{row['schema']}.{row['table_name']}"
        columns.setdefault(key, []).append(row["column_name"])

    fks = []
    for row in await conn.fetch(_FKS_SQL):
        fks.append(
            {
                "child": row["child"],
                "name": row["name"],
                "columns": list(row["columns"]),
                "target": row["target"],
                "target_columns": list(row["target_columns"]),
                "on_delete": _on_delete(row["on_delete_code"]),
            }
        )
    uniques = [
        {
            "table": row["table_name"],
            "name": row["name"],
            "type": row["type"],
            "deferrable": bool(row["deferrable"]),
            "columns": list(row["columns"]),
        }
        for row in await conn.fetch(_UNIQUES_SQL)
    ]
    checks = [
        {"table": row["table_name"], "name": row["name"], "definition": row["definition"]}
        for row in await conn.fetch(_CHECKS_SQL)
    ]
    indexes = [
        {
            "table": row["table_name"],
            "name": row["name"],
            "is_unique": bool(row["is_unique"]),
            "is_primary": bool(row["is_primary"]),
            "constraint_name": row["constraint_name"],
            "predicate": row["predicate"],
            "definition": row["definition"],
        }
        for row in await conn.fetch(_INDEXES_SQL)
    ]
    partitions = [dict(row) for row in await conn.fetch(_PARTITIONS_SQL, list(ALL_PARTITION_PARENTS))]
    fixed_month = [
        row for row in partitions if row["parent"] in FIXED_PARENTS and str(row["bound"]).strip().upper() != "DEFAULT"
    ]
    anchored_month = [
        row
        for row in partitions
        if row["parent"] in ANCHORED_PARENTS and str(row["bound"]).strip().upper() != "DEFAULT"
    ]
    default_partitions = [
        row for row in partitions if str(row["bound"]).strip().upper() == "DEFAULT"
    ]

    return {
        "schema": SCHEMA_VERSION,
        "head": EXPECTED_HEAD,
        "tables": [{"name": f"{row['schema']}.{row['name']}", "columns": columns.get(f"{row['schema']}.{row['name']}", [])} for row in tables],
        "fks": fks,
        "unique_constraints": uniques,
        "check_constraints": checks,
        "indexes": indexes,
        "fixed_month_partitions": fixed_month,
        "anchored_month_partitions": anchored_month,
        "anchored_partition_parents": anchored_partition_parents(),
        "default_partitions": default_partitions,
    }


def snapshot_catalog(catalog: dict[str, Any]) -> dict[str, Any]:
    """Return the frozen expected-catalog shape written by ``--write``.

    Anchored month names depend on the migration-apply month and fixed-window months may have
    maintenance extensions, so the snapshot stores the policy + the baseline fixed windows, never
    anchored names or extensions. Installed tables/FKs/constraints/indexes/defaults are frozen from
    the actual catalog.
    """
    snapshot = {key: value for key, value in catalog.items() if key != "anchored_month_partitions"}
    snapshot["fixed_month_partitions"] = expected_fixed_partitions()
    snapshot["anchored_partition_parents"] = anchored_partition_parents()
    return snapshot


def _accepted_fixed_extensions(expected: dict[str, Any], actual: dict[str, Any]) -> list[dict[str, Any]]:
    expected_keys = {(item["parent"], item["name"]) for item in expected.get("fixed_month_partitions") or []}
    accepted: list[dict[str, Any]] = []
    for item in actual.get("fixed_month_partitions") or []:
        if (item["parent"], item["name"]) in expected_keys:
            continue
        if expected_partition_bound_for(item["parent"], item["name"], str(item["bound"])) is not None:
            accepted.append(item)
    return accepted


def diff_catalog(expected: dict[str, Any], actual: dict[str, Any]) -> list[str]:
    """Return human-readable differences between the frozen oracle and the installed catalog."""
    diffs: list[str] = []
    if expected.get("schema") != actual.get("schema"):
        diffs.append(f"schema version: expected {expected.get('schema')!r}, got {actual.get('schema')!r}")
    if expected.get("head") != actual.get("head"):
        diffs.append(f"head: expected {expected.get('head')!r}, got {actual.get('head')!r}")
    for key in (
        "tables",
        "fks",
        "unique_constraints",
        "check_constraints",
        "indexes",
        "default_partitions",
    ):
        want = {json.dumps(item, sort_keys=True): item for item in expected.get(key, [])}
        got = {json.dumps(item, sort_keys=True): item for item in actual.get(key, [])}
        for encoded in sorted(want.keys() - got.keys()):
            diffs.append(f"{key} missing: {encoded}")
        for encoded in sorted(got.keys() - want.keys()):
            diffs.append(f"{key} unexpected: {encoded}")

    # Fixed-window month partitions: the 72 baseline months are mandatory; extra contiguous
    # maintenance months with a valid name/bound are accepted extensions, anything else is unexpected.
    want_fixed = {(item["parent"], item["name"]): item for item in expected.get("fixed_month_partitions") or []}
    got_fixed = {(item["parent"], item["name"]): item for item in actual.get("fixed_month_partitions") or []}
    for key, item in sorted(want_fixed.items()):
        installed = got_fixed.get(key)
        if installed is None:
            diffs.append(f"fixed_month_partitions missing: {json.dumps(item, sort_keys=True)}")
        elif installed.get("bound") != item.get("bound"):
            diffs.append(
                f"fixed_month_partitions bound mismatch for {item['parent']}.{item['name']}: "
                f"expected {item.get('bound')!r}, got {installed.get('bound')!r}"
            )
    for key, item in sorted(got_fixed.items()):
        if key in want_fixed:
            continue
        if expected_partition_bound_for(item["parent"], item["name"], str(item.get("bound"))) is None:
            diffs.append(f"fixed_month_partitions unexpected: {json.dumps(item, sort_keys=True)}")
    # Accepted fixed-window extensions must stay contiguous with the baseline months (no gaps).
    fixed_months: dict[str, list[tuple[int, int]]] = defaultdict(list)
    for item in actual.get("fixed_month_partitions") or []:
        month = expected_partition_bound_for(item["parent"], item["name"], str(item.get("bound")))
        if month is not None:
            fixed_months[item["parent"]].append(month)
    for parent, months in sorted(fixed_months.items()):
        months.sort()
        for index in range(1, len(months)):
            if _next_month(*months[index - 1]) != months[index]:
                diffs.append(
                    f"fixed_month_partitions gap/overlap for {parent}: "
                    f"{months[index - 1][0]:04d}-{months[index - 1][1]:02d} -> "
                    f"{months[index][0]:04d}-{months[index][1]:02d}"
                )
                break

    # Anchored parents: policy minimum contiguous coverage + valid one-month bounds; extensions
    # beyond the minimum are accepted.
    expected_policy = expected.get("anchored_partition_parents") or anchored_partition_parents()
    actual_policy = actual.get("anchored_partition_parents") or anchored_partition_parents()
    if expected_policy != actual_policy:
        diffs.append(
            f"anchored_partition_parents policy: expected {json.dumps(expected_policy, sort_keys=True)}, "
            f"got {json.dumps(actual_policy, sort_keys=True)}"
        )
    anchored_actual = actual.get("anchored_month_partitions") or []
    by_parent: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for item in anchored_actual:
        by_parent[item["parent"]].append(item)
    policy_by_parent = {item["parent"]: int(item["min_months"]) for item in expected_policy}
    for parent, min_months in sorted(policy_by_parent.items()):
        if parent not in ANCHORED_PARENT_MIN_MONTHS:
            diffs.append(f"anchored_partition_parents unknown parent: {parent}")
            continue
        rows = by_parent.get(parent, [])
        schema, table = parent.split(".", 1)
        months: list[tuple[int, int]] = []
        for row in rows:
            match = _MONTH_NAME.search(row["name"])
            valid = False
            if match is not None:
                year, month = int(match.group("year")), int(match.group("month"))
                if 1 <= month <= 12 and row["name"] == f"{table}_{year:04d}{month:02d}":
                    end_year, end_month = _next_month(year, month)
                    start = date(year, month, 1)
                    end = date(end_year, end_month, 1)
                    # Anchored parents are timestamptz (serial/audit/outbox).
                    wanted = (
                        f"FOR VALUES FROM ('{start.isoformat()} 00:00:00+00') "
                        f"TO ('{end.isoformat()} 00:00:00+00')"
                    )
                    if row["bound"] == wanted:
                        valid = True
                        months.append((year, month))
            if not valid:
                diffs.append(
                    f"anchored_month_partitions unexpected for {parent}: "
                    f"{json.dumps({'parent': row['parent'], 'name': row['name'], 'bound': row['bound']}, sort_keys=True)}"
                )
        if len(months) < min_months:
            diffs.append(
                f"anchored_month_partitions coverage for {parent}: expected at least {min_months} "
                f"contiguous months, got {len(months)}"
            )
        months.sort()
        for index in range(1, len(months)):
            if _next_month(*months[index - 1]) != months[index]:
                diffs.append(
                    f"anchored_month_partitions gap/overlap for {parent}: "
                    f"{months[index - 1][0]:04d}-{months[index - 1][1]:02d} -> {months[index][0]:04d}-{months[index][1]:02d}"
                )
                break
    return diffs


async def fetch_catalog(dsn: str) -> dict[str, Any]:
    conn = await asyncpg.connect(dsn)
    try:
        return await build_catalog(conn)
    finally:
        await conn.close()


def normalise_dsn(raw: str) -> str:
    dsn = raw.strip()
    if dsn.startswith("postgresql+asyncpg://"):
        dsn = "postgresql://" + dsn[len("postgresql+asyncpg://") :]
    if dsn.startswith("postgres://"):
        dsn = "postgresql://" + dsn[len("postgres://") :]
    return dsn


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dsn", default=None, help="PostgreSQL DSN (default: DATABASE_URL)")
    parser.add_argument("--write", default=None, help="write the installed catalog snapshot to this path")
    parser.add_argument("--check", default=None, help="compare installed catalog against this snapshot")
    parser.add_argument("--json", action="store_true", dest="as_json", help="print the catalog as JSON")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    raw = args.dsn or os.environ.get("DATABASE_URL") or os.environ.get("ALEMBIC_DATABASE_URL")
    if not raw:
        print("DATABASE_URL (or --dsn) is required", file=sys.stderr)
        return 2
    try:
        catalog = asyncio.run(fetch_catalog(normalise_dsn(raw)))
    except Exception as exc:  # noqa: BLE001
        print(f"phase2_oracle failed: {exc}", file=sys.stderr)
        return 1
    if args.write:
        snapshot = snapshot_catalog(catalog)
        Path(args.write).write_text(
            json.dumps(snapshot, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        print(
            f"wrote {args.write} ({len(snapshot['tables'])} tables, {len(snapshot['fks'])} FKs, "
            f"{len(snapshot['fixed_month_partitions'])} fixed month partitions, "
            f"{len(snapshot['default_partitions'])} default partitions)"
        )
    if args.check:
        expected = json.loads(Path(args.check).read_text(encoding="utf-8"))
        diffs = diff_catalog(expected, catalog)
        if diffs:
            print(f"ORACLE MISMATCH: {len(diffs)} difference(s)")
            for diff in diffs:
                print(f"  - {diff}")
            return 1
        extensions = _accepted_fixed_extensions(expected, catalog)
        fixed_actual = len(catalog["fixed_month_partitions"])
        anchored_actual = len(catalog["anchored_month_partitions"])
        default_actual = len(catalog["default_partitions"])
        print(
            f"ORACLE MATCH: {len(catalog['tables'])} tables, {len(catalog['fks'])} FKs, "
            f"{len(catalog['unique_constraints'])} unique/PK, {len(catalog['check_constraints'])} checks, "
            f"{len(catalog['indexes'])} indexes, {fixed_actual} fixed month partitions "
            f"({len(extensions)} extension(s) accepted), {anchored_actual} anchored month partitions, "
            f"{default_actual} default partitions ({fixed_actual + anchored_actual + default_actual} total)"
        )
    if args.as_json:
        print(json.dumps(catalog, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
