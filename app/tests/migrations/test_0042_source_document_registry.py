"""Tests for migration 0042 — Phase 4 P4-3 / D-09: source-document registry.

``platform.source_document_type`` is a global, code-keyed reference table (no tenant_id, no RLS)
seeded with the 35 source-document type codes used by app code at 0041. The migration also creates
the shape on fresh rebuilds, grants SELECT to the runtime role when it exists, and downgrades by
dropping the lookup only (legacy ``inventory_transaction.source_doc_type/source_doc_id`` columns
and existing ``document_link`` rows are untouched).

Evidence covered here:
* static manifest/head/metadata/seed completeness (35 codes, exact legacy strings incl.
  ``quality.inspection``; ``IMPORT``/``STANDARD`` are not source-document types);
* fresh ``upgrade head``: table/indexes/checks/PK/touch trigger, no RLS/policies/FKs, 35 active
  seed rows, CHECK/unique enforcement, conditional ``platform_app`` SELECT-only grant, downgrade
  and re-upgrade round-trip;
* dirty ``0041 -> 0042``: a legacy transaction with an unregistered free-text source label and an
  existing ``document_link`` row survive upgrade, downgrade and re-upgrade untouched and are NOT
  backfilled with provenance edges.
"""

from __future__ import annotations

import importlib.util
import json
import sys
import uuid
from pathlib import Path
from types import ModuleType

import pytest

from app.tests.utils.phase2_fixtures import create_temp_db, drop_temp_db, run_alembic

REPO_ROOT = Path(__file__).resolve().parents[3]
MIGRATION_PATH = REPO_ROOT / "app" / "migrations" / "versions" / "0042_source_document_registry.py"
HEAD_REVISION = "0042_source_document_registry"
PRIOR_REVISION = "0041_group_average_consolidation"
FINAL_HEAD = "0051_receiving_requirements"

EXPECTED_COLUMNS = (
    "code",
    "label",
    "domain",
    "description",
    "is_active",
    "created_at",
    "updated_at",
    "version",
)

#: Independent expected vocabulary (exhaustive source_doc_type scan of app code at 0041).
EXPECTED_CODES = frozenset(
    {
        "INVENTORY_ADJUSTMENT", "INVENTORY_WORKSHEET", "INVENTORY_TRANSFER", "INVENTORY_DISTRIBUTION",
        "INVENTORY_COUNT", "TRANSFER_ORDER", "ORDER_FULFILLMENT", "ORDER_RETURN",
        "ITEM_RECEIPT", "VENDOR_BILL", "VENDOR_BILL_VARIANCE", "VENDOR_BILL_LANDED_COST_VARIANCE",
        "VENDOR_CREDIT", "VENDOR_RETURN", "SPECIAL_ORDER_LINK", "PURCHASE_ORDER", "STANDALONE",
        "COST_REVALUATION", "COST_REVALUATION_REVERSAL", "COGS_ADJUSTMENT", "COGS_ADJUSTMENT_REVERSAL",
        "LANDED_COST", "LANDED_COST_REVERSAL",
        "ASSEMBLY_BUILD", "ASSEMBLY_UNBUILD", "WIP_TRANSACTION",
        "WMS_INVENTORY_CREATE", "WMS_PUTAWAY_TASK", "WMS_PICK_TASK", "WMS_SHIPMENT",
        "WMS_REPLENISHMENT_TASK", "WMS_STATUS_CHANGE_TASK",
        "quality.inspection", "CONSIGNMENT_TRANSFER", "SALES_ORDER",
    }
)


def _load_migration() -> ModuleType:
    spec = importlib.util.spec_from_file_location("migration_0042_under_test", MIGRATION_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


async def _seed_rows(conn) -> list[dict]:
    return [dict(row) for row in await conn.fetch(
        "SELECT code, label, domain, description, is_active FROM platform.source_document_type ORDER BY code"
    )]


# --------------------------------------------------------------------------- static tests


def test_0042_is_registered_head_and_manifests_include_it() -> None:
    from app.migrations import chain_guard

    revision, down_revision = chain_guard.read_revision_file(MIGRATION_PATH)
    assert revision == HEAD_REVISION
    assert down_revision == PRIOR_REVISION
    assert len(HEAD_REVISION) <= 32

    result = chain_guard.run_guard(chain_guard.DEFAULT_VERSIONS_DIR, chain_guard.DEFAULT_MANIFEST)
    assert result.ok, result.errors
    assert result.revisions[-1] == FINAL_HEAD
    assert result.revisions[-11:] == [PRIOR_REVISION, HEAD_REVISION, "0043_partition_defaults", "0044_reporting_completeness", "0045_defaults_approval_rounds", "0046_outbox_relay", "0047_vendor_credit_location", "0048_attribute_libraries", "0049_supplier_integrations", "0050_carrier_tracking", FINAL_HEAD]

    manifest = json.loads((REPO_ROOT / "design" / "feature-sets.json").read_text(encoding="utf-8"))
    registered = [entry for fs in manifest["feature_sets"] for entry in fs.get("migrations", [])]
    assert f"alembic:{HEAD_REVISION}" in registered
    parallel = json.loads((REPO_ROOT / "design" / "parallel-plan.json").read_text(encoding="utf-8"))
    plan_revisions = [rev for task in parallel["tasks"] for rev in task.get("migration_revisions", [])]
    assert HEAD_REVISION in plan_revisions

    data_model = (REPO_ROOT / "design" / "DATA-MODEL.md").read_text(encoding="utf-8")
    assert f"| M26 | `{HEAD_REVISION}` |" in data_model
    assert "| Platform core | `platform` | 35 |" in data_model


def test_0042_metadata_shape_and_seed_vocabulary() -> None:
    from app.core.models import platform as models

    table = models.source_document_type
    assert table.fullname == "platform.source_document_type"
    assert tuple(column.name for column in table.columns) == EXPECTED_COLUMNS
    assert "tenant_id" not in table.c
    assert models.REVISION_0042_TABLES == (table,)
    assert table in models.ALL_TABLES and len(models.ALL_TABLES) == 35
    assert table.name not in models.APPEND_ONLY_TABLES
    assert table.name not in models.PARTITIONED_TABLES

    pk = [c for c in table.constraints if type(c).__name__ == "PrimaryKeyConstraint"]
    assert len(pk) == 1 and [col.name for col in pk[0].columns] == ["code"]
    checks = {c.name for c in table.constraints if type(c).__name__ == "CheckConstraint"}
    assert checks == {"ck_source_document_type_code_format", "ck_source_document_type_domain"}
    assert {index.name for index in table.indexes} == {"ix_source_document_type_domain"}
    assert not [c for c in table.constraints if type(c).__name__ == "ForeignKeyConstraint"]

    migration = _load_migration()
    codes = [row[0] for row in migration.SOURCE_DOCUMENT_TYPES]
    assert len(codes) == 35 and len(set(codes)) == 35
    assert set(codes) == EXPECTED_CODES == migration.SOURCE_DOCUMENT_TYPE_CODES
    assert "quality.inspection" in codes
    assert "IMPORT" not in codes and "STANDARD" not in codes
    for code, label, domain, description in migration.SOURCE_DOCUMENT_TYPES:
        assert label.strip() and description.strip(), code
        assert code.replace(".", "").replace("_", "").isalnum(), code
        assert domain in {
            "INVENTORY", "PROCUREMENT", "COSTING", "MANUFACTURING", "WMS", "QUALITY", "CONSIGNED", "SALES"
        }, code
    seed_sql = migration.seed_sql()
    assert "ON CONFLICT (code) DO NOTHING" in seed_sql
    assert "quality.inspection" in seed_sql and "ITEM_RECEIPT" in seed_sql and "SALES_ORDER" in seed_sql


# --------------------------------------------------------------------------- DB integration tests


@pytest.mark.integration
async def test_0042_fresh_head_creates_and_seeds_global_registry() -> None:
    import asyncpg
    from asyncpg.exceptions import CheckViolationError, UniqueViolationError

    db_name, url = await create_temp_db("inv_p4_0042_fresh")
    conn = None
    try:
        up = run_alembic(url, "upgrade", "head")
        assert up.returncode == 0, up.stdout + up.stderr
        conn = await asyncpg.connect(url)
        assert await conn.fetchval("select version_num from public.alembic_version") == FINAL_HEAD

        # Shape: exact columns (order/defaults), PK on code, 2 CHECKs, one explicit index, touch trigger.
        columns = [(row["column_name"], row["is_nullable"], row["column_default"]) for row in await conn.fetch(
            "SELECT column_name, is_nullable, column_default FROM information_schema.columns "
            "WHERE table_schema = 'platform' AND table_name = 'source_document_type' ORDER BY ordinal_position"
        )]
        assert tuple(name for name, _null, _default in columns) == EXPECTED_COLUMNS
        defaults = {name: (null, default) for name, null, default in columns}
        assert defaults["code"][0] == "NO" and defaults["label"][0] == "NO" and defaults["domain"][0] == "NO"
        assert defaults["is_active"][0] == "NO" and "true" in defaults["is_active"][1]
        assert defaults["version"][0] == "NO" and "1" in defaults["version"][1]

        constraints = {
            (row["contype"], row["conname"])
            for row in await conn.fetch(
                "SELECT contype::text AS contype, conname FROM pg_constraint "
                "WHERE conrelid = 'platform.source_document_type'::regclass"
            )
        }
        assert ("p", "pk_source_document_type") in constraints
        assert ("c", "ck_source_document_type_code_format") in constraints
        assert ("c", "ck_source_document_type_domain") in constraints
        assert not [row for row in constraints if row[0] == "f"], "global reference table has no FKs"

        indexes = {row["indexname"] for row in await conn.fetch(
            "SELECT indexname FROM pg_indexes WHERE schemaname = 'platform' AND tablename = 'source_document_type'"
        )}
        assert indexes == {"pk_source_document_type", "ix_source_document_type_domain"}
        trigger = await conn.fetchval(
            "SELECT tgname FROM pg_trigger WHERE tgrelid = 'platform.source_document_type'::regclass "
            "AND NOT tgisinternal"
        )
        assert trigger == "trg_source_document_type_touch"

        # Global reference: no tenant_id, no RLS, no policies (all tenants read the same vocabulary).
        assert await conn.fetchval(
            "SELECT relrowsecurity FROM pg_class WHERE oid = 'platform.source_document_type'::regclass"
        ) is False
        assert await conn.fetchval(
            "SELECT count(*) FROM pg_policies WHERE schemaname = 'platform' AND tablename = 'source_document_type'"
        ) == 0

        rows = await _seed_rows(conn)
        assert len(rows) == 35
        assert {row["code"] for row in rows} == EXPECTED_CODES
        assert all(row["is_active"] for row in rows)
        assert all(row["label"] and row["domain"] and row["description"] for row in rows)

        # CHECKs reject malformed code/domain; the PK/unique key rejects a duplicate code.
        with pytest.raises(CheckViolationError):
            await conn.execute(
                "INSERT INTO platform.source_document_type (code, label, domain) "
                "VALUES ('bad code', 'Bad', 'INVENTORY')"
            )
        with pytest.raises(CheckViolationError):
            await conn.execute(
                "INSERT INTO platform.source_document_type (code, label, domain) "
                "VALUES ('VALID_CODE', 'Bad domain', 'NOT_A_DOMAIN')"
            )
        with pytest.raises(UniqueViolationError):
            await conn.execute(
                "INSERT INTO platform.source_document_type (code, label, domain) "
                "VALUES ('ITEM_RECEIPT', 'Duplicate', 'PROCUREMENT')"
            )

        # Touch trigger maintains updated_at on update (system/owner maintenance).
        await conn.execute(
            "UPDATE platform.source_document_type SET created_at = now() - interval '1 day', label = label "
            "WHERE code = 'ITEM_RECEIPT'"
        )
        row = await conn.fetchrow(
            "SELECT created_at, updated_at FROM platform.source_document_type WHERE code = 'ITEM_RECEIPT'"
        )
        assert row["updated_at"] > row["created_at"]

        # Conditional grant: when the runtime role exists it can read the vocabulary, never write it.
        if await conn.fetchval("SELECT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'platform_app')"):
            assert await conn.fetchval(
                "SELECT has_table_privilege('platform_app', 'platform.source_document_type', 'SELECT')"
            ) is True
            for privilege in ("INSERT", "UPDATE", "DELETE"):
                assert await conn.fetchval(
                    "SELECT has_table_privilege('platform_app', 'platform.source_document_type', $1)", privilege
                ) is False, privilege

        # Downgrade removes the lookup only; re-upgrade recreates and re-seeds the same 35 rows.
        down = run_alembic(url, "downgrade", PRIOR_REVISION)
        assert down.returncode == 0, down.stdout + down.stderr
        assert await conn.fetchval("select version_num from public.alembic_version") == PRIOR_REVISION
        assert await conn.fetchval("SELECT to_regclass('platform.source_document_type')") is None
        again = run_alembic(url, "upgrade", "head")
        assert again.returncode == 0, again.stdout + again.stderr
        assert await conn.fetchval("select version_num from public.alembic_version") == FINAL_HEAD
        assert await conn.fetchval("SELECT to_regclass('platform.source_document_type')") is not None
        assert {row["code"] for row in await _seed_rows(conn)} == EXPECTED_CODES
    finally:
        if conn is not None:
            await conn.close()
        try:
            await drop_temp_db(db_name)
        except Exception:  # pragma: no cover - defensive cleanup
            pass


@pytest.mark.integration
async def test_0042_dirty_0041_to_head_preserves_legacy_rows_and_links_and_roundtrips() -> None:
    import asyncpg

    db_name, url = await create_temp_db("inv_p4_0042_dirty")
    conn = None
    try:
        up = run_alembic(url, "upgrade", PRIOR_REVISION)
        assert up.returncode == 0, up.stdout + up.stderr
        conn = await asyncpg.connect(url)
        assert await conn.fetchval("select version_num from public.alembic_version") == PRIOR_REVISION
        assert await conn.fetchval("SELECT to_regclass('platform.source_document_type')") is None

        system_tenant = uuid.UUID("00000000-0000-0000-0000-000000000000")
        txn_id, legacy_doc_id, link_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        await conn.execute(
            "INSERT INTO inventory_ledger.inventory_transaction "
            "(id, tenant_id, transaction_type, transaction_date, ledger_sequence, source_doc_type, "
            " source_doc_id, total_qty_base, total_value_base, idempotency_key) "
            "VALUES ($1, $2, 'T-01', DATE '2026-10-23', 1, 'LEGACY_CUSTOM', $3, 5, 25, 'legacy-0041-row')",
            txn_id, system_tenant, legacy_doc_id,
        )
        await conn.execute(
            "INSERT INTO platform.document_link "
            "(id, tenant_id, link_type, from_type, from_id, to_type, to_id, qty, amount_base) "
            "VALUES ($1, $2, 'LEGACY_LINK', 'LEGACY_CUSTOM', $3, 'INVENTORY_TRANSACTION', $4, 5, 25)",
            link_id, system_tenant, legacy_doc_id, txn_id,
        )

        # 0041 -> 0042: registry appears seeded; legacy row/link are unchanged and NOT backfilled.
        head = run_alembic(url, "upgrade", "head")
        assert head.returncode == 0, head.stdout + head.stderr
        assert await conn.fetchval("select version_num from public.alembic_version") == FINAL_HEAD
        assert {row["code"] for row in await _seed_rows(conn)} == EXPECTED_CODES
        txn = await conn.fetchrow(
            "SELECT source_doc_type, source_doc_id, total_qty_base, total_value_base "
            "FROM inventory_ledger.inventory_transaction WHERE id = $1", txn_id,
        )
        assert txn["source_doc_type"] == "LEGACY_CUSTOM" and txn["source_doc_id"] == legacy_doc_id
        assert txn["total_qty_base"] == 5 and txn["total_value_base"] == 25
        assert await conn.fetchval("SELECT count(*) FROM platform.document_link WHERE id = $1", link_id) == 1
        assert await conn.fetchval(
            "SELECT count(*) FROM platform.document_link WHERE tenant_id = $1 AND to_id = $2 "
            "AND link_type IN ('LEDGER_SOURCE', 'LEDGER_REVERSAL')",
            system_tenant, txn_id,
        ) == 0

        # Downgrade 0042 -> 0041 drops the lookup only: legacy columns + existing edges survive.
        down = run_alembic(url, "downgrade", PRIOR_REVISION)
        assert down.returncode == 0, down.stdout + down.stderr
        assert await conn.fetchval("select version_num from public.alembic_version") == PRIOR_REVISION
        assert await conn.fetchval("SELECT to_regclass('platform.source_document_type')") is None
        txn = await conn.fetchrow(
            "SELECT source_doc_type, source_doc_id FROM inventory_ledger.inventory_transaction WHERE id = $1",
            txn_id,
        )
        assert txn["source_doc_type"] == "LEGACY_CUSTOM" and txn["source_doc_id"] == legacy_doc_id
        assert await conn.fetchval("SELECT count(*) FROM platform.document_link WHERE id = $1", link_id) == 1

        # Re-upgrade recreates/seeds the registry and leaves the legacy row/link untouched again.
        again = run_alembic(url, "upgrade", "head")
        assert again.returncode == 0, again.stdout + again.stderr
        assert await conn.fetchval("select version_num from public.alembic_version") == FINAL_HEAD
        assert {row["code"] for row in await _seed_rows(conn)} == EXPECTED_CODES
        assert await conn.fetchval("SELECT count(*) FROM platform.document_link WHERE id = $1", link_id) == 1
        assert await conn.fetchval(
            "SELECT count(*) FROM platform.document_link WHERE tenant_id = $1 AND to_id = $2 "
            "AND link_type IN ('LEDGER_SOURCE', 'LEDGER_REVERSAL')",
            system_tenant, txn_id,
        ) == 0
    finally:
        if conn is not None:
            await conn.close()
        try:
            await drop_temp_db(db_name)
        except Exception:  # pragma: no cover - defensive cleanup
            pass
