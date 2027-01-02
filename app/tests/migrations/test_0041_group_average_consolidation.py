"""Tests for migration 0041 — Phase 4 P4-1 / D-07 consolidates ``group_average_balance`` into item_cost.

The migration drops the repo-only ``costing.group_average_balance`` mirror table (and its indexes,
constraints, FKs, touch trigger and RLS policies). ``costing.item_cost`` — the canonical
``(item, location_costing_group)`` group cost row — is untouched. A fresh rebuild never creates the
mirror (0011 no longer compiles it); upgrading a 0040 database drops it and its rows; downgrade
restores the 0040 shape (empty — the mirror was derived and its values are not restored), and
re-upgrade drops it again.
"""

from __future__ import annotations

import importlib.util
import json
import sys
import uuid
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
)

REPO_ROOT = Path(__file__).resolve().parents[3]
MIGRATION_PATH = REPO_ROOT / "app" / "migrations" / "versions" / "0041_group_average_consolidation.py"
HEAD_REVISION = "0041_group_average_consolidation"
PRIOR_REVISION = "0040_phase3_closure"
FINAL_HEAD = "0051_receiving_requirements"

#: 0040 shape restored on downgrade: (columns, unique/PK constraints, CHECK constraints, FKs, indexes).
EXPECTED_COLUMNS = (
    "id",
    "tenant_id",
    "item_id",
    "location_costing_group_id",
    "qty_on_hand",
    "value_base",
    "avg_cost",
    "last_cost_ledger_seq",
    "status",
    "created_at",
    "updated_at",
    "created_by",
    "updated_by",
    "version",
)
EXPECTED_UNIQUES = {"pk_group_average_balance", "uq_group_average_balance_tenant_id_id", "uq_group_balance"}
EXPECTED_CHECKS = {
    "ck_group_average_balance_ck_group_balance_price",
    "ck_group_average_balance_ck_group_balance_status",
}
EXPECTED_FKS = {"fk_group_average_balance_tenant", "fk_group_balance_group", "fk_item_item_id"}
EXPECTED_INDEXES = {
    "pk_group_average_balance",
    "uq_group_average_balance_tenant_id_id",
    "uq_group_balance",
    "ix_group_average_balance_group",
    "ix_group_balance_noncurrent",
}


def _load_migration() -> ModuleType:
    spec = importlib.util.spec_from_file_location("migration_0041_under_test", MIGRATION_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


# --------------------------------------------------------------------------- static tests


def test_0041_is_registered_head_and_manifests_include_it() -> None:
    from app.migrations import chain_guard

    revision, down_revision = chain_guard.read_revision_file(MIGRATION_PATH)
    assert revision == HEAD_REVISION
    assert down_revision == PRIOR_REVISION
    assert len(HEAD_REVISION) <= 32

    result = chain_guard.run_guard(chain_guard.DEFAULT_VERSIONS_DIR, chain_guard.DEFAULT_MANIFEST)
    assert result.ok, result.errors
    assert result.revisions[-12:] == [PRIOR_REVISION, HEAD_REVISION, "0042_source_document_registry", "0043_partition_defaults", "0044_reporting_completeness", "0045_defaults_approval_rounds", "0046_outbox_relay", "0047_vendor_credit_location", "0048_attribute_libraries", "0049_supplier_integrations", "0050_carrier_tracking", "0051_receiving_requirements"]

    manifest = json.loads((REPO_ROOT / "design" / "feature-sets.json").read_text(encoding="utf-8"))
    registered = [entry for fs in manifest["feature_sets"] for entry in fs.get("migrations", [])]
    assert f"alembic:{HEAD_REVISION}" in registered
    parallel = json.loads((REPO_ROOT / "design" / "parallel-plan.json").read_text(encoding="utf-8"))
    plan_revisions = [rev for task in parallel["tasks"] for rev in task.get("migration_revisions", [])]
    assert HEAD_REVISION in plan_revisions
    data_model = (REPO_ROOT / "design" / "DATA-MODEL.md").read_text(encoding="utf-8")
    assert f"| M25 | `{HEAD_REVISION}` |" in data_model

    migration = _load_migration()
    assert migration.revision == HEAD_REVISION and migration.down_revision == PRIOR_REVISION
    assert migration.TABLE == "costing.group_average_balance"


def test_0041_metadata_and_writer_are_consolidated() -> None:
    """D-07: the mirror table, writer/drift helpers and tenant-config entry are gone; the canonical
    item_cost group row and the derived read/API stay."""
    import inspect

    from app.composition import tenant_configuration
    from app.modules.costing import repository, tables
    from app.modules.costing.service import CostingService

    names = set(tables.metadata.tables)
    assert "costing.group_average_balance" not in names
    assert "costing.item_cost" in names
    assert "costing.location_costing_group" in names
    assert "group_average_balance" not in {table.name for table in tables.REVISION_0011_TABLES}
    assert len(tables.REVISION_0011_TABLES) == 17
    assert len(tables.ALL_TABLES) == 24

    assert not hasattr(repository.CostingRepository, "sync_group_average_balance")
    assert not hasattr(repository.CostingRepository, "group_average_projection_drift")
    assert hasattr(repository.CostingRepository, "list_group_average_balances")
    assert not hasattr(CostingService, "sync_group_average_balance")
    source = inspect.getsource(repository.CostingRepository.persist_value_result)
    assert "group_average_balance" not in source and "sync_group_average_balance" not in source
    assert "group_average_balance" not in tenant_configuration._USAGE
    assert hasattr(CostingService, "group_average_balances")


# --------------------------------------------------------------------------- DB integration helpers


async def _shape(conn: Any) -> dict[str, Any]:
    columns = [
        row["column_name"]
        for row in await conn.fetch(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = 'costing' AND table_name = 'group_average_balance' "
            "ORDER BY ordinal_position"
        )
    ]
    constraints = await conn.fetch(
        "SELECT conname, contype::text AS contype FROM pg_constraint "
        "WHERE conrelid = 'costing.group_average_balance'::regclass ORDER BY conname"
    )
    indexes = {
        row["indexname"]: row["indexdef"]
        for row in await conn.fetch(
            "SELECT indexname, indexdef FROM pg_indexes "
            "WHERE schemaname = 'costing' AND tablename = 'group_average_balance'"
        )
    }
    triggers = [
        row["tgname"]
        for row in await conn.fetch(
            "SELECT tgname FROM pg_trigger "
            "WHERE tgrelid = 'costing.group_average_balance'::regclass AND NOT tgisinternal"
        )
    ]
    policies = sorted(
        row["policyname"]
        for row in await conn.fetch(
            "SELECT policyname FROM pg_policies "
            "WHERE schemaname = 'costing' AND tablename = 'group_average_balance'"
        )
    )
    rls = bool(
        await conn.fetchval(
            "SELECT relrowsecurity FROM pg_class WHERE oid = 'costing.group_average_balance'::regclass"
        )
    )
    role_exists = bool(await conn.fetchval("SELECT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'platform_app')"))
    grants: list[str] = []
    if role_exists:
        grants = sorted(
            row["privilege_type"]
            for row in await conn.fetch(
                "SELECT privilege_type FROM information_schema.role_table_grants "
                "WHERE table_schema = 'costing' AND table_name = 'group_average_balance' "
                "AND grantee = 'platform_app'"
            )
        )
    return {
        "columns": columns,
        "uniques": {
            row["conname"] for row in constraints if row["contype"] in {"p", "u"}
        },
        "checks": {row["conname"] for row in constraints if row["contype"] == "c"},
        "fks": {
            row["conname"]
            for row in await conn.fetch(
                "SELECT conname FROM pg_constraint WHERE contype = 'f' "
                "AND (conrelid = 'costing.group_average_balance'::regclass "
                "OR confrelid = 'costing.group_average_balance'::regclass)"
            )
        },
        "indexes": indexes,
        "triggers": triggers,
        "policies": policies,
        "rls": rls,
        "role_exists": role_exists,
        "grants": grants,
    }


async def _reference_count(conn: Any, relation: str) -> int:
    """Count catalog constraints/indexes/triggers still naming the dropped table."""
    return int(
        await conn.fetchval(
            "SELECT (SELECT count(*) FROM pg_constraint WHERE conrelid = to_regclass($1) "
            "OR confrelid = to_regclass($1)) "
            "+ (SELECT count(*) FROM pg_indexes WHERE schemaname = 'costing' AND tablename = $2) "
            "+ (SELECT count(*) FROM pg_trigger WHERE tgrelid = to_regclass($1) AND NOT tgisinternal) "
            "+ (SELECT count(*) FROM pg_policies WHERE schemaname = 'costing' AND tablename = $2) "
            "+ (SELECT count(*) FROM pg_class WHERE oid = to_regclass($1))",
            relation,
            relation.split(".", 1)[1],
        )
    )


async def _assert_restored_0040_shape(conn: Any) -> None:
    shape = await _shape(conn)
    assert tuple(shape["columns"]) == EXPECTED_COLUMNS
    assert shape["uniques"] == EXPECTED_UNIQUES
    assert shape["checks"] == EXPECTED_CHECKS
    assert shape["fks"] == EXPECTED_FKS
    assert set(shape["indexes"]) == EXPECTED_INDEXES
    # The indexes are the 0040 definitions, including the partial non-current status index.
    assert "WHERE (status <> 'CURRENT'::text)" in shape["indexes"]["ix_group_balance_noncurrent"]
    assert shape["triggers"] == ["trg_group_average_balance_touch"]
    assert shape["rls"] is True
    assert shape["policies"] == ["system_tenant_read", "tenant_isolation"]
    if shape["role_exists"]:
        assert shape["grants"] == ["DELETE", "INSERT", "SELECT", "UPDATE"]
    # Mirror values are derived state; downgrade restores shape only (fresh rebuild expected).
    assert int(await conn.fetchval("SELECT count(*) FROM costing.group_average_balance")) == 0


# --------------------------------------------------------------------------- DB integration tests


@pytest.mark.integration
async def test_0041_fresh_head_never_creates_mirror_and_downgrade_restores_0040_shape() -> None:
    import asyncpg

    db_name, url = await create_temp_db("inv_p4_0041_fresh")
    conn = None
    try:
        up = run_alembic(url, "upgrade", "head")
        assert up.returncode == 0, up.stdout + up.stderr
        conn = await asyncpg.connect(url)
        assert await conn.fetchval("select version_num from public.alembic_version") == FINAL_HEAD
        # Fresh rebuild: 0011 no longer compiles the mirror, so 0041's guarded drop is a no-op.
        assert await conn.fetchval("SELECT to_regclass('costing.group_average_balance')") is None
        assert await _reference_count(conn, "costing.group_average_balance") == 0
        assert await conn.fetchval("SELECT to_regclass('costing.item_cost')") is not None

        # Downgrade from a fresh head restores the exact 0040 shape (empty) + RLS/policies/trigger.
        down = run_alembic(url, "downgrade", PRIOR_REVISION)
        assert down.returncode == 0, down.stdout + down.stderr
        assert await conn.fetchval("select version_num from public.alembic_version") == PRIOR_REVISION
        await _assert_restored_0040_shape(conn)

        # Re-upgrade drops it again (idempotent second drop after restore).
        again = run_alembic(url, "upgrade", "head")
        assert again.returncode == 0, again.stdout + again.stderr
        assert await conn.fetchval("select version_num from public.alembic_version") == FINAL_HEAD
        assert await conn.fetchval("SELECT to_regclass('costing.group_average_balance')") is None
        assert await _reference_count(conn, "costing.group_average_balance") == 0
    finally:
        if conn is not None:
            await conn.close()
        try:
            await drop_temp_db(db_name)
        except Exception:  # pragma: no cover - defensive cleanup
            pass


@pytest.mark.integration
async def test_0041_0040_to_head_drops_mirror_rows_and_keeps_canonical_item_cost() -> None:
    import asyncpg

    db_name, url = await create_temp_db("inv_p4_0041_dirty")
    conn = None
    try:
        # A real 0040 database still carries the mirror (built by the pre-P4-1 0011). Fresh rebuilds
        # from the updated 0011 no longer create it, so reproduce the 0040 shape via 0041's downgrade
        # (which restores the exact pre-0041 mirror table) and seed a mirror row + canonical group row.
        up = run_alembic(url, "upgrade", "head")
        assert up.returncode == 0, up.stdout + up.stderr
        conn = await asyncpg.connect(url)
        assert await conn.fetchval("select version_num from public.alembic_version") == FINAL_HEAD
        down_to_0040 = run_alembic(url, "downgrade", PRIOR_REVISION)
        assert down_to_0040.returncode == 0, down_to_0040.stdout + down_to_0040.stderr
        assert await conn.fetchval("select version_num from public.alembic_version") == PRIOR_REVISION
        assert await conn.fetchval("SELECT to_regclass('costing.group_average_balance')") is not None
        core = await seed_core(conn)
        group_id = uuid.uuid4()
        await conn.execute(
            "INSERT INTO costing.location_costing_group "
            "(id, tenant_id, code, name, currency_code, include_in_transit_value, status, is_active) "
            "VALUES ($1, $2, $3, $4, 'USD', false, 'ACTIVE', true)",
            group_id,
            SYSTEM_TENANT_ID,
            f"P4-{uuid.uuid4().hex[:8].upper()}",
            "P4 group",
        )
        mirror_id = uuid.uuid4()
        await conn.execute(
            "INSERT INTO costing.group_average_balance "
            "(id, tenant_id, item_id, location_costing_group_id, qty_on_hand, value_base, avg_cost, last_cost_ledger_seq, status) "
            "VALUES ($1, $2, $3, $4, 30, 210, 7, 2, 'CURRENT')",
            mirror_id,
            SYSTEM_TENANT_ID,
            core["item_id"],
            group_id,
        )
        item_cost_id = uuid.uuid4()
        await conn.execute(
            "INSERT INTO costing.item_cost "
            "(id, tenant_id, item_id, location_id, location_costing_group_id, lot_id, serial_id, "
            " costing_method, qty_on_hand, value_base, avg_cost, last_cost_ledger_seq, status) "
            "VALUES ($1, $2, $3, NULL, $4, NULL, NULL, 'GROUP_AVERAGE', 30, 210, 7, 2, 'CURRENT')",
            item_cost_id,
            SYSTEM_TENANT_ID,
            core["item_id"],
            group_id,
        )

        # Upgrade 0040 -> head: mirror table and its row are dropped; canonical cost state stays.
        head = run_alembic(url, "upgrade", "head")
        assert head.returncode == 0, head.stdout + head.stderr
        assert await conn.fetchval("select version_num from public.alembic_version") == FINAL_HEAD
        assert await conn.fetchval("SELECT to_regclass('costing.group_average_balance')") is None
        assert await _reference_count(conn, "costing.group_average_balance") == 0
        canonical = (
            await conn.fetchrow(
                "SELECT qty_on_hand, value_base, avg_cost, location_costing_group_id, costing_method, status "
                "FROM costing.item_cost WHERE id = $1",
                item_cost_id,
            )
        )
        assert canonical is not None
        assert str(canonical["costing_method"]) == "GROUP_AVERAGE"
        assert canonical["qty_on_hand"] == 30 and canonical["value_base"] == 210 and canonical["avg_cost"] == 7
        assert canonical["location_costing_group_id"] == group_id

        # Downgrade restores the empty 0040 shape; re-upgrade drops it again (rows are not restored).
        down = run_alembic(url, "downgrade", PRIOR_REVISION)
        assert down.returncode == 0, down.stdout + down.stderr
        await _assert_restored_0040_shape(conn)
        assert await conn.fetchval(
            "SELECT count(*) FROM costing.item_cost WHERE id = $1", item_cost_id
        ) == 1
        again = run_alembic(url, "upgrade", "head")
        assert again.returncode == 0, again.stdout + again.stderr
        assert await conn.fetchval("SELECT to_regclass('costing.group_average_balance')") is None
        assert await conn.fetchval(
            "SELECT count(*) FROM costing.item_cost WHERE id = $1", item_cost_id
        ) == 1
    finally:
        if conn is not None:
            await conn.close()
        try:
            await drop_temp_db(db_name)
        except Exception:  # pragma: no cover - defensive cleanup
            pass
