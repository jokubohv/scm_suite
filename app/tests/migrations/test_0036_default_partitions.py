"""Tests for migration 0036: default partitions + month-partition maintenance (Phase 2 step 5)."""

from __future__ import annotations

import importlib.util
import json
import sys
import uuid
from datetime import UTC, date, datetime
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from app.tests.utils.phase2_fixtures import (
    SYSTEM_TENANT_ID,
    create_temp_db,
    drop_temp_db,
    run_alembic,
    seed_core,
    seed_cost_targets,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
MIGRATION_PATH = REPO_ROOT / "app" / "migrations" / "versions" / "0036_default_partitions.py"
HEAD_REVISION = "0036_default_partitions"
PRIOR_REVISION = "0035_fields_fks_identity"
PARTITION_PARENTS = (
    "costing.cost_ledger_entry",
    "costing.cost_layer_consumption",
    "traceability.serial_number_history",
)
DEFAULT_NAMES = {
    "costing.cost_ledger_entry": "cost_ledger_entry_default",
    "costing.cost_layer_consumption": "cost_layer_consumption_default",
    "traceability.serial_number_history": "serial_number_history_default",
}
COSTING_MONTHS = [(year, month) for year in (2026, 2027) for month in range(1, 13)]


def _load_migration() -> ModuleType:
    spec = importlib.util.spec_from_file_location("migration_0036_under_test", MIGRATION_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _load_partition_tool() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "ensure_partitions_under_test", REPO_ROOT / "tools" / "ensure_partitions.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _next_month(year: int, month: int) -> tuple[int, int]:
    return (year + 1, 1) if month == 12 else (year, month + 1)


def _expected_bound(parent: str, year: int, month: int) -> str:
    start = date(year, month, 1)
    ny, nm = _next_month(year, month)
    end = date(ny, nm, 1)
    if parent == "costing.cost_ledger_entry":
        return f"FOR VALUES FROM ('{start.isoformat()}') TO ('{end.isoformat()}')"
    return (
        f"FOR VALUES FROM ('{start.isoformat()} 00:00:00+00') "
        f"TO ('{end.isoformat()} 00:00:00+00')"
    )


# --------------------------------------------------------------------------- metadata/chain tests


def test_0036_revises_0035_and_is_registered_head() -> None:
    from app.migrations import chain_guard

    revision, down_revision = chain_guard.read_revision_file(MIGRATION_PATH)
    assert revision == HEAD_REVISION
    assert down_revision == PRIOR_REVISION
    assert len(HEAD_REVISION) <= 32

    result = chain_guard.run_guard(chain_guard.DEFAULT_VERSIONS_DIR, chain_guard.DEFAULT_MANIFEST)
    assert result.ok, result.errors
    assert result.revisions[-17:] == [PRIOR_REVISION, HEAD_REVISION, "0037_transfer_stage_links", "0038_import_batch_links", "0039_serial_projection_writers", "0040_phase3_closure", "0041_group_average_consolidation", "0042_source_document_registry", "0043_partition_defaults", "0044_reporting_completeness", "0045_defaults_approval_rounds", "0046_outbox_relay", "0047_vendor_credit_location", "0048_attribute_libraries", "0049_supplier_integrations", "0050_carrier_tracking", "0051_receiving_requirements"]

    manifest = json.loads((REPO_ROOT / "design" / "feature-sets.json").read_text(encoding="utf-8"))
    registered = [entry for fs in manifest["feature_sets"] for entry in fs.get("migrations", [])]
    assert f"alembic:{HEAD_REVISION}" in registered
    parallel = json.loads((REPO_ROOT / "design" / "parallel-plan.json").read_text(encoding="utf-8"))
    plan_revisions = [rev for task in parallel["tasks"] for rev in task.get("migration_revisions", [])]
    assert HEAD_REVISION in plan_revisions
    data_model = (REPO_ROOT / "design" / "DATA-MODEL.md").read_text(encoding="utf-8")
    assert f"| M20 | `{HEAD_REVISION}` |" in data_model


def test_partition_migration_targets_three_parents_and_defaults() -> None:
    migration = _load_migration()
    assert {parent for parent, _name in migration.DEFAULT_PARTITIONS} == set(PARTITION_PARENTS)
    assert {name for _parent, name in migration.DEFAULT_PARTITIONS} == {
        f"{parent.split('.')[0]}.{name}" for parent, name in DEFAULT_NAMES.items()
    }
    assert "costing.ensure_month_partitions(date, date)" in migration.COSTING_FUNCTIONS
    assert "costing._ensure_month_partition(text, text, text, date, date, text, text)" in migration.COSTING_FUNCTIONS
    assert "traceability.ensure_month_partitions(date, date)" in migration.TRACEABILITY_FUNCTIONS
    assert "traceability._ensure_month_partition(text, text, text, date, date, text, text)" in migration.TRACEABILITY_FUNCTIONS


# --------------------------------------------------------------------------- DB helpers


async def _partitions(conn: Any) -> list[dict[str, Any]]:
    rows = await conn.fetch(
        """
        SELECT pn.nspname || '.' || p.relname AS parent,
               c.relname AS name,
               pg_get_expr(c.relpartbound, c.oid) AS bound
          FROM pg_inherits i
          JOIN pg_class c ON c.oid = i.inhrelid
          JOIN pg_class p ON p.oid = i.inhparent
          JOIN pg_namespace pn ON pn.oid = p.relnamespace
         WHERE pn.nspname || '.' || p.relname = ANY($1::text[])
         ORDER BY 1, 2
        """,
        list(PARTITION_PARENTS),
    )
    return [dict(row) for row in rows]


async def _insert_cost_entry(conn: Any, cost: dict[str, uuid.UUID], effective_date: date, seq: int) -> uuid.UUID:
    row_id = uuid.uuid4()
    await conn.execute(
        "INSERT INTO costing.cost_ledger_entry "
        "(id, tenant_id, entry_seq, item_cost_id, movement_type, costing_method, effective_date) "
        "VALUES ($1, $2, $3, $4, 'IN', 'AVERAGE', $5)",
        row_id,
        SYSTEM_TENANT_ID,
        seq,
        cost["item_cost_id"],
        effective_date,
    )
    return row_id


async def _insert_consumption(conn: Any, cost: dict[str, uuid.UUID], created_at: datetime, seq: int) -> uuid.UUID:
    row_id = uuid.uuid4()
    await conn.execute(
        "INSERT INTO costing.cost_layer_consumption "
        "(id, tenant_id, cost_layer_id, consuming_transaction_line_id, qty, value, consumption_seq, created_at) "
        "VALUES ($1, $2, $3, $4, 1, 1, $5, $6)",
        row_id,
        SYSTEM_TENANT_ID,
        cost["cost_layer_id"],
        uuid.uuid4(),
        seq,
        created_at,
    )
    return row_id


async def _insert_serial_history(conn: Any, cost: dict[str, uuid.UUID], occurred_at: datetime) -> uuid.UUID:
    row_id = uuid.uuid4()
    await conn.execute(
        "INSERT INTO traceability.serial_number_history (id, tenant_id, serial_id, event, occurred_at) "
        "VALUES ($1, $2, $3, 'RECEIVED', $4)",
        row_id,
        SYSTEM_TENANT_ID,
        cost["serial_id"],
        occurred_at,
    )
    return row_id


async def _tableoid(conn: Any, relation: str, row_id: uuid.UUID) -> str:
    return str(await conn.fetchval(f"SELECT tableoid::regclass::text FROM {relation} WHERE id = $1", row_id))


async def _default_count(conn: Any, parent: str) -> int:
    return int(await conn.fetchval(f"SELECT count(*) FROM {parent.split('.')[0]}.{DEFAULT_NAMES[parent]}"))


async def _assert_partition_catalog(conn: Any) -> None:
    rows = await _partitions(conn)
    by_parent: dict[str, list[dict[str, Any]]] = {parent: [] for parent in PARTITION_PARENTS}
    for row in rows:
        by_parent[row["parent"]].append(row)

    for parent in PARTITION_PARENTS:
        defaults = [row for row in by_parent[parent] if row["bound"] == "DEFAULT"]
        assert [row["name"] for row in defaults] == [DEFAULT_NAMES[parent]], parent
        months = [row for row in by_parent[parent] if row["bound"] != "DEFAULT"]
        if parent != "traceability.serial_number_history":
            assert len(months) == 24, (parent, len(months))
            got = {row["name"]: row["bound"] for row in months}
            for year, month in COSTING_MONTHS:
                name = f"{parent.split('.')[1]}_{year:04d}{month:02d}"
                assert got[name] == _expected_bound(parent, year, month), name
        else:
            # 6 contiguous months anchored at the earliest installed serial partition.
            assert len(months) == 6, len(months)
            names = sorted(row["name"] for row in months)
            anchor = (int(names[0][-6:-2]), int(names[0][-2:]))
            expected_names = []
            y, m = anchor
            for _ in range(6):
                expected_names.append(f"serial_number_history_{y:04d}{m:02d}")
                y, m = _next_month(y, m)
            assert names == expected_names, (names, expected_names)
            got = {row["name"]: row["bound"] for row in months}
            y, m = anchor
            for name in expected_names:
                assert got[name] == _expected_bound(parent, y, m), name
                y, m = _next_month(y, m)

    # 48 costing months + 6 serial months + 3 defaults = 57.
    assert len(rows) == 57
    assert sum(1 for row in rows if row["bound"] == "DEFAULT") == 3


@pytest.mark.integration
async def test_default_partitions_month_routing_maintenance_and_downgrade() -> None:
    import asyncpg

    db_name, url = await create_temp_db("inv_p2_0036")
    conn = None
    try:
        up = run_alembic(url, "upgrade", HEAD_REVISION)
        assert up.returncode == 0, up.stdout + up.stderr
        conn = await asyncpg.connect(url)
        assert await conn.fetchval("select version_num from public.alembic_version") == HEAD_REVISION
        await _assert_partition_catalog(conn)

        # Functions exist (schema-qualified, exact signatures).
        for signature in (
            "costing.ensure_month_partitions(date, date)",
            "costing._ensure_month_partition(text, text, text, date, date, text, text)",
            "traceability.ensure_month_partitions(date, date)",
            "traceability._ensure_month_partition(text, text, text, date, date, text, text)",
        ):
            assert await conn.fetchval("SELECT to_regprocedure($1) IS NOT NULL", signature), signature

        core = await seed_core(conn)
        cost = await seed_cost_targets(conn, core)

        # Existing month partition routing (2027-05 is inside the fixed costing window + serial window).
        entry_existing = await _insert_cost_entry(conn, cost, date(2027, 5, 15), 101)
        entry_default = await _insert_cost_entry(conn, cost, date(2028, 2, 15), 102)
        consumption_existing = await _insert_consumption(
            conn, cost, datetime(2027, 5, 15, 10, 0, tzinfo=UTC), 101
        )
        consumption_default = await _insert_consumption(
            conn, cost, datetime(2028, 2, 15, 10, 0, tzinfo=UTC), 102
        )
        serial_existing = await _insert_serial_history(conn, cost, datetime(2027, 5, 15, 10, 0, tzinfo=UTC))
        serial_default = await _insert_serial_history(conn, cost, datetime(2028, 2, 15, 10, 0, tzinfo=UTC))

        assert await _tableoid(conn, "costing.cost_ledger_entry", entry_existing) == "costing.cost_ledger_entry_202705"
        assert await _tableoid(conn, "costing.cost_ledger_entry", entry_default) == "costing.cost_ledger_entry_default"
        assert await _tableoid(conn, "costing.cost_layer_consumption", consumption_existing) == (
            "costing.cost_layer_consumption_202705"
        )
        assert await _tableoid(conn, "costing.cost_layer_consumption", consumption_default) == (
            "costing.cost_layer_consumption_default"
        )
        assert await _tableoid(conn, "traceability.serial_number_history", serial_existing) == (
            "traceability.serial_number_history_202705"
        )
        assert await _tableoid(conn, "traceability.serial_number_history", serial_default) == (
            "traceability.serial_number_history_default"
        )

        # Maintenance moves 2028-02 default rows into new month partitions and creates 2028-03.
        created_costing = await conn.fetchval(
            "SELECT costing.ensure_month_partitions($1::date, $2::date)", date(2028, 2, 1), date(2028, 3, 1)
        )
        created_serial = await conn.fetchval(
            "SELECT traceability.ensure_month_partitions($1::date, $2::date)", date(2028, 2, 1), date(2028, 3, 1)
        )
        assert created_costing == 4  # 2 parents x 2 months
        assert created_serial == 2  # 1 parent x 2 months
        assert await _tableoid(conn, "costing.cost_ledger_entry", entry_default) == (
            "costing.cost_ledger_entry_202802"
        )
        assert await _tableoid(conn, "costing.cost_layer_consumption", consumption_default) == (
            "costing.cost_layer_consumption_202802"
        )
        assert await _tableoid(conn, "traceability.serial_number_history", serial_default) == (
            "traceability.serial_number_history_202802"
        )
        for parent in PARTITION_PARENTS:
            assert await _default_count(conn, parent) == 0, parent

        # Idempotent re-run creates nothing.
        assert await conn.fetchval(
            "SELECT costing.ensure_month_partitions($1::date, $2::date)", date(2028, 2, 1), date(2028, 3, 1)
        ) == 0
        assert await conn.fetchval(
            "SELECT traceability.ensure_month_partitions($1::date, $2::date)", date(2028, 2, 1), date(2028, 3, 1)
        ) == 0

        # The shared job-safe script now covers all 6 parents (P4-4a/0043), so at 0036 — where the
        # platform/replenishment maintenance functions do not exist yet — it refuses clearly.
        tool = _load_partition_tool()
        with pytest.raises(RuntimeError, match=r"platform\.ensure_month_partitions\(date, date\) is missing"):
            await tool.run(
                url.replace("postgresql+asyncpg://", "postgresql://"),
                from_month=date(2029, 1, 1),
                through_month=date(2029, 2, 1),
                dry_run=True,
            )

        # --- downgrade preflight: a row in DEFAULT blocks rollback; no DDL, no deletion ---------
        blocked_entry = await _insert_cost_entry(conn, cost, date(2030, 1, 15), 103)
        assert await _tableoid(conn, "costing.cost_ledger_entry", blocked_entry) == (
            "costing.cost_ledger_entry_default"
        )
        before_counts = {
            "entry": int(await conn.fetchval("SELECT count(*) FROM costing.cost_ledger_entry")),
            "consumption": int(await conn.fetchval("SELECT count(*) FROM costing.cost_layer_consumption")),
            "serial": int(await conn.fetchval("SELECT count(*) FROM traceability.serial_number_history")),
        }
        failed_down = run_alembic(url, "downgrade", PRIOR_REVISION)
        output = failed_down.stdout + failed_down.stderr
        assert failed_down.returncode != 0
        assert "Phase 2 partition downgrade preflight failed" in output, output
        assert "cost_ledger_entry_default" in output, output
        assert "No DDL was executed" in output, output
        assert await conn.fetchval("select version_num from public.alembic_version") == HEAD_REVISION
        assert await conn.fetchval("SELECT to_regprocedure('costing.ensure_month_partitions(date, date)') IS NOT NULL")
        assert await _default_count(conn, "costing.cost_ledger_entry") == 1

        # Move the 2030-01 default row into a month partition, then downgrade succeeds.
        await conn.fetchval(
            "SELECT costing.ensure_month_partitions($1::date, $2::date)", date(2030, 1, 1), date(2030, 1, 1)
        )
        assert await _default_count(conn, "costing.cost_ledger_entry") == 0
        assert await _tableoid(conn, "costing.cost_ledger_entry", blocked_entry) == (
            "costing.cost_ledger_entry_203001"
        )
        down = run_alembic(url, "downgrade", PRIOR_REVISION)
        assert down.returncode == 0, down.stdout + down.stderr
        assert await conn.fetchval("select version_num from public.alembic_version") == PRIOR_REVISION
        assert await conn.fetchval(
            "SELECT count(*) FROM pg_inherits i JOIN pg_class c ON c.oid = i.inhrelid "
            "JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname IN ('costing','traceability') AND pg_get_expr(c.relpartbound, c.oid) = 'DEFAULT'"
        ) == 0
        assert await conn.fetchval(
            "SELECT count(*) FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace "
            "WHERE n.nspname IN ('costing','traceability') AND p.proname LIKE '%month_partition%'"
        ) == 0
        # Dynamic month partitions/data are preserved by the downgrade (never deleted).
        assert await conn.fetchval("SELECT count(*) FROM costing.cost_ledger_entry") == before_counts["entry"]
        assert await conn.fetchval("SELECT count(*) FROM costing.cost_layer_consumption") == before_counts["consumption"]
        assert await conn.fetchval("SELECT count(*) FROM traceability.serial_number_history") == before_counts["serial"]
        assert await _tableoid(conn, "costing.cost_ledger_entry", blocked_entry) == (
            "costing.cost_ledger_entry_203001"
        )

        # Re-upgrade restores the DEFAULT partitions and maintenance functions; dynamic months stay.
        reupgrade = run_alembic(url, "upgrade", HEAD_REVISION)
        assert reupgrade.returncode == 0, reupgrade.stdout + reupgrade.stderr
        assert await conn.fetchval("select version_num from public.alembic_version") == HEAD_REVISION
        for parent in PARTITION_PARENTS:
            assert await _default_count(conn, parent) == 0
        assert await conn.fetchval("SELECT to_regprocedure('costing.ensure_month_partitions(date, date)') IS NOT NULL")
        assert await _tableoid(conn, "costing.cost_ledger_entry", blocked_entry) == (
            "costing.cost_ledger_entry_203001"
        )

        # At full head 0043 the shared CLI covers all 6 parents: dry-run reports 12 missing months
        # (6 parents x 2 months), run creates 4+2+4+2, re-run reports none.
        head_up = run_alembic(url, "upgrade", "head")
        assert head_up.returncode == 0, head_up.stdout + head_up.stderr
        dsn = url.replace("postgresql+asyncpg://", "postgresql://")
        dry = await tool.run(dsn, from_month=date(2029, 1, 1), through_month=date(2029, 2, 1), dry_run=True)
        assert dry["dry_run"] is True and dry["created"] == {}
        assert len(dry["missing_before"]) == 12  # 6 parents x 2 months
        ran = await tool.run(dsn, from_month=date(2029, 1, 1), through_month=date(2029, 2, 1), dry_run=False)
        assert ran["created"] == {"costing": 4, "traceability": 2, "platform": 4, "replenishment": 2}
        after = await tool.run(dsn, from_month=date(2029, 1, 1), through_month=date(2029, 2, 1), dry_run=True)
        assert after["missing_before"] == []
    finally:
        if conn is not None:
            await conn.close()
        try:
            await drop_temp_db(db_name)
        except Exception:  # pragma: no cover - defensive cleanup
            pass
