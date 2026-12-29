#!/usr/bin/env python3
"""Job-safe month-partition maintenance for all six partitioned parents.

Wraps the SQL functions created by migrations ``0036_default_partitions`` (Phase 2 core parents)
and ``0043_partition_defaults`` (P4-4a: platform + replenishment parents):

* ``costing.ensure_month_partitions(from, through)`` — ``cost_ledger_entry`` (effective_date) and
  ``cost_layer_consumption`` (created_at);
* ``traceability.ensure_month_partitions(from, through)`` — ``serial_number_history`` (occurred_at);
* ``platform.ensure_month_partitions(from, through)`` — ``audit_event`` and ``outbox_event``
  (occurred_at);
* ``replenishment.ensure_month_partitions(from, through)`` — ``demand_history`` (bucket_date).

Every function takes a transaction-scoped advisory lock, is idempotent, creates one
``<table>_YYYYMM`` partition per month in ``[from, through]``, and moves any rows for that month out
of the parent's DEFAULT partition before creating the month partition. A DEFAULT partition exists for
each of the six parents, so out-of-window rows are accepted until the next maintenance run.

This script only runs those functions inside one transaction (or reports what would be created with
``--dry-run``). It never updates or deletes rows itself. Safe to call from cron/worker jobs: repeated
or concurrent invocations converge to the same partition set. The functions issue DDL, so the DSN
role must own the partitioned parents (migration/owner role, not ``platform_app``).

Usage:
    DATABASE_URL='postgresql://user:pass@host:5432/db' python3 tools/ensure_partitions.py
    python3 tools/ensure_partitions.py --from-month 2028-01 --through-month 2028-06
    python3 tools/ensure_partitions.py --dry-run --json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from datetime import UTC, date, datetime
from typing import Any

import asyncpg

#: (schema, function signature) in execution order. Each function maintains the parents in PARENTS.
FUNCTIONS: tuple[tuple[str, str], ...] = (
    ("costing", "costing.ensure_month_partitions(date, date)"),
    ("traceability", "traceability.ensure_month_partitions(date, date)"),
    ("platform", "platform.ensure_month_partitions(date, date)"),
    ("replenishment", "replenishment.ensure_month_partitions(date, date)"),
)
PARENTS: dict[str, tuple[str, ...]] = {
    "costing": ("cost_ledger_entry", "cost_layer_consumption"),
    "traceability": ("serial_number_history",),
    "platform": ("audit_event", "outbox_event"),
    "replenishment": ("demand_history",),
}


def normalise_dsn(raw: str) -> str:
    """Return an asyncpg-compatible DSN (strip SQLAlchemy's ``+asyncpg`` driver suffix)."""
    dsn = raw.strip()
    if dsn.startswith("postgresql+asyncpg://"):
        dsn = "postgresql://" + dsn[len("postgresql+asyncpg://") :]
    if dsn.startswith("postgres://"):
        dsn = "postgresql://" + dsn[len("postgres://") :]
    return dsn


def parse_month(raw: str) -> date:
    """Accept ``YYYY-MM`` or ``YYYY-MM-DD`` and return the first day of that month."""
    text = raw.strip()
    if len(text) == 7:
        text = f"{text}-01"
    return datetime.strptime(text, "%Y-%m-%d").date().replace(day=1)


def add_months(month: date, delta: int) -> date:
    """Return the first day of ``month`` shifted by ``delta`` calendar months."""
    total = month.year * 12 + (month.month - 1) + delta
    return date(total // 12, total % 12 + 1, 1)


def month_range(start: date, through: date) -> list[date]:
    if start > through:
        raise ValueError(f"from month {start:%Y-%m} is after through month {through:%Y-%m}")
    months: list[date] = []
    cursor = start
    while cursor <= through:
        months.append(cursor)
        cursor = add_months(cursor, 1)
    return months


def _default_range(today: date | None = None) -> tuple[date, date]:
    current = (today or datetime.now(UTC).date()).replace(day=1)
    return current, add_months(current, 1)


async def run(
    dsn: str,
    *,
    from_month: date | None = None,
    through_month: date | None = None,
    dry_run: bool = False,
    timeout_ms: int = 120_000,
) -> dict[str, Any]:
    today = datetime.now(UTC).date()
    default_from, default_through = _default_range(today)
    start = from_month or default_from
    if through_month is not None:
        through = through_month
    elif from_month is not None:
        through = add_months(start, 2)
    else:
        through = default_through
    months = month_range(start, through)

    conn = await asyncpg.connect(dsn)
    try:
        async with conn.transaction():
            await conn.execute("SELECT set_config('statement_timeout', $1, true)", f"{int(timeout_ms)}ms")
            if dry_run:
                await conn.execute("SET LOCAL transaction_read_only = on")
            for _schema, signature in FUNCTIONS:
                present = await conn.fetchval("SELECT to_regprocedure($1) IS NOT NULL", signature)
                if not present:
                    raise RuntimeError(
                        f"maintenance function {signature} is missing; run `alembic upgrade head` first"
                    )
            existing: list[dict[str, Any]] = []
            for schema, _signature in FUNCTIONS:
                for table in PARENTS[schema]:
                    rows = await conn.fetch(
                        """
                        SELECT c.relname AS name,
                               pg_get_expr(c.relpartbound, c.oid) AS bound
                          FROM pg_inherits i
                          JOIN pg_class c ON c.oid = i.inhrelid
                          JOIN pg_class p ON p.oid = i.inhparent
                          JOIN pg_namespace n ON n.oid = p.relnamespace
                         WHERE n.nspname = $1 AND p.relname = $2
                           AND c.relname = ANY($3::text[])
                         ORDER BY c.relname
                        """,
                        schema,
                        table,
                        [f"{table}_{d:%Y%m}" for d in months],
                    )
                    existing.extend(dict(row) for row in rows)

            missing = []
            for d in months:
                for schema, _signature in FUNCTIONS:
                    for table in PARENTS[schema]:
                        name = f"{table}_{d:%Y%m}"
                        if name not in {row["name"] for row in existing}:
                            missing.append({"schema": schema, "table": table, "name": name, "month": f"{d:%Y-%m}"})

            created: dict[str, int] = {}
            if not dry_run:
                for schema, _signature in FUNCTIONS:
                    count = await conn.fetchval(
                        f"SELECT {schema}.ensure_month_partitions($1::date, $2::date)", start, through
                    )
                    created[schema] = int(count)
            return {
                "from_month": f"{start:%Y-%m}",
                "through_month": f"{through:%Y-%m}",
                "months": [f"{d:%Y-%m}" for d in months],
                "dry_run": dry_run,
                "created": created,
                "missing_before": missing,
                "existing_in_range": existing,
            }
    finally:
        await conn.close()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument(
        "--dsn",
        default=None,
        help="PostgreSQL DSN (default: DATABASE_URL / ALEMBIC_DATABASE_URL env; password never printed)",
    )
    parser.add_argument("--from-month", default=None, help="first month YYYY-MM (default: current UTC month)")
    parser.add_argument(
        "--through-month",
        default=None,
        help="last month YYYY-MM (default: --from-month + 2, or current month + 1)",
    )
    parser.add_argument("--dry-run", action="store_true", help="report missing partitions without DDL")
    parser.add_argument("--json", action="store_true", dest="as_json", help="machine-readable output")
    parser.add_argument("--timeout-ms", type=int, default=120_000, help="per-transaction statement timeout")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    raw = args.dsn or os.environ.get("DATABASE_URL") or os.environ.get("ALEMBIC_DATABASE_URL")
    if not raw:
        print("DATABASE_URL (or --dsn) is required", file=sys.stderr)
        return 2
    try:
        from_month = parse_month(args.from_month) if args.from_month else None
        through_month = parse_month(args.through_month) if args.through_month else None
        report = asyncio.run(
            run(
                normalise_dsn(raw),
                from_month=from_month,
                through_month=through_month,
                dry_run=args.dry_run,
                timeout_ms=args.timeout_ms,
            )
        )
    except Exception as exc:  # noqa: BLE001 - CLI reports a concise diagnostic
        print(f"ensure_partitions failed: {exc}", file=sys.stderr)
        return 1
    if args.as_json:
        print(json.dumps(report, indent=2, sort_keys=True, default=str))
    else:
        print(
            f"ensure_partitions {report['from_month']}..{report['through_month']} "
            f"dry_run={report['dry_run']} created={report['created']} "
            f"missing_before={len(report['missing_before'])}"
        )
        for item in report["missing_before"]:
            print(f"  missing {item['name']} ({item['month']})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
