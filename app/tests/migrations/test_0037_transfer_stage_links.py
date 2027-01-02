"""Tests for migration 0037: M-14 stage links, D-02 ownership, D-04 whole-line, G-14/M-16, D-08 LOT.

Fresh-head coverage (catalog + constraint behaviour) and dirty 0036->0037 coverage (preflight, legacy
backfill, downgrade preflight, downgrade/re-upgrade) on disposable Postgres databases.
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
    insert_transaction,
    run_alembic,
    seed_core,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
MIGRATION_PATH = REPO_ROOT / "app" / "migrations" / "versions" / "0037_transfer_stage_links.py"
HEAD_REVISION = "0037_transfer_stage_links"
PRIOR_REVISION = "0036_default_partitions"
LEGACY_METHODS = ("AVERAGE", "FIFO", "LIFO", "STANDARD", "GROUP_AVERAGE", "SPECIFIC")
CHECK_7 = "ck_item_inventory_item_inventory_costing_method"


def _load_migration() -> ModuleType:
    spec = importlib.util.spec_from_file_location("migration_0037_under_test", MIGRATION_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


# --------------------------------------------------------------------------- static tests


def test_0037_revises_0036_and_is_registered_head() -> None:
    from app.migrations import chain_guard

    revision, down_revision = chain_guard.read_revision_file(MIGRATION_PATH)
    assert revision == HEAD_REVISION
    assert down_revision == PRIOR_REVISION
    assert len(HEAD_REVISION) <= 32

    result = chain_guard.run_guard(chain_guard.DEFAULT_VERSIONS_DIR, chain_guard.DEFAULT_MANIFEST)
    assert result.ok, result.errors
    assert result.revisions[-16:] == [PRIOR_REVISION, HEAD_REVISION, "0038_import_batch_links", "0039_serial_projection_writers", "0040_phase3_closure", "0041_group_average_consolidation", "0042_source_document_registry", "0043_partition_defaults", "0044_reporting_completeness", "0045_defaults_approval_rounds", "0046_outbox_relay", "0047_vendor_credit_location", "0048_attribute_libraries", "0049_supplier_integrations", "0050_carrier_tracking", "0051_receiving_requirements"]

    manifest = json.loads((REPO_ROOT / "design" / "feature-sets.json").read_text(encoding="utf-8"))
    registered = [entry for fs in manifest["feature_sets"] for entry in fs.get("migrations", [])]
    assert f"alembic:{HEAD_REVISION}" in registered
    parallel = json.loads((REPO_ROOT / "design" / "parallel-plan.json").read_text(encoding="utf-8"))
    plan_revisions = [rev for task in parallel["tasks"] for rev in task.get("migration_revisions", [])]
    assert HEAD_REVISION in plan_revisions
    data_model = (REPO_ROOT / "design" / "DATA-MODEL.md").read_text(encoding="utf-8")
    assert f"| M21 | `{HEAD_REVISION}` |" in data_model


def test_metadata_declares_stage_links_whole_line_ownership_and_lot() -> None:
    from app.modules.inventory_ledger import tables as ledger_tables

    stage = ledger_tables.metadata.tables["inventory_ledger.transfer_order_stage_link"]
    assert {
        "id", "tenant_id", "transfer_order_id", "transfer_order_line_id", "line_number", "role",
        "inventory_transaction_id", "qty", "source_doc_type", "source_doc_id", "source_line_ref",
    } <= set(stage.c.keys())
    unique_names = {c.name for c in stage.constraints if c.__class__.__name__ == "UniqueConstraint"}
    assert "uq_to_stage_line_role" in unique_names
    check_names = {c.name for c in stage.constraints if c.__class__.__name__ == "CheckConstraint"}
    assert "ck_transfer_order_stage_link_ck_to_stage_role" in check_names
    assert "ck_transfer_order_stage_link_ck_to_stage_qty" in check_names

    in_transit = ledger_tables.metadata.tables["inventory_ledger.inventory_in_transit"]
    assert "in_transit_ownership" in in_transit.c and "holder_location_id" in in_transit.c
    assert in_transit.c["holder_location_id"].nullable is False
    assert in_transit.c["in_transit_ownership"].nullable is False
    in_transit_checks = {c.name for c in in_transit.constraints if c.__class__.__name__ == "CheckConstraint"}
    assert {
        "ck_inventory_in_transit_ck_in_transit_ownership",
        "ck_inventory_in_transit_ck_in_transit_holder",
        "ck_inventory_in_transit_ck_in_transit_state",
    } <= in_transit_checks

    order = ledger_tables.metadata.tables["inventory_ledger.transfer_order"]
    assert "ck_transfer_order_ck_to_in_transit_ownership" in {
        c.name for c in order.constraints if c.__class__.__name__ == "CheckConstraint"
    }
    line = ledger_tables.metadata.tables["inventory_ledger.transfer_order_line"]
    line_checks = {c.name for c in line.constraints if c.__class__.__name__ == "CheckConstraint"}
    assert {
        "ck_transfer_order_line_ck_to_fulfilled_whole",
        "ck_transfer_order_line_ck_to_received_whole",
        "ck_transfer_order_line_ck_to_in_transit",
        "ck_transfer_order_line_ck_to_qty_closed",
    } <= line_checks

    # D-08: the item master shared vocabulary now includes LOT.
    from app.modules.costing.methods import COSTING_METHODS
    from app.modules.item_master import tables as item_tables

    assert "LOT" in COSTING_METHODS
    inventory = item_tables.metadata.tables["item_master.item_inventory"]
    inventory_checks = {c.name for c in inventory.constraints if c.__class__.__name__ == "CheckConstraint"}
    assert CHECK_7 in inventory_checks

    migration = _load_migration()
    assert migration.revision == HEAD_REVISION
    assert migration.down_revision == PRIOR_REVISION
    assert "LOT" in migration.COSTING_METHODS_7 and "LOT" not in migration.COSTING_METHODS_6


# --------------------------------------------------------------------------- fresh head DB


async def _catalog(conn: Any) -> dict[str, Any]:
    constraints = await conn.fetch(
        "SELECT conname, contype, pg_get_constraintdef(oid) AS definition "
        "FROM pg_constraint WHERE conrelid = ANY($1::regclass[])",
        [
            "inventory_ledger.transfer_order_stage_link",
            "inventory_ledger.transfer_order",
            "inventory_ledger.transfer_order_line",
            "inventory_ledger.inventory_in_transit",
            "item_master.item_inventory",
        ],
    )
    def _type(row: Any) -> str:
        value = row["contype"]
        return value.decode() if isinstance(value, bytes) else str(value)

    return {(row["conname"], _type(row)): row["definition"] for row in constraints}


@pytest.mark.integration
async def test_fresh_head_installs_stage_links_whole_line_ownership_and_lot() -> None:
    import asyncpg

    db_name, url = await create_temp_db("inv_p3_0037_fresh")
    conn = None
    try:
        up = run_alembic(url, "upgrade", HEAD_REVISION)
        assert up.returncode == 0, up.stdout + up.stderr
        conn = await asyncpg.connect(url)
        assert await conn.fetchval("select version_num from public.alembic_version") == HEAD_REVISION
        catalog = await _catalog(conn)
        names = {name for name, _type in catalog}
        assert {
            "pk_transfer_order_stage_link",
            "uq_to_stage_line_role",
            "fk_to_stage_order",
            "fk_to_stage_line",
            "fk_transfer_order_stage_link_inventory_transaction_id",
            "fk_transfer_order_stage_link_tenant",
            "ck_transfer_order_stage_link_ck_to_stage_role",
            "ck_transfer_order_stage_link_ck_to_stage_qty",
        } <= names
        assert "ck_inventory_in_transit_ck_in_transit_ownership" in names
        assert "ck_inventory_in_transit_ck_in_transit_holder" in names
        assert "ck_inventory_in_transit_ck_in_transit_state" in names
        for check in (
            "ck_transfer_order_ck_to_in_transit_ownership",
            "ck_transfer_order_line_ck_to_fulfilled_whole",
            "ck_transfer_order_line_ck_to_received_whole",
            "ck_transfer_order_line_ck_to_in_transit",
            "ck_transfer_order_line_ck_to_qty_closed",
        ):
            assert check in names, check

        # D-08: the installed item_inventory check allows the 7 methods incl. LOT.
        assert CHECK_7 in names
        definition = catalog[(CHECK_7, "c")]
        for method in (*LEGACY_METHODS, "LOT"):
            assert f"'{method}'" in definition, method

        columns = await conn.fetch(
            "SELECT column_name, is_nullable, column_default FROM information_schema.columns "
            "WHERE table_schema = 'inventory_ledger' AND table_name = 'inventory_in_transit'"
        )
        by_name = {row["column_name"]: row for row in columns}
        assert by_name["in_transit_ownership"]["is_nullable"] == "NO"
        assert "DAP" in (by_name["in_transit_ownership"]["column_default"] or "")
        assert by_name["holder_location_id"]["is_nullable"] == "NO"
        order_default = await conn.fetchval(
            "SELECT column_default FROM information_schema.columns WHERE table_schema = 'inventory_ledger' "
            "AND table_name = 'transfer_order' AND column_name = 'in_transit_ownership'"
        )
        assert "DAP" in (order_default or "")

        # ---- behaviour: item_master costing_method ------------------------------------------
        core = await seed_core(conn)
        await conn.execute(
            "INSERT INTO item_master.item_inventory (tenant_id, item_id, costing_method) VALUES ($1, $2, 'LOT')",
            SYSTEM_TENANT_ID,
            core["item_id"],
        )
        bogus_item_id = uuid.uuid4()
        await conn.execute(
            "INSERT INTO item_master.item (id, tenant_id, item_number, display_name, item_type_id) "
            "VALUES ($1, $2, $3, $4, $5)",
            bogus_item_id,
            SYSTEM_TENANT_ID,
            f"P3-BOGUS-{uuid.uuid4().hex[:8]}",
            "P3 bogus method item",
            core["item_type_id"],
        )
        with pytest.raises(asyncpg.CheckViolationError):
            await conn.execute(
                "INSERT INTO item_master.item_inventory (tenant_id, item_id, costing_method) "
                "VALUES ($1, $2, 'BOGUS')",
                SYSTEM_TENANT_ID,
                bogus_item_id,
            )

        # ---- behaviour: transfer-order ownership + whole-line checks ------------------------
        dest_id = uuid.uuid4()
        await conn.execute(
            "INSERT INTO traceability.location (id, tenant_id, code, name, location_type) "
            "VALUES ($1, $2, $3, $4, 'WAREHOUSE')",
            dest_id,
            SYSTEM_TENANT_ID,
            f"P3-DEST-{uuid.uuid4().hex[:8]}",
            "P3 destination",
        )
        order_id = uuid.uuid4()
        with pytest.raises(asyncpg.CheckViolationError):
            await conn.execute(
                "INSERT INTO inventory_ledger.transfer_order "
                "(id, tenant_id, from_location_id, to_location_id, status, in_transit_ownership) "
                "VALUES ($1, $2, $3, $4, 'APPROVED', 'SOURCE')",
                uuid.uuid4(),
                SYSTEM_TENANT_ID,
                core["location_id"],
                dest_id,
            )
        await conn.execute(
            "INSERT INTO inventory_ledger.transfer_order "
            "(id, tenant_id, from_location_id, to_location_id, status, in_transit_ownership) "
            "VALUES ($1, $2, $3, $4, 'APPROVED', 'DAP')",
            order_id,
            SYSTEM_TENANT_ID,
            core["location_id"],
            dest_id,
        )
        await conn.execute(
            "INSERT INTO inventory_ledger.transfer_order "
            "(id, tenant_id, from_location_id, to_location_id, status, in_transit_ownership) "
            "VALUES ($1, $2, $3, $4, 'APPROVED', 'EXW')",
            uuid.uuid4(),
            SYSTEM_TENANT_ID,
            core["location_id"],
            dest_id,
        )

        async def _insert_line(**overrides: Any) -> uuid.UUID:
            line_id = uuid.uuid4()
            values = {
                "id": line_id,
                "tenant_id": SYSTEM_TENANT_ID,
                "transfer_order_id": order_id,
                "line_number": 1,
                "item_id": core["item_id"],
                "qty_requested": 10,
                "qty_fulfilled": 0,
                "qty_in_transit": 0,
                "qty_received": 0,
                "qty_closed": 0,
            }
            values.update(overrides)
            await conn.execute(
                "INSERT INTO inventory_ledger.transfer_order_line "
                "(id, tenant_id, transfer_order_id, line_number, item_id, qty_requested, qty_fulfilled, "
                " qty_in_transit, qty_received, qty_closed) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10)",
                values["id"], values["tenant_id"], values["transfer_order_id"], values["line_number"],
                values["item_id"], values["qty_requested"], values["qty_fulfilled"], values["qty_in_transit"],
                values["qty_received"], values["qty_closed"],
            )
            return line_id

        # D-04: partial line fulfilment / receipt is rejected by the CHECK.
        with pytest.raises(asyncpg.CheckViolationError):
            await _insert_line(line_number=1, qty_fulfilled=5, qty_in_transit=5)
        with pytest.raises(asyncpg.CheckViolationError):
            await _insert_line(line_number=1, qty_fulfilled=10, qty_in_transit=7, qty_received=3)
        # The legacy INV-05 trigger already rejects a qty_in_transit that disagrees with
        # qty_fulfilled - qty_received (raised as IntegrityConstraintViolationError); the new
        # CHECK backs the same invariant at the constraint layer as well.
        with pytest.raises(asyncpg.IntegrityConstraintViolationError):
            await _insert_line(line_number=1, qty_fulfilled=10, qty_in_transit=5, qty_received=0)
        with pytest.raises(asyncpg.CheckViolationError):
            await _insert_line(line_number=1, qty_requested=10, qty_fulfilled=0, qty_in_transit=0, qty_closed=11)
        # Valid whole-line states: untouched, fulfilled+in transit, and fully received.
        line_1 = await _insert_line(line_number=1)
        await _insert_line(line_number=2, qty_fulfilled=10, qty_in_transit=10)
        await _insert_line(line_number=3, qty_fulfilled=10, qty_in_transit=0, qty_received=10, qty_closed=0)
        # qty_closed may close an unfulfilled line short, but only up to the unfulfilled remainder.
        await _insert_line(line_number=4, qty_requested=10, qty_fulfilled=0, qty_in_transit=0, qty_closed=10)
        assert (await conn.fetchval(
            "SELECT count(*) FROM inventory_ledger.transfer_order_line WHERE transfer_order_id = $1", order_id
        )) == 4

        # ---- behaviour: stage links (M-14) ---------------------------------------------------
        tx10 = await insert_transaction(conn, ledger_sequence=9101, transaction_type="T-10")
        tx11 = await insert_transaction(conn, ledger_sequence=9102, transaction_type="T-11")
        link_id = uuid.uuid4()
        await conn.execute(
            "INSERT INTO inventory_ledger.transfer_order_stage_link "
            "(id, tenant_id, transfer_order_id, transfer_order_line_id, line_number, role, "
            " inventory_transaction_id, qty, source_doc_id) VALUES ($1,$2,$3,$4,2,'FULFILL',$5,10,$3)",
            link_id, SYSTEM_TENANT_ID, order_id, line_1, tx10,
        )
        # One link per (line, role): duplicate rejected.
        with pytest.raises(asyncpg.UniqueViolationError):
            await conn.execute(
                "INSERT INTO inventory_ledger.transfer_order_stage_link "
                "(id, tenant_id, transfer_order_id, transfer_order_line_id, line_number, role, "
                " inventory_transaction_id, qty, source_doc_id) VALUES ($1,$2,$3,$4,2,'FULFILL',$5,10,$3)",
                uuid.uuid4(), SYSTEM_TENANT_ID, order_id, line_1, tx10,
            )
        # A different role for the same line is allowed (the T-11 receipt link).
        await conn.execute(
            "INSERT INTO inventory_ledger.transfer_order_stage_link "
            "(id, tenant_id, transfer_order_id, transfer_order_line_id, line_number, role, "
            " inventory_transaction_id, qty, source_doc_id) VALUES ($1,$2,$3,$4,2,'RECEIPT',$5,10,$3)",
            uuid.uuid4(), SYSTEM_TENANT_ID, order_id, line_1, tx11,
        )
        for bad_role in ("SHIP", ""):
            with pytest.raises(asyncpg.CheckViolationError):
                await conn.execute(
                    "INSERT INTO inventory_ledger.transfer_order_stage_link "
                    "(id, tenant_id, transfer_order_id, transfer_order_line_id, line_number, role, "
                    " inventory_transaction_id, qty, source_doc_id) VALUES ($1,$2,$3,$4,2,$5,$6,1,$3)",
                    uuid.uuid4(), SYSTEM_TENANT_ID, order_id, line_1, bad_role, tx10,
                )
        with pytest.raises(asyncpg.CheckViolationError):
            await conn.execute(
                "INSERT INTO inventory_ledger.transfer_order_stage_link "
                "(id, tenant_id, transfer_order_id, transfer_order_line_id, line_number, role, "
                " inventory_transaction_id, qty, source_doc_id) VALUES ($1,$2,$3,$4,3,'FULFILL',$5,0,$3)",
                uuid.uuid4(), SYSTEM_TENANT_ID, order_id, line_1, tx10,
            )
        with pytest.raises(asyncpg.ForeignKeyViolationError):
            await conn.execute(
                "INSERT INTO inventory_ledger.transfer_order_stage_link "
                "(id, tenant_id, transfer_order_id, transfer_order_line_id, line_number, role, "
                " inventory_transaction_id, qty, source_doc_id) VALUES ($1,$2,$3,$4,1,'FULFILL',$5,1,$3)",
                uuid.uuid4(), SYSTEM_TENANT_ID, order_id, uuid.uuid4(), tx10,
            )

        # ---- behaviour: inventory_in_transit ownership/holder/state --------------------------
        async def _insert_transit(**overrides: Any) -> uuid.UUID:
            row_id = uuid.uuid4()
            values = {
                "id": row_id,
                "tenant_id": SYSTEM_TENANT_ID,
                "transfer_order_line_id": line_1,
                "item_id": core["item_id"],
                "from_location_id": core["location_id"],
                "to_location_id": dest_id,
                "qty_in_transit": 10,
                "status": "IN_TRANSIT",
                "in_transit_ownership": "DAP",
                "holder_location_id": core["location_id"],
            }
            values.update(overrides)
            await conn.execute(
                "INSERT INTO inventory_ledger.inventory_in_transit "
                "(id, tenant_id, transfer_order_line_id, item_id, from_location_id, to_location_id, "
                " qty_in_transit, status, in_transit_ownership, holder_location_id) "
                "VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10)",
                values["id"], values["tenant_id"], values["transfer_order_line_id"], values["item_id"],
                values["from_location_id"], values["to_location_id"], values["qty_in_transit"],
                values["status"], values["in_transit_ownership"], values["holder_location_id"],
            )
            return row_id

        extra_lines = [await _insert_line(line_number=number) for number in range(5, 11)]
        transit_id = await _insert_transit()
        await _insert_transit(transfer_order_line_id=extra_lines[0], qty_in_transit=0, status="RECEIVED")
        # DAP must be held at the source; EXW at the destination.
        with pytest.raises(asyncpg.CheckViolationError):
            await _insert_transit(transfer_order_line_id=extra_lines[1], holder_location_id=dest_id)
        with pytest.raises(asyncpg.CheckViolationError):
            await _insert_transit(
                transfer_order_line_id=extra_lines[2],
                in_transit_ownership="EXW",
                holder_location_id=core["location_id"],
            )
        # M-16: RECEIVED iff qty 0; non-terminal statuses require qty > 0.
        with pytest.raises(asyncpg.CheckViolationError):
            await _insert_transit(transfer_order_line_id=extra_lines[3], status="RECEIVED", qty_in_transit=10)
        with pytest.raises(asyncpg.CheckViolationError):
            await _insert_transit(
                transfer_order_line_id=extra_lines[4], status="PARTIALLY_RECEIVED", qty_in_transit=0
            )
        with pytest.raises(asyncpg.CheckViolationError):
            await _insert_transit(transfer_order_line_id=extra_lines[5], in_transit_ownership="SOURCE")
        # A T-11 receipt may be linked once per line; a second T-11 on another line is a new link.
        assert transit_id is not None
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


async def _insert_order(conn: Any, core: dict[str, Any], dest_id: uuid.UUID, *, ownership: str = "SOURCE") -> uuid.UUID:
    order_id = uuid.uuid4()
    await conn.execute(
        "INSERT INTO inventory_ledger.transfer_order "
        "(id, tenant_id, from_location_id, to_location_id, status, in_transit_ownership) "
        "VALUES ($1, $2, $3, $4, 'APPROVED', $5)",
        order_id,
        SYSTEM_TENANT_ID,
        core["location_id"],
        dest_id,
        ownership,
    )
    return order_id


@pytest.mark.integration
async def test_dirty_0036_preflight_backfill_downgrade_and_reupgrade() -> None:
    import asyncpg

    db_name, url = await create_temp_db("inv_p3_0037_dirty")
    conn = None
    try:
        # Fresh head, then walk back to the legacy 0036 shape (Phase 2 dirty-path pattern: 0008
        # compiles live metadata, so the 0036 shape is produced by the 0037 downgrade).
        up = run_alembic(url, "upgrade", HEAD_REVISION)
        assert up.returncode == 0, up.stdout + up.stderr
        down = run_alembic(url, "downgrade", PRIOR_REVISION)
        assert down.returncode == 0, down.stdout + down.stderr
        conn = await asyncpg.connect(url)
        assert await _head(conn) == PRIOR_REVISION
        legacy_tables = await conn.fetchval(
            "SELECT to_regclass('inventory_ledger.transfer_order_stage_link') IS NULL"
        )
        assert legacy_tables is True
        legacy_cols = await conn.fetchval(
            "SELECT count(*) FROM information_schema.columns WHERE table_schema = 'inventory_ledger' "
            "AND table_name = 'inventory_in_transit' AND column_name IN ('in_transit_ownership','holder_location_id')"
        )
        assert int(legacy_cols) == 0
        legacy_check = await conn.fetchval(
            "SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = $1", CHECK_7
        )
        assert "LOT" not in legacy_check
        legacy_default = await conn.fetchval(
            "SELECT column_default FROM information_schema.columns WHERE table_schema = 'inventory_ledger' "
            "AND table_name = 'transfer_order' AND column_name = 'in_transit_ownership'"
        )
        assert "SOURCE" in legacy_default

        core = await seed_core(conn)
        dest_id = uuid.uuid4()
        await conn.execute(
            "INSERT INTO traceability.location (id, tenant_id, code, name, location_type) "
            "VALUES ($1, $2, $3, $4, 'WAREHOUSE')",
            dest_id, SYSTEM_TENANT_ID, f"P3-LEG-{uuid.uuid4().hex[:8]}", "P3 legacy destination",
        )
        order_id = await _insert_order(conn, core, dest_id, ownership="SOURCE")
        line_id = uuid.uuid4()
        # Legacy partial line: allowed at 0036 (no D-04 whole-line CHECK yet).
        await conn.execute(
            "INSERT INTO inventory_ledger.transfer_order_line "
            "(id, tenant_id, transfer_order_id, line_number, item_id, qty_requested, qty_fulfilled, "
            " qty_in_transit, qty_received) VALUES ($1,$2,$3,1,$4,10,5,5,0)",
            line_id, SYSTEM_TENANT_ID, order_id, core["item_id"],
        )
        transit_id = uuid.uuid4()
        await conn.execute(
            "INSERT INTO inventory_ledger.inventory_in_transit "
            "(id, tenant_id, transfer_order_line_id, item_id, from_location_id, to_location_id, "
            " qty_in_transit, status) VALUES ($1,$2,$3,$4,$5,$6,5,'IN_TRANSIT')",
            transit_id, SYSTEM_TENANT_ID, line_id, core["item_id"], core["location_id"], dest_id,
        )
        # A second legacy order uses the old DESTINATION value (EXW timing: destination owns at
        # shipping, so the projection must be back-filled EXW with the destination as holder).
        exw_order_id = await _insert_order(conn, core, dest_id, ownership="DESTINATION")
        exw_line_id = uuid.uuid4()
        await conn.execute(
            "INSERT INTO inventory_ledger.transfer_order_line "
            "(id, tenant_id, transfer_order_id, line_number, item_id, qty_requested, qty_fulfilled, "
            " qty_in_transit, qty_received) VALUES ($1,$2,$3,1,$4,10,10,10,0)",
            exw_line_id, SYSTEM_TENANT_ID, exw_order_id, core["item_id"],
        )
        exw_transit_id = uuid.uuid4()
        await conn.execute(
            "INSERT INTO inventory_ledger.inventory_in_transit "
            "(id, tenant_id, transfer_order_line_id, item_id, from_location_id, to_location_id, "
            " qty_in_transit, status) VALUES ($1,$2,$3,$4,$5,$6,10,'IN_TRANSIT')",
            exw_transit_id, SYSTEM_TENANT_ID, exw_line_id, core["item_id"], core["location_id"], dest_id,
        )

        # --- preflight blocks on the partial line; no DDL / no deletion -------------------
        failed = run_alembic(url, "upgrade", HEAD_REVISION)
        output = failed.stdout + failed.stderr
        assert failed.returncode != 0
        assert "Phase 3 transfer preflight failed (0037" in output, output
        assert "transfer_order_line" in output and "1 row(s)" in output, output
        assert "no DDL was executed and no rows were deleted" in output
        assert await _head(conn) == PRIOR_REVISION
        assert await conn.fetchval(
            "SELECT to_regclass('inventory_ledger.transfer_order_stage_link') IS NULL"
        ) is True
        # Row preserved, still partial.
        assert int(await conn.fetchval(
            "SELECT qty_fulfilled FROM inventory_ledger.transfer_order_line WHERE id = $1", line_id
        )) == 5

        # Fix the line to the whole-line state; now the in-transit status/qty rule is the blocker.
        await conn.execute(
            "UPDATE inventory_ledger.transfer_order_line SET qty_fulfilled = 10, qty_in_transit = 10 WHERE id = $1",
            line_id,
        )
        await conn.execute(
            "UPDATE inventory_ledger.inventory_in_transit SET qty_in_transit = 0, status = 'PARTIALLY_RECEIVED' "
            "WHERE id = $1",
            transit_id,
        )
        failed2 = run_alembic(url, "upgrade", HEAD_REVISION)
        output2 = failed2.stdout + failed2.stderr
        assert failed2.returncode != 0
        assert "Phase 3 transfer preflight failed (0037" in output2, output2
        assert "inventory_in_transit" in output2, output2
        assert await _head(conn) == PRIOR_REVISION
        # No legacy ownership check existed at 0036; a bogus value is also caught by preflight.
        await conn.execute(
            "UPDATE inventory_ledger.inventory_in_transit SET qty_in_transit = 10, status = 'IN_TRANSIT' WHERE id = $1",
            transit_id,
        )
        await conn.execute(
            "UPDATE inventory_ledger.transfer_order SET in_transit_ownership = 'BOGUS' WHERE id = $1", order_id
        )
        failed3 = run_alembic(url, "upgrade", HEAD_REVISION)
        output3 = failed3.stdout + failed3.stderr
        assert failed3.returncode != 0
        assert "in_transit_ownership" in output3, output3
        await conn.execute(
            "UPDATE inventory_ledger.transfer_order SET in_transit_ownership = 'SOURCE' WHERE id = $1", order_id
        )

        # --- upgrade succeeds: legacy SOURCE -> DAP, in-transit projection back-filled -------
        ok = run_alembic(url, "upgrade", HEAD_REVISION)
        assert ok.returncode == 0, ok.stdout + ok.stderr
        assert await _head(conn) == HEAD_REVISION
        assert await conn.fetchval(
            "SELECT to_regclass('inventory_ledger.transfer_order_stage_link') IS NOT NULL"
        ) is True
        assert await conn.fetchval(
            "SELECT in_transit_ownership FROM inventory_ledger.transfer_order WHERE id = $1", order_id
        ) == "DAP"
        transit_row = await conn.fetchrow(
            "SELECT in_transit_ownership, holder_location_id, qty_in_transit, status "
            "FROM inventory_ledger.inventory_in_transit WHERE id = $1",
            transit_id,
        )
        assert transit_row["in_transit_ownership"] == "DAP"
        assert transit_row["holder_location_id"] == core["location_id"]
        assert int(transit_row["qty_in_transit"]) == 10 and transit_row["status"] == "IN_TRANSIT"
        # MAJOR-4: legacy DESTINATION -> header EXW AND projection EXW held at the destination.
        assert await conn.fetchval(
            "SELECT in_transit_ownership FROM inventory_ledger.transfer_order WHERE id = $1", exw_order_id
        ) == "EXW"
        exw_row = await conn.fetchrow(
            "SELECT in_transit_ownership, holder_location_id, qty_in_transit, status "
            "FROM inventory_ledger.inventory_in_transit WHERE id = $1",
            exw_transit_id,
        )
        assert exw_row["in_transit_ownership"] == "EXW"
        assert exw_row["holder_location_id"] == dest_id
        assert int(exw_row["qty_in_transit"]) == 10 and exw_row["status"] == "IN_TRANSIT"
        assert "LOT" in await conn.fetchval(
            "SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = $1", CHECK_7
        )

        # --- downgrade preflight: a LOT item blocks restoring the 6-value check --------------
        await conn.execute(
            "INSERT INTO item_master.item_inventory (tenant_id, item_id, costing_method) VALUES ($1, $2, 'LOT')",
            SYSTEM_TENANT_ID, core["item_id"],
        )
        blocked = run_alembic(url, "downgrade", PRIOR_REVISION)
        blocked_output = blocked.stdout + blocked.stderr
        assert blocked.returncode != 0
        assert "downgrade preflight failed (0037)" in blocked_output, blocked_output
        assert "LOT" in blocked_output
        assert await _head(conn) == HEAD_REVISION
        assert await conn.fetchval(
            "SELECT to_regclass('inventory_ledger.transfer_order_stage_link') IS NOT NULL"
        ) is True

        # Remove the item_inventory row (D-22 forbids UPDATE of costing_method), then the downgrade
        # restores the 0036 shape.
        await conn.execute(
            "DELETE FROM item_master.item_inventory WHERE tenant_id = $1 AND item_id = $2",
            SYSTEM_TENANT_ID, core["item_id"],
        )
        down2 = run_alembic(url, "downgrade", PRIOR_REVISION)
        assert down2.returncode == 0, down2.stdout + down2.stderr
        assert await _head(conn) == PRIOR_REVISION
        assert await conn.fetchval(
            "SELECT to_regclass('inventory_ledger.transfer_order_stage_link') IS NULL"
        ) is True
        assert int(await conn.fetchval(
            "SELECT count(*) FROM information_schema.columns WHERE table_schema = 'inventory_ledger' "
            "AND table_name = 'inventory_in_transit' AND column_name IN ('in_transit_ownership','holder_location_id')"
        )) == 0
        assert "LOT" not in await conn.fetchval(
            "SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = $1", CHECK_7
        )
        assert await conn.fetchval(
            "SELECT in_transit_ownership FROM inventory_ledger.transfer_order WHERE id = $1", order_id
        ) == "SOURCE"
        assert await conn.fetchval(
            "SELECT in_transit_ownership FROM inventory_ledger.transfer_order WHERE id = $1", exw_order_id
        ) == "DESTINATION"
        # Legacy in-transit row survived the downgrade (no deletion), now without the new columns.
        assert int(await conn.fetchval(
            "SELECT qty_in_transit FROM inventory_ledger.inventory_in_transit WHERE id = $1", transit_id
        )) == 10

        # --- re-upgrade: table recreated, legacy rows back-filled again ----------------------
        reup = run_alembic(url, "upgrade", HEAD_REVISION)
        assert reup.returncode == 0, reup.stdout + reup.stderr
        assert await _head(conn) == HEAD_REVISION
        assert await conn.fetchval(
            "SELECT to_regclass('inventory_ledger.transfer_order_stage_link') IS NOT NULL"
        ) is True
        transit_again = await conn.fetchrow(
            "SELECT in_transit_ownership, holder_location_id FROM inventory_ledger.inventory_in_transit "
            "WHERE id = $1",
            transit_id,
        )
        assert transit_again["in_transit_ownership"] == "DAP"
        assert transit_again["holder_location_id"] == core["location_id"]
        exw_again = await conn.fetchrow(
            "SELECT in_transit_ownership, holder_location_id FROM inventory_ledger.inventory_in_transit "
            "WHERE id = $1",
            exw_transit_id,
        )
        assert exw_again["in_transit_ownership"] == "EXW"
        assert exw_again["holder_location_id"] == dest_id
        assert await conn.fetchval(
            "SELECT in_transit_ownership FROM inventory_ledger.transfer_order WHERE id = $1", exw_order_id
        ) == "EXW"
        assert "LOT" in await conn.fetchval(
            "SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = $1", CHECK_7
        )
        # Re-applying the upgrade at head is a no-op (guarded/idempotent DDL).
        again = run_alembic(url, "upgrade", HEAD_REVISION)
        assert again.returncode == 0, again.stdout + again.stderr
        assert await _head(conn) == HEAD_REVISION
    finally:
        if conn is not None:
            await conn.close()
        try:
            await drop_temp_db(db_name)
        except Exception:  # pragma: no cover - defensive cleanup
            pass
