"""Tests for migration 0040: Phase 3 closure (W1 retirements, F2 period flags, W4 immutability).

Static: registered head; metadata no longer declares the retired columns/indexes; the owned
columns (``inventory_balance.value_base``, ``cost_ledger_entry.period_shifted``,
``cost_variance.fiscal_period_id``) remain.

Fresh-head behavioural probes on a disposable database:
* retired columns are gone;
* append-only facts reject UPDATE/DELETE; the audited ``app.immutable_maintenance`` exception allows
  the mutation and writes a ``platform.audit_event`` row with the reason;
* a POSTED ledger document is immutable except POSTED -> REVERSED; DELETE is denied; the
  maintenance exception is audited;
* ``cost_variance`` is immutable except OPEN -> CLOSED;
* transfer-order identity fields are frozen after approval; DRAFT orders can be deleted;
* downgrade restores the columns/triggers (values are not restored), re-upgrade drops them again.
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
MIGRATION_PATH = REPO_ROOT / "app" / "migrations" / "versions" / "0040_phase3_closure.py"
HEAD_REVISION = "0040_phase3_closure"
PRIOR_REVISION = "0039_serial_projection_writers"
NEXT_REVISION = "0041_group_average_consolidation"
FINAL_HEAD = "0051_receiving_requirements"

#: (schema, table, column) retired by 0040.
RETIRED_COLUMNS = (
    ("inventory_ledger", "inventory_balance_lot", "qty_committed"),
    ("inventory_ledger", "inventory_balance_lot", "expiry_date"),
    ("traceability", "serial_number", "customer_ref"),
    ("traceability", "serial_number", "specific_cost"),
    ("traceability", "serial_number_history", "customer_ref"),
    ("inventory_ledger", "transfer_order", "posted_transaction_id"),
    ("inventory_ledger", "transfer_order_line", "qty_committed"),
)


def _load_migration() -> ModuleType:
    spec = importlib.util.spec_from_file_location("migration_0040_under_test", MIGRATION_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


# --------------------------------------------------------------------------- static tests


def test_0040_is_registered_head_and_manifests_include_it() -> None:
    from app.migrations import chain_guard

    revision, down_revision = chain_guard.read_revision_file(MIGRATION_PATH)
    assert revision == HEAD_REVISION
    assert down_revision == PRIOR_REVISION
    assert len(HEAD_REVISION) <= 32

    result = chain_guard.run_guard(chain_guard.DEFAULT_VERSIONS_DIR, chain_guard.DEFAULT_MANIFEST)
    assert result.ok, result.errors
    assert result.revisions[-13:] == [PRIOR_REVISION, HEAD_REVISION, NEXT_REVISION, "0042_source_document_registry", "0043_partition_defaults", "0044_reporting_completeness", "0045_defaults_approval_rounds", "0046_outbox_relay", "0047_vendor_credit_location", "0048_attribute_libraries", "0049_supplier_integrations", "0050_carrier_tracking", "0051_receiving_requirements"]

    manifest = json.loads((REPO_ROOT / "design" / "feature-sets.json").read_text(encoding="utf-8"))
    registered = [entry for fs in manifest["feature_sets"] for entry in fs.get("migrations", [])]
    assert f"alembic:{HEAD_REVISION}" in registered
    parallel = json.loads((REPO_ROOT / "design" / "parallel-plan.json").read_text(encoding="utf-8"))
    plan_revisions = [rev for task in parallel["tasks"] for rev in task.get("migration_revisions", [])]
    assert HEAD_REVISION in plan_revisions
    data_model = (REPO_ROOT / "design" / "DATA-MODEL.md").read_text(encoding="utf-8")
    assert f"| M24 | `{HEAD_REVISION}` |" in data_model

    migration = _load_migration()
    assert migration.revision == HEAD_REVISION and migration.down_revision == PRIOR_REVISION
    for name in (
        "PLATFORM_HELPER",
        "POSTED_DOC_GUARD",
        "TRANSFER_ORDER_GUARD",
        "TRANSFER_ORDER_LINE_GUARD",
        "COST_VARIANCE_GUARD",
        "NEW_REJECT_MUTATION",
        "OLD_REJECT_MUTATION",
    ):
        assert getattr(migration, name)


def test_0040_metadata_retires_columns_and_keeps_owned_projections() -> None:
    from app.modules.costing import tables as costing
    from app.modules.inventory_ledger import tables as ledger
    from app.modules.traceability_numbered import tables as numbered

    metadata = {
        ("inventory_ledger", "inventory_balance_lot"): ledger.inventory_balance_lot,
        ("traceability", "serial_number"): numbered.serial_number,
        ("traceability", "serial_number_history"): numbered.serial_number_history,
        ("inventory_ledger", "transfer_order"): ledger.transfer_order,
        ("inventory_ledger", "transfer_order_line"): ledger.transfer_order_line,
    }
    for schema, table, column in RETIRED_COLUMNS:
        rel = metadata[(schema, table)]
        assert column not in {c.name for c in rel.columns}, (schema, table, column)

    # The balance value projection stays and is now owned (C-10 gate).
    assert "value_base" in {c.name for c in ledger.inventory_balance.columns}
    # F2 / W1 writer columns stay.
    assert "period_shifted" in {c.name for c in costing.cost_ledger_entry.columns}
    assert "fiscal_period_id" in {c.name for c in costing.cost_variance.columns}
    # Retired indexes / checks are gone from metadata.
    to_indexes = {index.name for index in ledger.transfer_order.indexes}
    assert "uq_transfer_order_posted_txn" not in to_indexes
    lot_indexes = {index.name for index in ledger.inventory_balance_lot.indexes}
    assert "ix_balance_lot_expiry" not in lot_indexes
    serial_checks = {c.name for c in numbered.serial_number.constraints if getattr(c, "name", None)}
    # M9: the DDL-compiled name was ck_serial_number_ck_serial_specific_cost (naming convention
    # prefixes ck_serial_number_); after the column drop no constraint may reference specific_cost.
    assert "ck_serial_number_ck_serial_specific_cost" not in serial_checks
    assert not any("specific_cost" in str(getattr(c, "sqltext", "")) for c in numbered.serial_number.constraints)
    assert not any("specific_cost" in str(getattr(c, "sqltext", "")) for c in numbered.serial_number_history.constraints)


# --------------------------------------------------------------------------- fresh-head behaviour


async def _columns(conn: Any, schema: str, table: str) -> set[str]:
    rows = await conn.fetch(
        "SELECT column_name FROM information_schema.columns WHERE table_schema = $1 AND table_name = $2",
        schema,
        table,
    )
    return {row["column_name"] for row in rows}


async def _add_location(conn: Any, tenant: str, code: str) -> uuid.UUID:
    location_id = uuid.uuid4()
    await conn.execute(
        "INSERT INTO traceability.location (id, tenant_id, code, name, location_type) "
        "VALUES ($1, $2, $3, $4, 'WAREHOUSE')",
        location_id,
        tenant,
        code,
        code,
    )
    return location_id


async def _audit_rows(conn: Any, tenant: str, reason: str) -> list[dict[str, Any]]:
    rows = await conn.fetch(
        "SELECT action, resource_type, resource_id, diff FROM platform.audit_event "
        "WHERE tenant_id = $1 AND action = 'immutability.maintenance_override' "
        "AND diff ->> 'reason' = $2 ORDER BY occurred_at",
        tenant,
        reason,
    )
    audits = []
    for row in rows:
        item = dict(row)
        if isinstance(item.get("diff"), str):
            item["diff"] = json.loads(item["diff"])
        audits.append(item)
    return audits


@pytest.mark.integration
async def test_0040_fresh_head_retires_columns_and_enforces_posted_immutability() -> None:
    import asyncpg

    db_name, url = await create_temp_db("inv_p3_0040_fresh")
    conn = None
    try:
        up = run_alembic(url, "upgrade", "head")
        assert up.returncode == 0, up.stdout + up.stderr
        conn = await asyncpg.connect(url)
        assert await conn.fetchval("select version_num from public.alembic_version") in {HEAD_REVISION, FINAL_HEAD}

        # 1. Retired columns are gone on a fresh head DB.
        for schema, table, column in RETIRED_COLUMNS:
            assert column not in await _columns(conn, schema, table), (schema, table, column)
        serial_constraints = {
            row["conname"]
            for row in await conn.fetch(
                "SELECT conname FROM pg_constraint WHERE conrelid = 'traceability.serial_number'::regclass"
            )
        }
        # M9: prove the *actual* compiled constraint name is gone (not a vacuous name check).
        assert "ck_serial_number_ck_serial_specific_cost" not in serial_constraints
        assert "value_base" in await _columns(conn, "inventory_ledger", "inventory_balance")
        assert "period_shifted" in await _columns(conn, "costing", "cost_ledger_entry")
        assert "fiscal_period_id" in await _columns(conn, "costing", "cost_variance")

        # 2. Guard triggers/functions are installed.
        triggers = {
            row["tgname"]
            for row in await conn.fetch(
                "SELECT tgname FROM pg_trigger WHERE NOT tgisinternal AND tgname LIKE ANY($1::text[])",
                [
                    "%posted_guard%",
                    "trg_cost_variance_guard",
                    "trg_transfer_order_guard",
                    "trg_transfer_order_line_guard",
                    "trg_inventory_count_posted_immutable",
                ],
            )
        }
        for expected in (
            "trg_inventory_adjustment_posted_guard",
            "trg_inventory_worksheet_posted_guard",
            "trg_inventory_transfer_posted_guard",
            "trg_inventory_distribution_posted_guard",
            "trg_cogs_adjustment_posted_guard",
            "trg_landed_cost_posted_guard",
            "trg_cost_revaluation_posted_guard",
            "trg_consignment_transfer_posted_guard",
            "trg_cost_variance_guard",
            "trg_transfer_order_guard",
            "trg_transfer_order_line_guard",
            "trg_inventory_count_posted_immutable",
        ):
            assert expected in triggers, expected

        core = await seed_core(conn)
        tenant = SYSTEM_TENANT_ID

        # 3. Append-only ledger facts: UPDATE/DELETE rejected; audited maintenance exception allows
        #    an UPDATE and records the reason in platform.audit_event.
        txn_id, line_id = uuid.uuid4(), uuid.uuid4()
        await conn.execute(
            "INSERT INTO inventory_ledger.inventory_transaction "
            "(id, tenant_id, transaction_type, transaction_date, ledger_sequence) "
            "VALUES ($1, $2, 'T-07', DATE '2028-02-15', 7001)",
            txn_id,
            tenant,
        )
        await conn.execute(
            "INSERT INTO inventory_ledger.inventory_transaction_line "
            "(id, tenant_id, inventory_transaction_id, line_number, item_id, location_id, inventory_status_id, "
            " qty_uom, qty_base, movement_type, transaction_date) "
            "VALUES ($1, $2, $3, 1, $4, $5, $6, 1, 1, 'ADJUSTMENT', DATE '2028-02-15')",
            line_id,
            tenant,
            txn_id,
            core["item_id"],
            core["location_id"],
            core["status_id"],
        )
        with pytest.raises(asyncpg.IntegrityConstraintViolationError, match="append-only"):
            await conn.execute("UPDATE inventory_ledger.inventory_transaction SET transaction_type = 'T-07' WHERE id = $1", txn_id)
        with pytest.raises(asyncpg.IntegrityConstraintViolationError, match="append-only"):
            await conn.execute("DELETE FROM inventory_ledger.inventory_transaction_line WHERE id = $1", line_id)

        reason = "test:0040-maintenance-override"
        async with conn.transaction():
            await conn.execute(f"SET LOCAL app.immutable_maintenance = '{reason}'")
            await conn.execute(
                "UPDATE inventory_ledger.inventory_transaction SET memo = 'maintenance-probe' WHERE id = $1",
                txn_id,
            )
        audits = await _audit_rows(conn, tenant, reason)
        assert audits, "maintenance override must write a platform.audit_event row"
        assert audits[-1]["action"] == "immutability.maintenance_override"
        assert audits[-1]["resource_type"] == "inventory_ledger.inventory_transaction"
        assert str(audits[-1]["resource_id"]) == str(txn_id)
        assert audits[-1]["diff"]["operation"] == "UPDATE"
        assert audits[-1]["diff"]["reason"] == reason

        # 4. POSTED ledger document: only POSTED -> REVERSED is allowed; DELETE denied.
        adj_id = uuid.uuid4()
        await conn.execute(
            "INSERT INTO inventory_ledger.inventory_adjustment (id, tenant_id, document_number, status) "
            "VALUES ($1, $2, $3, 'POSTED')",
            adj_id,
            tenant,
            f"ADJ-0040-{uuid.uuid4().hex[:8]}",
        )
        with pytest.raises(asyncpg.IntegrityConstraintViolationError, match="immutable after posting"):
            await conn.execute("UPDATE inventory_ledger.inventory_adjustment SET status = 'DRAFT' WHERE id = $1", adj_id)
        with pytest.raises(asyncpg.IntegrityConstraintViolationError, match="cannot be deleted"):
            await conn.execute("DELETE FROM inventory_ledger.inventory_adjustment WHERE id = $1", adj_id)

        # M1: a same-statement business-field edit must NOT ride the POSTED -> REVERSED transition.
        adj2_id = uuid.uuid4()
        await conn.execute(
            "INSERT INTO inventory_ledger.inventory_adjustment (id, tenant_id, document_number, status, memo) "
            "VALUES ($1, $2, $3, 'POSTED', 'original-memo')",
            adj2_id,
            tenant,
            f"ADJ-0040-B-{uuid.uuid4().hex[:8]}",
        )
        with pytest.raises(asyncpg.IntegrityConstraintViolationError, match="POSTED -> REVERSED may only change"):
            await conn.execute(
                "UPDATE inventory_ledger.inventory_adjustment SET status = 'REVERSED', memo = 'silent-edit' WHERE id = $1",
                adj2_id,
            )
        # The plain reversal transition (status + audit columns only) is allowed.
        await conn.execute("UPDATE inventory_ledger.inventory_adjustment SET status = 'REVERSED' WHERE id = $1", adj2_id)
        with pytest.raises(asyncpg.IntegrityConstraintViolationError, match="terminal status"):
            await conn.execute("UPDATE inventory_ledger.inventory_adjustment SET memo = 'x' WHERE id = $1", adj2_id)

        await conn.execute("UPDATE inventory_ledger.inventory_adjustment SET status = 'REVERSED' WHERE id = $1", adj_id)
        with pytest.raises(asyncpg.IntegrityConstraintViolationError, match="terminal status"):
            await conn.execute("UPDATE inventory_ledger.inventory_adjustment SET memo = 'x' WHERE id = $1", adj_id)

        # M1: cost_revaluation reversal legitimately writes scope (reversal_transaction_id) together
        # with POSTED -> REVERSED; that stays allowed by the reversal allowlist.
        reval_id = uuid.uuid4()
        await conn.execute(
            "INSERT INTO costing.cost_revaluation "
            "(id, tenant_id, revaluation_type, scope, status, reason, posted_transaction_id) "
            "VALUES ($1, $2, 'STANDARD_CHANGE', '{}'::jsonb, 'POSTED', '0040 reversal scope probe', $3)",
            reval_id,
            tenant,
            txn_id,
        )
        await conn.execute(
            "UPDATE costing.cost_revaluation SET status = 'REVERSED', "
            "scope = jsonb_set(scope, '{reversal_transaction_id}', to_jsonb($2::text)) WHERE id = $1",
            reval_id,
            str(uuid.uuid4()),
        )
        with pytest.raises(asyncpg.IntegrityConstraintViolationError, match="terminal status"):
            await conn.execute(
                "UPDATE costing.cost_revaluation SET scope = '{}'::jsonb WHERE id = $1", reval_id
            )
        async with conn.transaction():
            await conn.execute(f"SET LOCAL app.immutable_maintenance = '{reason}'")
            await conn.execute("UPDATE inventory_ledger.inventory_adjustment SET status = 'DRAFT' WHERE id = $1", adj_id)

        # 5. cost_variance: immutable fact except OPEN -> CLOSED; DELETE denied.
        variance_id = uuid.uuid4()
        await conn.execute(
            "INSERT INTO costing.cost_variance "
            "(id, tenant_id, variance_type, item_id, amount_base, account_ref, status) "
            "VALUES ($1, $2, 'PURCHASE_PRICE', $3, 5, 'VARIANCE', 'OPEN')",
            variance_id,
            tenant,
            core["item_id"],
        )
        with pytest.raises(asyncpg.IntegrityConstraintViolationError, match="immutable except OPEN -> CLOSED"):
            await conn.execute("UPDATE costing.cost_variance SET amount_base = 9 WHERE id = $1", variance_id)
        with pytest.raises(asyncpg.IntegrityConstraintViolationError, match="immutable facts"):
            await conn.execute("DELETE FROM costing.cost_variance WHERE id = $1", variance_id)
        await conn.execute(
            "UPDATE costing.cost_variance SET status = 'CLOSED', detail = '{\"processed_by\":\"test\"}'::jsonb WHERE id = $1",
            variance_id,
        )
        with pytest.raises(asyncpg.IntegrityConstraintViolationError, match="immutable except OPEN -> CLOSED"):
            await conn.execute("UPDATE costing.cost_variance SET detail = '{}'::jsonb WHERE id = $1", variance_id)

        # 6. Transfer order: identity/quantity fields frozen after approval; lifecycle status may move;
        #    non-DRAFT rows cannot be deleted, DRAFT orders can.
        destination = await _add_location(conn, tenant, f"P40-DEST-{uuid.uuid4().hex[:5]}")
        order_id = uuid.uuid4()
        await conn.execute(
            "INSERT INTO inventory_ledger.transfer_order "
            "(id, tenant_id, document_number, status, from_location_id, to_location_id) "
            "VALUES ($1, $2, $3, 'APPROVED', $4, $5)",
            order_id,
            tenant,
            f"TO-0040-{uuid.uuid4().hex[:8]}",
            core["location_id"],
            destination,
        )
        with pytest.raises(asyncpg.IntegrityConstraintViolationError, match="identity/quantity fields are immutable"):
            await conn.execute(
                "UPDATE inventory_ledger.transfer_order SET in_transit_ownership = 'EXW' WHERE id = $1", order_id
            )
        with pytest.raises(asyncpg.IntegrityConstraintViolationError, match="cannot be deleted"):
            await conn.execute("DELETE FROM inventory_ledger.transfer_order WHERE id = $1", order_id)
        await conn.execute("UPDATE inventory_ledger.transfer_order SET status = 'CLOSED' WHERE id = $1", order_id)
        with pytest.raises(asyncpg.IntegrityConstraintViolationError, match="terminal status"):
            await conn.execute("UPDATE inventory_ledger.transfer_order SET memo = 'x' WHERE id = $1", order_id)

        draft_id = uuid.uuid4()
        await conn.execute(
            "INSERT INTO inventory_ledger.transfer_order "
            "(id, tenant_id, document_number, status, from_location_id, to_location_id) "
            "VALUES ($1, $2, $3, 'DRAFT', $4, $5)",
            draft_id,
            tenant,
            f"TO-0040-D-{uuid.uuid4().hex[:8]}",
            core["location_id"],
            destination,
        )
        await conn.execute("DELETE FROM inventory_ledger.transfer_order WHERE id = $1", draft_id)

        # 7. Downgrade restores columns/triggers; re-upgrade retires them again.
        down = run_alembic(url, "downgrade", PRIOR_REVISION)
        assert down.returncode == 0, down.stdout + down.stderr
        assert await conn.fetchval("select version_num from public.alembic_version") == PRIOR_REVISION
        for schema, table, column in RETIRED_COLUMNS:
            assert column in await _columns(conn, schema, table), (schema, table, column)
        restored_constraints = {
            row["conname"]
            for row in await conn.fetch(
                "SELECT conname FROM pg_constraint WHERE conrelid = 'traceability.serial_number'::regclass"
            )
        }
        assert "ck_serial_number_ck_serial_specific_cost" in restored_constraints
        remaining = {
            row["tgname"]
            for row in await conn.fetch(
                "SELECT tgname FROM pg_trigger WHERE NOT tgisinternal AND tgname IN "
                "('trg_inventory_adjustment_posted_guard','trg_cost_variance_guard','trg_transfer_order_guard')"
            )
        }
        assert remaining == set()
        again = run_alembic(url, "upgrade", "head")
        assert again.returncode == 0, again.stdout + again.stderr
        for schema, table, column in RETIRED_COLUMNS:
            assert column not in await _columns(conn, schema, table), (schema, table, column)
    finally:
        if conn is not None:
            await conn.close()
        try:
            await drop_temp_db(db_name)
        except Exception:  # pragma: no cover - defensive cleanup
            pass
