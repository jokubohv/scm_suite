"""Tests for migration 0038: import batch/row identity links (M-21/D-10/C-12).

Fresh-head coverage (columns, CHECKs, FKs, indexes + constraint behaviour) and dirty
0037->0038 coverage (preflight arms for legacy IMPORT adjustments and orphan links, legacy fake
POSTED rows left for post_import repair, downgrade preflight, downgrade/re-upgrade).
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
MIGRATION_PATH = REPO_ROOT / "app" / "migrations" / "versions" / "0038_import_batch_links.py"
HEAD_REVISION = "0038_import_batch_links"
PRIOR_REVISION = "0037_transfer_stage_links"
FK_NAMES = (
    "fk_inventory_adjustment_import_batch_id",
    "fk_inventory_adjustment_import_batch_row_id",
    "fk_inventory_transaction_import_batch_id",
    "fk_import_batch_row_inventory_transaction_id",
)
CHECK_NAMES = (
    "ck_inventory_adjustment_ck_adj_import_batch",
    "ck_inventory_adjustment_ck_adj_import_link",
)
INDEX_NAMES = ("uq_inventory_adjustment_import_row", "ix_adj_import_batch", "ix_txn_import_batch")


def _load_migration() -> ModuleType:
    spec = importlib.util.spec_from_file_location("migration_0038_under_test", MIGRATION_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


# --------------------------------------------------------------------------- static tests


def test_0038_revises_0037_and_is_registered_head() -> None:
    from app.migrations import chain_guard

    revision, down_revision = chain_guard.read_revision_file(MIGRATION_PATH)
    assert revision == HEAD_REVISION
    assert down_revision == PRIOR_REVISION
    assert len(HEAD_REVISION) <= 32

    result = chain_guard.run_guard(chain_guard.DEFAULT_VERSIONS_DIR, chain_guard.DEFAULT_MANIFEST)
    assert result.ok, result.errors
    position = result.revisions.index(HEAD_REVISION)
    assert position > 0 and result.revisions[position - 1] == PRIOR_REVISION
    assert result.revisions[-14:] == [HEAD_REVISION, "0039_serial_projection_writers", "0040_phase3_closure", "0041_group_average_consolidation", "0042_source_document_registry", "0043_partition_defaults", "0044_reporting_completeness", "0045_defaults_approval_rounds", "0046_outbox_relay", "0047_vendor_credit_location", "0048_attribute_libraries", "0049_supplier_integrations", "0050_carrier_tracking", "0051_receiving_requirements"]  # 0038 precedes 0039..0051

    manifest = json.loads((REPO_ROOT / "design" / "feature-sets.json").read_text(encoding="utf-8"))
    registered = [entry for fs in manifest["feature_sets"] for entry in fs.get("migrations", [])]
    assert f"alembic:{HEAD_REVISION}" in registered
    parallel = json.loads((REPO_ROOT / "design" / "parallel-plan.json").read_text(encoding="utf-8"))
    plan_revisions = [rev for task in parallel["tasks"] for rev in task.get("migration_revisions", [])]
    assert HEAD_REVISION in plan_revisions
    data_model = (REPO_ROOT / "design" / "DATA-MODEL.md").read_text(encoding="utf-8")
    assert f"| M22 | `{HEAD_REVISION}` |" in data_model


def test_metadata_declares_import_identity_links() -> None:
    from app.modules.inventory_ledger import tables as ledger_tables

    adjustment = ledger_tables.metadata.tables["inventory_ledger.inventory_adjustment"]
    assert {"import_batch_id", "import_batch_row_id"} <= set(adjustment.c.keys())
    assert adjustment.c["import_batch_id"].nullable is True
    assert adjustment.c["import_batch_row_id"].nullable is True
    adjustment_checks = {c.name for c in adjustment.constraints if c.__class__.__name__ == "CheckConstraint"}
    assert set(CHECK_NAMES) <= adjustment_checks
    adjustment_fks = {c.name for c in adjustment.constraints if c.__class__.__name__ == "ForeignKeyConstraint"}
    assert {"fk_inventory_adjustment_import_batch_id", "fk_inventory_adjustment_import_batch_row_id"} <= adjustment_fks
    adjustment_indexes = {i.name for i in adjustment.indexes}
    assert {"uq_inventory_adjustment_import_row", "ix_adj_import_batch"} <= adjustment_indexes

    row = ledger_tables.metadata.tables["inventory_ledger.import_batch_row"]
    row_fks = {c.name for c in row.constraints if c.__class__.__name__ == "ForeignKeyConstraint"}
    assert "fk_import_batch_row_inventory_transaction_id" in row_fks

    txn = ledger_tables.metadata.tables["inventory_ledger.inventory_transaction"]
    txn_fks = {c.name for c in txn.constraints if c.__class__.__name__ == "ForeignKeyConstraint"}
    assert "fk_inventory_transaction_import_batch_id" in txn_fks
    assert {"uq_txn_idempotency", "uq_txn_reversal", "ix_txn_import_batch"} <= {i.name for i in txn.indexes}

    migration = _load_migration()
    assert migration.revision == HEAD_REVISION and migration.down_revision == PRIOR_REVISION
    assert {name for _child, name, _column, _target in migration.NEW_FKS} == set(FK_NAMES)
    assert {name for _relation, name, _expression in migration.NEW_CHECKS} == set(CHECK_NAMES)


# --------------------------------------------------------------------------- fresh head DB


async def _stage_link_rls(conn: Any) -> tuple[bool, dict[str, Any]]:
    enabled = bool(
        await conn.fetchval(
            "SELECT c.relrowsecurity FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = 'inventory_ledger' AND c.relname = 'transfer_order_stage_link'"
        )
    )
    rows = await conn.fetch(
        "SELECT policyname, cmd, qual, with_check FROM pg_policies "
        "WHERE schemaname = 'inventory_ledger' AND tablename = 'transfer_order_stage_link'"
    )
    return enabled, {row["policyname"]: dict(row) for row in rows}


async def _assert_stage_link_rls(conn: Any) -> None:
    """Baseline refresh (task-31): the 0037 stage-link table must carry tenant RLS + grants."""
    enabled, policies = await _stage_link_rls(conn)
    assert enabled is True, "transfer_order_stage_link must have RLS enabled"
    assert set(policies) == {"tenant_isolation", "system_tenant_read"}, policies
    tenant_policy = policies["tenant_isolation"]
    assert tenant_policy["cmd"] == "ALL", tenant_policy
    assert "current_setting('app.tenant_id'" in (tenant_policy["qual"] or ""), tenant_policy
    assert "current_setting('app.tenant_id'" in (tenant_policy["with_check"] or ""), tenant_policy
    assert "tenant_id" in (tenant_policy["qual"] or ""), tenant_policy
    read_policy = policies["system_tenant_read"]
    assert read_policy["cmd"] == "SELECT", read_policy
    assert "00000000-0000-0000-0000-000000000000" in (read_policy["qual"] or ""), read_policy
    if await conn.fetchval("SELECT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'platform_app')"):
        for privilege in ("SELECT", "INSERT", "UPDATE", "DELETE"):
            assert await conn.fetchval(
                "SELECT has_table_privilege('platform_app', 'inventory_ledger.transfer_order_stage_link', $1)",
                privilege,
            ), privilege



async def _catalog(conn: Any) -> dict[str, Any]:
    constraints = await conn.fetch(
        "SELECT conname, contype, pg_get_constraintdef(oid) AS definition FROM pg_constraint "
        "WHERE conrelid IN ('inventory_ledger.inventory_adjustment'::regclass, "
        "'inventory_ledger.import_batch_row'::regclass, 'inventory_ledger.inventory_transaction'::regclass)"
    )
    indexes = await conn.fetch(
        "SELECT indexname, indexdef FROM pg_indexes WHERE schemaname = 'inventory_ledger'"
    )
    return {
        "constraints": {(row["conname"], row["contype"].decode() if isinstance(row["contype"], bytes) else row["contype"]): row["definition"] for row in constraints},
        "indexes": {row["indexname"]: row["indexdef"] for row in indexes},
    }


@pytest.mark.integration
async def test_fresh_head_installs_import_identity_and_enforces_links() -> None:
    import asyncpg

    db_name, url = await create_temp_db("inv_p3_0038_fresh")
    conn = None
    try:
        up = run_alembic(url, "upgrade", HEAD_REVISION)
        assert up.returncode == 0, up.stdout + up.stderr
        conn = await asyncpg.connect(url)
        assert await conn.fetchval("select version_num from public.alembic_version") == HEAD_REVISION
        catalog = await _catalog(conn)
        for fk in FK_NAMES:
            assert (fk, "f") in catalog["constraints"], fk
        for check in CHECK_NAMES:
            assert (check, "c") in catalog["constraints"], check
        for index in INDEX_NAMES:
            assert index in catalog["indexes"], index
        assert "UNIQUE" in catalog["indexes"]["uq_inventory_adjustment_import_row"]
        assert "WHERE (import_batch_row_id IS NOT NULL)" in catalog["indexes"]["uq_inventory_adjustment_import_row"]
        assert "WHERE (import_batch_id IS NOT NULL)" in catalog["indexes"]["ix_txn_import_batch"]
        assert "import_batch_id" in catalog["constraints"][("ck_inventory_adjustment_ck_adj_import_link", "c")]
        assert "import_batch_id" in catalog["constraints"][("ck_inventory_adjustment_ck_adj_import_batch", "c")]

        columns = await conn.fetch(
            "SELECT column_name, is_nullable FROM information_schema.columns "
            "WHERE table_schema = 'inventory_ledger' AND table_name = 'inventory_adjustment' "
            "AND column_name IN ('import_batch_id','import_batch_row_id')"
        )
        assert {row["column_name"]: row["is_nullable"] for row in columns} == {
            "import_batch_id": "YES",
            "import_batch_row_id": "YES",
        }
        await _assert_stage_link_rls(conn)

        await seed_core(conn)
        batch_id = uuid.uuid4()
        await conn.execute(
            "INSERT INTO inventory_ledger.import_batch "
            "(id, tenant_id, import_type, status, row_count, idempotency_key) "
            "VALUES ($1, $2, 'ADJUSTMENT', 'VALIDATED', 2, $3)",
            batch_id, SYSTEM_TENANT_ID, f"0038-batch-{uuid.uuid4().hex[:8]}",
        )
        row_a, row_b = uuid.uuid4(), uuid.uuid4()
        for number, row_id in ((1, row_a), (2, row_b)):
            await conn.execute(
                "INSERT INTO inventory_ledger.import_batch_row "
                "(id, tenant_id, import_batch_id, row_number, raw_row, status) "
                "VALUES ($1, $2, $3, $4, '{}'::jsonb, 'VALID')",
                row_id, SYSTEM_TENANT_ID, batch_id, number,
            )

        async def _insert_adjustment(**overrides: Any) -> uuid.UUID:
            adjustment_id = uuid.uuid4()
            values = {
                "id": adjustment_id,
                "tenant_id": SYSTEM_TENANT_ID,
                "document_number": f"ADJ-0038-{uuid.uuid4().hex[:8]}",
                "adjustment_source": "MANUAL",
                "import_batch_id": None,
                "import_batch_row_id": None,
            }
            values.update(overrides)
            await conn.execute(
                "INSERT INTO inventory_ledger.inventory_adjustment "
                "(id, tenant_id, document_number, adjustment_source, import_batch_id, import_batch_row_id) "
                "VALUES ($1, $2, $3, $4, $5, $6)",
                values["id"], values["tenant_id"], values["document_number"], values["adjustment_source"],
                values["import_batch_id"], values["import_batch_row_id"],
            )
            return adjustment_id

        # Non-import adjustment without links is still allowed.
        await _insert_adjustment()
        # IMPORT without links (or with only one link) is rejected.
        for overrides in (
            {"adjustment_source": "IMPORT"},
            {"adjustment_source": "IMPORT", "import_batch_id": batch_id},
            {"adjustment_source": "IMPORT", "import_batch_row_id": row_a},
        ):
            with pytest.raises(asyncpg.CheckViolationError):
                await _insert_adjustment(**overrides)
        # A row link without a batch link is rejected for any source.
        with pytest.raises(asyncpg.CheckViolationError):
            await _insert_adjustment(import_batch_row_id=row_a)
        # Non-import adjustments may not carry import links either.
        with pytest.raises(asyncpg.CheckViolationError):
            await _insert_adjustment(import_batch_id=batch_id, import_batch_row_id=row_a)

        # Valid IMPORT adjustment: both links resolve.
        linked_adjustment_id = await _insert_adjustment(
            adjustment_source="IMPORT", import_batch_id=batch_id, import_batch_row_id=row_a
        )
        # One adjustment per import row (partial unique).
        with pytest.raises(asyncpg.UniqueViolationError):
            await _insert_adjustment(
                adjustment_source="IMPORT", import_batch_id=batch_id, import_batch_row_id=row_a
            )
        # Orphan batch / row links are rejected by the FKs.
        with pytest.raises(asyncpg.ForeignKeyViolationError):
            await _insert_adjustment(
                adjustment_source="IMPORT", import_batch_id=uuid.uuid4(), import_batch_row_id=row_b
            )
        with pytest.raises(asyncpg.ForeignKeyViolationError):
            await _insert_adjustment(
                adjustment_source="IMPORT", import_batch_id=batch_id, import_batch_row_id=uuid.uuid4()
            )
        # Two different rows may each own a linked adjustment.
        await _insert_adjustment(adjustment_source="IMPORT", import_batch_id=batch_id, import_batch_row_id=row_b)

        # inventory_transaction.import_batch_id -> import_batch.
        txn_valid = uuid.uuid4()
        await conn.execute(
            "INSERT INTO inventory_ledger.inventory_transaction "
            "(id, tenant_id, transaction_type, transaction_date, ledger_sequence, import_batch_id) "
            "VALUES ($1, $2, 'T-07', DATE '2028-02-15', 9201, $3)",
            txn_valid, SYSTEM_TENANT_ID, batch_id,
        )
        with pytest.raises(asyncpg.ForeignKeyViolationError):
            await conn.execute(
                "INSERT INTO inventory_ledger.inventory_transaction "
                "(id, tenant_id, transaction_type, transaction_date, ledger_sequence, import_batch_id) "
                "VALUES ($1, $2, 'T-07', DATE '2028-02-15', 9202, $3)",
                uuid.uuid4(), SYSTEM_TENANT_ID, uuid.uuid4(),
            )
        # import_batch_row.inventory_transaction_id -> inventory_transaction.
        await conn.execute(
            "UPDATE inventory_ledger.import_batch_row SET inventory_transaction_id = $1 WHERE id = $2",
            txn_valid, row_a,
        )
        with pytest.raises(asyncpg.ForeignKeyViolationError):
            await conn.execute(
                "UPDATE inventory_ledger.import_batch_row SET inventory_transaction_id = $1 WHERE id = $2",
                uuid.uuid4(), row_b,
            )
        assert linked_adjustment_id is not None
    finally:
        if conn is not None:
            await conn.close()
        try:
            await drop_temp_db(db_name)
        except Exception:  # pragma: no cover - defensive cleanup
            pass


# --------------------------------------------------------------------------- dirty path ----


async def _head(conn: Any) -> str:
    return str(await conn.fetchval("select version_num from public.alembic_version"))


async def _legacy_shape(conn: Any) -> None:
    cols = await conn.fetchval(
        "SELECT count(*) FROM information_schema.columns WHERE table_schema = 'inventory_ledger' "
        "AND table_name = 'inventory_adjustment' AND column_name IN ('import_batch_id','import_batch_row_id')"
    )
    assert int(cols) == 0
    catalog = await _catalog(conn)
    names = {name for name, _type in catalog["constraints"]}
    for name in (*FK_NAMES, *CHECK_NAMES):
        assert name not in names, name
    for index in INDEX_NAMES:
        assert index not in catalog["indexes"], index
    enabled, policies = await _stage_link_rls(conn)
    assert enabled is False, "legacy 0037 shape: stage-link RLS gap (no RLS/policies)"
    assert policies == {}


async def _current_shape(conn: Any) -> None:
    catalog = await _catalog(conn)
    for name in FK_NAMES:
        assert (name, "f") in catalog["constraints"], name
    for name in CHECK_NAMES:
        assert (name, "c") in catalog["constraints"], name
    for index in INDEX_NAMES:
        assert index in catalog["indexes"], index
    await _assert_stage_link_rls(conn)


@pytest.mark.integration
async def test_dirty_0037_preflight_legacy_fake_rows_and_downgrade() -> None:
    import asyncpg

    db_name, url = await create_temp_db("inv_p3_0038_dirty")
    conn = None
    try:
        up = run_alembic(url, "upgrade", HEAD_REVISION)
        assert up.returncode == 0, up.stdout + up.stderr
        down = run_alembic(url, "downgrade", PRIOR_REVISION)
        assert down.returncode == 0, down.stdout + down.stderr
        conn = await asyncpg.connect(url)
        assert await _head(conn) == PRIOR_REVISION
        await _legacy_shape(conn)

        await seed_core(conn)
        # Legacy IMPORT adjustment without links would violate the new CHECK -> preflight blocks.
        legacy_import_adjustment = uuid.uuid4()
        await conn.execute(
            "INSERT INTO inventory_ledger.inventory_adjustment "
            "(id, tenant_id, document_number, status, adjustment_source) "
            "VALUES ($1, $2, $3, 'DRAFT', 'IMPORT')",
            legacy_import_adjustment, SYSTEM_TENANT_ID, f"LEG-IMPORT-{uuid.uuid4().hex[:8]}",
        )
        failed = run_alembic(url, "upgrade", HEAD_REVISION)
        output = failed.stdout + failed.stderr
        assert failed.returncode != 0
        assert "Phase 3B import preflight failed (0038" in output, output
        assert "IMPORT adjustment" in output, output
        assert "no DDL was executed and no rows were deleted" in output
        assert await _head(conn) == PRIOR_REVISION
        await _legacy_shape(conn)

        # A legacy fake POSTED row (no transaction link) is NOT blocked: post_import repairs it.
        batch_id, row_id = uuid.uuid4(), uuid.uuid4()
        await conn.execute(
            "UPDATE inventory_ledger.inventory_adjustment SET adjustment_source = 'MANUAL' WHERE id = $1",
            legacy_import_adjustment,
        )
        await conn.execute(
            "INSERT INTO inventory_ledger.import_batch "
            "(id, tenant_id, import_type, status, row_count, success_count, idempotency_key) "
            "VALUES ($1, $2, 'OPENING_BALANCE', 'POSTED', 1, 1, $3)",
            batch_id, SYSTEM_TENANT_ID, f"0038-legacy-{uuid.uuid4().hex[:8]}",
        )
        await conn.execute(
            "INSERT INTO inventory_ledger.import_batch_row "
            "(id, tenant_id, import_batch_id, row_number, raw_row, status, inventory_transaction_id) "
            "VALUES ($1, $2, $3, 1, '{}'::jsonb, 'POSTED', NULL)",
            row_id, SYSTEM_TENANT_ID, batch_id,
        )

        # (a) Orphan import_batch_row.inventory_transaction_id -> preflight blocks.
        orphan_txn_id = uuid.uuid4()
        await conn.execute(
            "UPDATE inventory_ledger.import_batch_row SET inventory_transaction_id = $1 WHERE id = $2",
            orphan_txn_id, row_id,
        )
        failed_row = run_alembic(url, "upgrade", HEAD_REVISION)
        output_row = failed_row.stdout + failed_row.stderr
        assert failed_row.returncode != 0
        assert "import_batch_row.inventory_transaction_id" in output_row, output_row
        assert await _head(conn) == PRIOR_REVISION
        await conn.execute(
            "UPDATE inventory_ledger.import_batch_row SET inventory_transaction_id = NULL WHERE id = $1", row_id
        )

        # Upgrade now succeeds; the fake POSTED row is untouched (post_import resets/re-posts it).
        # (The orphan inventory_transaction.import_batch_id preflight arm is covered by the separate
        # test below: the append-only ledger transaction table cannot be repaired by UPDATE.)
        ok = run_alembic(url, "upgrade", HEAD_REVISION)
        assert ok.returncode == 0, ok.stdout + ok.stderr
        assert await _head(conn) == HEAD_REVISION
        await _current_shape(conn)
        fake_row = await conn.fetchrow(
            "SELECT status, inventory_transaction_id FROM inventory_ledger.import_batch_row WHERE id = $1", row_id
        )
        assert fake_row["status"] == "POSTED" and fake_row["inventory_transaction_id"] is None

        # --- downgrade preflight: an import link blocks dropping the identity columns --------
        import_adjustment = uuid.uuid4()
        await conn.execute(
            "INSERT INTO inventory_ledger.inventory_adjustment "
            "(id, tenant_id, document_number, adjustment_source, import_batch_id, import_batch_row_id) "
            "VALUES ($1, $2, $3, 'IMPORT', $4, $5)",
            import_adjustment, SYSTEM_TENANT_ID, f"IMP-0038-{uuid.uuid4().hex[:8]}", batch_id, row_id,
        )
        blocked = run_alembic(url, "downgrade", PRIOR_REVISION)
        blocked_output = blocked.stdout + blocked.stderr
        assert blocked.returncode != 0
        assert "downgrade preflight failed (0038)" in blocked_output, blocked_output
        assert "import-linked adjustment" in blocked_output, blocked_output
        assert await _head(conn) == HEAD_REVISION
        await _current_shape(conn)

        await conn.execute("DELETE FROM inventory_ledger.inventory_adjustment WHERE id = $1", import_adjustment)
        down2 = run_alembic(url, "downgrade", PRIOR_REVISION)
        assert down2.returncode == 0, down2.stdout + down2.stderr
        assert await _head(conn) == PRIOR_REVISION
        await _legacy_shape(conn)
        # Rows survived the downgrade (no deletion); the legacy fake row is still there.
        assert int(await conn.fetchval(
            "SELECT count(*) FROM inventory_ledger.import_batch_row WHERE import_batch_id = $1", batch_id
        )) == 1

        # Re-upgrade restores the 0038 shape.
        reup = run_alembic(url, "upgrade", HEAD_REVISION)
        assert reup.returncode == 0, reup.stdout + reup.stderr
        assert await _head(conn) == HEAD_REVISION
        await _current_shape(conn)
        again = run_alembic(url, "upgrade", HEAD_REVISION)
        assert again.returncode == 0, again.stdout + again.stderr
    finally:
        if conn is not None:
            await conn.close()
        try:
            await drop_temp_db(db_name)
        except Exception:  # pragma: no cover - defensive cleanup
            pass

@pytest.mark.integration
async def test_dirty_0037_transaction_import_batch_orphan_preflight() -> None:
    """Orphan ``inventory_transaction.import_batch_id`` blocks 0038 before any DDL (append-only txn)."""
    import asyncpg

    db_name, url = await create_temp_db("inv_p3_0038_txnorphan")
    conn = None
    try:
        up = run_alembic(url, "upgrade", HEAD_REVISION)
        assert up.returncode == 0, up.stdout + up.stderr
        down = run_alembic(url, "downgrade", PRIOR_REVISION)
        assert down.returncode == 0, down.stdout + down.stderr
        conn = await asyncpg.connect(url)
        assert await _head(conn) == PRIOR_REVISION
        await _legacy_shape(conn)
        orphan_txn = uuid.uuid4()
        await conn.execute(
            "INSERT INTO inventory_ledger.inventory_transaction "
            "(id, tenant_id, transaction_type, transaction_date, ledger_sequence, import_batch_id) "
            "VALUES ($1, $2, 'T-07', DATE '2028-02-15', 9301, $3)",
            orphan_txn, SYSTEM_TENANT_ID, uuid.uuid4(),
        )
        failed_txn = run_alembic(url, "upgrade", HEAD_REVISION)
        output_txn = failed_txn.stdout + failed_txn.stderr
        assert failed_txn.returncode != 0
        assert "Phase 3B import preflight failed (0038" in output_txn, output_txn
        assert "inventory_transaction.import_batch_id" in output_txn, output_txn
        assert "no DDL was executed and no rows were deleted" in output_txn, output_txn
        assert await _head(conn) == PRIOR_REVISION
        await _legacy_shape(conn)  # no DDL, no columns/indexes added
        # The transaction row is preserved (append-only): no deletion on failure.
        assert await conn.fetchval(
            "SELECT count(*) FROM inventory_ledger.inventory_transaction WHERE id = $1", orphan_txn
        ) == 1
    finally:
        if conn is not None:
            await conn.close()
        try:
            await drop_temp_db(db_name)
        except Exception:  # pragma: no cover - defensive cleanup
            pass
