"""Phase 4 / P4-4a: partition catalog, maintenance functions, jobs and CLI wiring at head 0043.

Evidence for ``inventory-data-model/phase4/partition-volume.md`` §P4-4a. Read-only against the
disposable test database: the maintenance CLI is exercised in ``--dry-run`` mode only here; the real
create/move/worker/downgrade behaviour is covered by
``app/tests/migrations/test_0043_partition_defaults.py`` and
``app/tests/migrations/test_0036_default_partitions.py``.
"""

from __future__ import annotations

import importlib.util
import sys
from datetime import date
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from sqlalchemy import text

from app.core.jobs.registry import get_spec
from app.core.jobs.seeded import SEEDED_JOB_NAMES
from app.core.jobs.types import JobKind

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parents[4]
TOOL = ROOT / "tools" / "ensure_partitions.py"

ALL_PARTITION_PARENTS = (
    "costing.cost_ledger_entry",
    "costing.cost_layer_consumption",
    "traceability.serial_number_history",
    "platform.audit_event",
    "platform.outbox_event",
    "replenishment.demand_history",
)
DEFAULT_PARTITIONS = {
    "costing.cost_ledger_entry": "cost_ledger_entry_default",
    "costing.cost_layer_consumption": "cost_layer_consumption_default",
    "traceability.serial_number_history": "serial_number_history_default",
    "platform.audit_event": "audit_event_default",
    "platform.outbox_event": "outbox_event_default",
    "replenishment.demand_history": "demand_history_default",
}
PARENT_JOB_NAMES = (
    "ledger.partition.maintenance",
    "procurement.partition.maintenance",
    "platform.partition.maintenance",
    "replenishment.partition.maintenance",
)


def _load_tool() -> ModuleType:
    spec = importlib.util.spec_from_file_location("ensure_partitions_audit", TOOL)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _next_month(year: int, month: int) -> tuple[int, int]:
    return (year + 1, 1) if month == 12 else (year, month + 1)


async def _partition_rows(session: Any) -> list[dict[str, Any]]:
    rows = await session.execute(
        text(
            "SELECT pn.nspname || '.' || p.relname AS parent, c.relname AS name, "
            "       pg_get_expr(c.relpartbound, c.oid) AS bound "
            "  FROM pg_inherits i "
            "  JOIN pg_class c ON c.oid = i.inhrelid "
            "  JOIN pg_class p ON p.oid = i.inhparent "
            "  JOIN pg_namespace pn ON pn.oid = p.relnamespace "
            " WHERE pn.nspname || '.' || p.relname = ANY(:parents) "
            " ORDER BY 1, 2"
        ),
        {"parents": list(ALL_PARTITION_PARENTS)},
    )
    return [dict(row) for row in rows.mappings().all()]


async def _active_counts(session: Any) -> dict[str, tuple[int, int]]:
    rows = await session.execute(
        text(
            "SELECT pn.nspname || '.' || p.relname AS parent, count(*) AS partitions, "
            "       count(*) FILTER (WHERE pg_get_expr(c.relpartbound, c.oid) = 'DEFAULT') AS defaults "
            "  FROM pg_inherits i JOIN pg_class c ON c.oid = i.inhrelid "
            "  JOIN pg_class p ON p.oid = i.inhparent JOIN pg_namespace pn ON pn.oid = p.relnamespace "
            " WHERE pn.nspname || '.' || p.relname = ANY(:parents) "
            " GROUP BY 1"
        ),
        {"parents": list(ALL_PARTITION_PARENTS)},
    )
    return {str(row["parent"]): (int(row["partitions"]), int(row["defaults"])) for row in rows.mappings().all()}


async def test_partition_catalog_has_92_minimum_partitions_and_6_defaults(db_session: Any) -> None:
    rows = await _partition_rows(db_session)
    by_parent: dict[str, list[dict[str, Any]]] = {parent: [] for parent in ALL_PARTITION_PARENTS}
    for row in rows:
        by_parent[row["parent"]].append(row)

    assert len(rows) == 92  # 48 costing + 24 demand fixed months + 6 serial + 4 audit + 4 outbox + 6 DEFAULT
    for parent in ALL_PARTITION_PARENTS:
        defaults = [row for row in by_parent[parent] if row["bound"] == "DEFAULT"]
        assert len(defaults) == 1, parent
        assert defaults[0]["name"] == DEFAULT_PARTITIONS[parent]
        months = sorted(
            (row for row in by_parent[parent] if row["bound"] != "DEFAULT"),
            key=lambda row: row["name"],
        )
        if parent.startswith("costing.") or parent == "replenishment.demand_history":
            assert len(months) == 24, parent
            first = (int(months[0]["bound"].split("'")[1][:4]), int(months[0]["bound"].split("'")[1][5:7]))
            last = (int(months[-1]["bound"].split("'")[1][:4]), int(months[-1]["bound"].split("'")[1][5:7]))
            assert first == (2026, 1) and last == (2027, 12), (parent, first, last)
        else:
            minimum = 6 if parent == "traceability.serial_number_history" else 4
            assert len(months) == minimum, parent
            names = [row["name"] for row in months]
            anchor = (int(names[0][-6:-2]), int(names[0][-2:]))
            expected: list[str] = []
            year, month = anchor
            for _ in range(minimum):
                expected.append(f"{parent.split('.')[1]}_{year:04d}{month:02d}")
                year, month = _next_month(year, month)
            assert names == expected, (names, expected)

    functions = await db_session.execute(
        text(
            "SELECT to_regprocedure('costing.ensure_month_partitions(date, date)') IS NOT NULL AS costing, "
            "       to_regprocedure('traceability.ensure_month_partitions(date, date)') IS NOT NULL AS traceability, "
            "       to_regprocedure('platform.ensure_month_partitions(date, date)') IS NOT NULL AS platform, "
            "       to_regprocedure('replenishment.ensure_month_partitions(date, date)') IS NOT NULL AS replenishment, "
            "       to_regprocedure('platform._ensure_month_partition(text, text, text, date, date, text, text)') "
            "         IS NOT NULL AS helper"
        )
    )
    found = functions.mappings().one()
    assert all(found[key] is True for key in ("costing", "traceability", "platform", "replenishment", "helper"))

    # Out-of-window rows are accepted by the DEFAULT partitions; a healthy state has none.
    for parent, default_table in DEFAULT_PARTITIONS.items():
        schema = parent.split(".", 1)[0]
        count = int((await db_session.execute(text(f"SELECT count(*) FROM {schema}.{default_table}"))).scalar_one())
        assert count == 0, default_table


def test_partition_maintenance_jobs_are_seeded_and_implemented() -> None:
    """P4-4a: the partition jobs are implemented sweeps except procurement (no partitioned parent)."""
    for name in ("ledger.partition.maintenance", "platform.partition.maintenance", "replenishment.partition.maintenance"):
        spec = get_spec(name)
        assert spec.name == name
        assert spec.kind is JobKind.SWEEP
        assert spec.handler is not None
        assert spec.implemented
        assert name in SEEDED_JOB_NAMES
    procurement = get_spec("procurement.partition.maintenance")
    assert procurement.kind is JobKind.NOOP and procurement.handler is None
    assert procurement.noop_reason and "partition" in procurement.noop_reason.lower()
    assert all(name in SEEDED_JOB_NAMES for name in PARENT_JOB_NAMES)


async def test_ensure_partitions_dry_run_reports_missing_without_ddl(db_session: Any) -> None:
    tool = _load_tool()
    engine = db_session.get_bind().engine
    dsn = tool.normalise_dsn(engine.url.render_as_string(hide_password=False))

    # In-window months are already covered by the migration's fixed/anchored partitions.
    present = await tool.run(
        dsn,
        from_month=date(2027, 1, 1),
        through_month=date(2027, 2, 1),
        dry_run=True,
    )
    assert present["missing_before"] == []
    assert present["created"] == {}
    assert len(present["existing_in_range"]) == 12  # 2 months x 6 parents

    # A future window is reported as missing (12 partitions for 2 months) but dry-run creates nothing.
    before = await _active_counts(db_session)
    future = await tool.run(
        dsn,
        from_month=date(2031, 1, 1),
        through_month=date(2031, 2, 1),
        dry_run=True,
    )
    assert future["dry_run"] is True
    assert future["created"] == {}
    assert len(future["missing_before"]) == 12
    assert {item["name"] for item in future["missing_before"]} == {
        "cost_ledger_entry_203101",
        "cost_ledger_entry_203102",
        "cost_layer_consumption_203101",
        "cost_layer_consumption_203102",
        "serial_number_history_203101",
        "serial_number_history_203102",
        "audit_event_203101",
        "audit_event_203102",
        "outbox_event_203101",
        "outbox_event_203102",
        "demand_history_203101",
        "demand_history_203102",
    }
    after = await _active_counts(db_session)
    assert after == before == {
        "costing.cost_ledger_entry": (25, 1),
        "costing.cost_layer_consumption": (25, 1),
        "traceability.serial_number_history": (7, 1),
        "platform.audit_event": (5, 1),
        "platform.outbox_event": (5, 1),
        "replenishment.demand_history": (25, 1),
    }


async def test_partition_job_definition_crons_are_seeded(db_session: Any) -> None:
    rows = await db_session.execute(
        text(
            "SELECT name, cron_expr, is_enabled FROM platform.job_definition "
            " WHERE name = ANY(:names) ORDER BY name"
        ),
        {"names": list(PARENT_JOB_NAMES)},
    )
    found = {row["name"]: (row["cron_expr"], row["is_enabled"]) for row in rows.mappings().all()}
    assert found == {
        "ledger.partition.maintenance": ("0 3 1 * *", True),
        "procurement.partition.maintenance": ("0 4 1 * *", True),
        "platform.partition.maintenance": ("0 5 1 * *", True),
        "replenishment.partition.maintenance": ("0 6 1 * *", True),
    }
