"""Tests for migration 0035: Phase 2 fields/constraints, C-14 FKs, allocation identity.

No-DB metadata/chain tests run everywhere. ``integration`` tests create throwaway databases on the
Postgres server named by ``TEST_DATABASE_URL`` / ``DATABASE_URL`` and skip gracefully when Postgres is
unavailable; they never touch an existing application database.
"""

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
from sqlalchemy import CheckConstraint, ForeignKeyConstraint, PrimaryKeyConstraint, UniqueConstraint

from app.modules.costing import tables as costing_tables
from app.modules.counts import tables as counts_tables
from app.modules.inventory_ledger import tables as ledger_tables
from app.tests.utils.phase2_fixtures import (
    SYSTEM_TENANT_ID,
    create_temp_db,
    drop_temp_db,
    insert_line,
    insert_transaction,
    run_alembic,
    seed_core,
    seed_cost_targets,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
MIGRATION_PATH = REPO_ROOT / "app" / "migrations" / "versions" / "0035_fields_fks_identity.py"
HEAD_REVISION = "0035_fields_fks_identity"
PRIOR_REVISION = "0034_posted_link_headers"
FINAL_HEAD = "0045_defaults_approval_rounds"

VALUE_ONLY_MOVEMENT_TYPES = (
    "COST_ONLY",
    "VARIANCE",
    "REVALUATION",
    "STANDARD_REVALUATION",
    "COGS_ADJUST",
    "LANDED_COST",
    "LANDED_COST_EST",
    "DROP_SHIP",
)
STATUS_CHECKS: dict[tuple[str, str], tuple[str, ...]] = {
    ("inventory_ledger.inventory_transfer", "status"): (
        "DRAFT",
        "PENDING_APPROVAL",
        "APPROVED",
        "POSTED",
        "REVERSED",
        "VOID",
    ),
    ("inventory_ledger.transfer_order", "status"): (
        "DRAFT",
        "PENDING_APPROVAL",
        "APPROVED",
        "FULFILLED",
        "CLOSED",
        "CANCELLED",
    ),
    ("inventory_ledger.transfer_order", "fulfilment_status"): ("PENDING", "PARTIALLY_FULFILLED", "FULFILLED"),
    ("inventory_ledger.transfer_order", "receipt_status"): ("PENDING", "PARTIALLY_RECEIVED", "RECEIVED", "CLOSED"),
    ("inventory_ledger.inventory_in_transit", "status"): ("IN_TRANSIT", "PARTIALLY_RECEIVED", "RECEIVED"),
    ("inventory_ledger.inventory_adjustment", "status"): (
        "DRAFT",
        "PENDING_APPROVAL",
        "APPROVED",
        "POSTED",
        "REVERSED",
        "VOID",
    ),
    ("inventory_ledger.inventory_worksheet", "status"): (
        "DRAFT",
        "PENDING_APPROVAL",
        "APPROVED",
        "POSTED",
        "REVERSED",
        "VOID",
    ),
    ("inventory_ledger.inventory_distribution", "status"): ("DRAFT", "APPROVED", "POSTED", "REVERSED"),
}

#: (child relation, FK name, local column, target relation) — the 33 C-14/systematic FKs.
EXPECTED_NEW_FKS: tuple[tuple[str, str, str, str], ...] = (
    ("inventory_ledger.inventory_balance", "fk_inventory_balance_item_id", "item_id", "item_master.item"),
    ("inventory_ledger.inventory_balance", "fk_inventory_balance_location_id", "location_id", "traceability.location"),
    (
        "inventory_ledger.inventory_balance",
        "fk_inventory_balance_inventory_status_id",
        "inventory_status_id",
        "traceability.inventory_status",
    ),
    ("inventory_ledger.inventory_balance_bin", "fk_inventory_balance_bin_item_id", "item_id", "item_master.item"),
    (
        "inventory_ledger.inventory_balance_bin",
        "fk_inventory_balance_bin_location_id",
        "location_id",
        "traceability.location",
    ),
    ("inventory_ledger.inventory_balance_bin", "fk_inventory_balance_bin_bin_id", "bin_id", "traceability.bin"),
    (
        "inventory_ledger.inventory_balance_bin",
        "fk_inventory_balance_bin_inventory_status_id",
        "inventory_status_id",
        "traceability.inventory_status",
    ),
    ("inventory_ledger.inventory_balance_lot", "fk_inventory_balance_lot_item_id", "item_id", "item_master.item"),
    (
        "inventory_ledger.inventory_balance_lot",
        "fk_inventory_balance_lot_location_id",
        "location_id",
        "traceability.location",
    ),
    (
        "inventory_ledger.inventory_balance_lot",
        "fk_inventory_balance_lot_inventory_status_id",
        "inventory_status_id",
        "traceability.inventory_status",
    ),
    ("inventory_ledger.inventory_commitment", "fk_inventory_commitment_item_id", "item_id", "item_master.item"),
    (
        "inventory_ledger.inventory_commitment",
        "fk_inventory_commitment_location_id",
        "location_id",
        "traceability.location",
    ),
    (
        "inventory_ledger.inventory_commitment",
        "fk_inventory_commitment_inventory_status_id",
        "inventory_status_id",
        "traceability.inventory_status",
    ),
    (
        "inventory_ledger.inventory_commitment_allocation",
        "fk_inventory_commitment_allocation_bin_id",
        "bin_id",
        "traceability.bin",
    ),
    (
        "inventory_ledger.inventory_in_transit",
        "fk_inventory_in_transit_transfer_order_line_id",
        "transfer_order_line_id",
        "inventory_ledger.transfer_order_line",
    ),
    ("inventory_ledger.inventory_in_transit", "fk_inventory_in_transit_item_id", "item_id", "item_master.item"),
    (
        "inventory_ledger.inventory_in_transit",
        "fk_inventory_in_transit_from_location_id",
        "from_location_id",
        "traceability.location",
    ),
    (
        "inventory_ledger.inventory_in_transit",
        "fk_inventory_in_transit_to_location_id",
        "to_location_id",
        "traceability.location",
    ),
    (
        "inventory_ledger.inventory_transaction_detail",
        "fk_inventory_transaction_detail_inventory_transaction_id",
        "inventory_transaction_id",
        "inventory_ledger.inventory_transaction",
    ),
    (
        "inventory_ledger.inventory_transaction_detail",
        "fk_inventory_transaction_detail_bin_id",
        "bin_id",
        "traceability.bin",
    ),
    (
        "inventory_ledger.inventory_transaction_detail",
        "fk_inventory_transaction_detail_inventory_status_id",
        "inventory_status_id",
        "traceability.inventory_status",
    ),
    ("counts.inventory_count_line", "fk_lot_lot_id", "lot_id", "traceability.lot"),
    ("counts.inventory_count_line", "fk_serial_number_serial_id", "serial_id", "traceability.serial_number"),
    ("counts.inventory_count_snapshot", "fk_bin_bin_id", "bin_id", "traceability.bin"),
    ("counts.inventory_count_snapshot", "fk_lot_lot_id", "lot_id", "traceability.lot"),
    ("counts.inventory_count_snapshot", "fk_serial_number_serial_id", "serial_id", "traceability.serial_number"),
    ("counts.inventory_count_snapshot", "fk_uom_uom_id", "uom_id", "item_master.uom"),
    ("inventory_ledger.inventory_worksheet_line", "fk_inventory_worksheet_line_item_id", "item_id", "item_master.item"),
    (
        "inventory_ledger.inventory_worksheet_line",
        "fk_inventory_worksheet_line_location_id",
        "location_id",
        "traceability.location",
    ),
    (
        "inventory_ledger.inventory_worksheet_line",
        "fk_inventory_worksheet_line_inventory_status_id",
        "inventory_status_id",
        "traceability.inventory_status",
    ),
    ("inventory_ledger.inventory_worksheet_line", "fk_inventory_worksheet_line_bin_id", "bin_id", "traceability.bin"),
    ("inventory_ledger.inventory_worksheet_line", "fk_inventory_worksheet_line_uom_id", "uom_id", "item_master.uom"),
    (
        "inventory_ledger.inventory_worksheet_line",
        "fk_inventory_worksheet_line_reason_code_id",
        "reason_code_id",
        "inventory_ledger.inventory_reason_code",
    ),
)

#: Existing migration-only/FS-04 line FKs that must remain (C-14 "verify remain").
EXISTING_LEDGER_FKS = (
    ("inventory_ledger.inventory_transaction_line", "fk_line_txn"),
    ("inventory_ledger.inventory_transaction_line", "fk_line_item"),
    ("inventory_ledger.inventory_transaction_line", "fk_line_location"),
    ("inventory_ledger.inventory_transaction_line", "fk_line_status"),
    ("inventory_ledger.inventory_transaction_line", "fk_line_uom"),
    ("inventory_ledger.inventory_transaction_detail", "fk_detail_line"),
    ("inventory_ledger.inventory_transaction_detail", "fk_inventory_transaction_detail_lot_id"),
    ("inventory_ledger.inventory_transaction_detail", "fk_inventory_transaction_detail_serial_id"),
)

COSTING_DOC_INDEXES = (
    ("costing.cogs_adjustment", "uq_cogs_adjustment_document_number"),
    ("costing.landed_cost", "uq_landed_cost_document_number"),
    ("costing.cost_revaluation", "uq_cost_revaluation_document_number"),
)


# --------------------------------------------------------------------------- helpers


def _load_migration() -> ModuleType:
    spec = importlib.util.spec_from_file_location("migration_0035_under_test", MIGRATION_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _all_tables():
    return list(ledger_tables.ALL_TABLES) + list(counts_tables.ALL_TABLES) + list(costing_tables.ALL_TABLES)


def _table(relation: str):
    for table in _all_tables():
        if table.fullname == relation:
            return table
    raise AssertionError(f"table {relation} not in metadata")


def _check(table, name: str) -> CheckConstraint:
    for constraint in table.constraints:
        if isinstance(constraint, CheckConstraint) and constraint.name == name:
            return constraint
    raise AssertionError(f"check {name} not found on {table.fullname}")


def _normalise_sql(value: str) -> str:
    return " ".join(str(value).replace("(", " ").replace(")", " ").split())


def _fk_names(table) -> set[str]:
    return {fk.name for fk in table.foreign_key_constraints}


# --------------------------------------------------------------------------- metadata tests


def test_line_nonzero_check_metadata_allows_value_only_classes() -> None:
    table = _table("inventory_ledger.inventory_transaction_line")
    constraint = _check(table, "ck_inventory_transaction_line_ck_line_nonzero_qty")
    sql = _normalise_sql(str(constraint.sqltext))
    assert sql.startswith("qty_base <> 0 OR movement_type IN")
    for value in VALUE_ONLY_MOVEMENT_TYPES:
        assert f"'{value}'" in sql, value
    # physical movement classes are NOT in the zero-qty exception list
    for value in ("RECEIPT", "ADJUSTMENT", "TRANSFER", "COUNT_VARIANCE", "FULFILLMENT"):
        assert f"'{value}'" not in sql, value


def test_counts_tautology_is_replaced_by_nonnegative_check_metadata() -> None:
    table = _table("counts.inventory_count_line")
    constraint = _check(table, "ck_inventory_count_line_ck_inventory_count_line_snapshot")
    assert _normalise_sql(str(constraint.sqltext)) == "snapshot_qty >= 0"


def test_snapshot_target_fields_metadata() -> None:
    table = _table("counts.inventory_count_snapshot")
    assert table.c.uom_id.nullable is True
    assert table.c.qty_class.nullable is True
    assert table.c.qty_class.server_default is not None
    assert "ON_HAND" in str(table.c.qty_class.server_default.arg)
    assert _normalise_sql(str(_check(table, "ck_inventory_count_snapshot_ck_snapshot_qty_class").sqltext)) == (
        "qty_class = 'ON_HAND'"
    )
    fks = _fk_names(table)
    for name in ("fk_uom_uom_id", "fk_lot_lot_id", "fk_serial_number_serial_id", "fk_bin_bin_id"):
        assert name in fks


def test_worksheet_line_fields_metadata() -> None:
    table = _table("inventory_ledger.inventory_worksheet_line")
    assert table.c.uom_id.nullable is True
    assert table.c.ownership.nullable is False
    assert table.c.ownership.server_default is not None
    assert "OWNED" in str(table.c.ownership.server_default.arg)
    assert _normalise_sql(str(_check(table, "ck_inventory_worksheet_line_ck_ws_line_ownership").sqltext)) == (
        _normalise_sql("ownership IN ('OWNED','CONSIGNED')")
    )
    fks = _fk_names(table)
    for name in (
        "fk_inventory_worksheet_line_item_id",
        "fk_inventory_worksheet_line_location_id",
        "fk_inventory_worksheet_line_inventory_status_id",
        "fk_inventory_worksheet_line_bin_id",
        "fk_inventory_worksheet_line_uom_id",
        "fk_inventory_worksheet_line_reason_code_id",
    ):
        assert name in fks


@pytest.mark.parametrize(("relation", "column", "allowed"), [(k[0], k[1], v) for k, v in STATUS_CHECKS.items()])
def test_status_checks_metadata(relation: str, column: str, allowed: tuple[str, ...]) -> None:
    table = _table(relation)
    texts = [_normalise_sql(str(c.sqltext)) for c in table.constraints if isinstance(c, CheckConstraint)]
    expected = _normalise_sql(f"{column} IN (" + ",".join(f"'{value}'" for value in allowed) + ")")
    assert expected in texts, (relation, column, texts)


def test_allocation_and_commitment_identity_metadata() -> None:
    allocation = _table("inventory_ledger.inventory_commitment_allocation")
    assert isinstance(allocation.primary_key, PrimaryKeyConstraint)
    assert allocation.primary_key.name == "pk_alloc"
    assert [c.name for c in allocation.primary_key.columns] == [
        "tenant_id",
        "commitment_id",
        "allocation_seq",
    ]
    assert not [c for c in allocation.constraints if isinstance(c, UniqueConstraint) and c.name == "pk_alloc"]
    alloc_indexes = {index.name: index for index in allocation.indexes}
    assert "uq_alloc_active_serial" in alloc_indexes
    serial_index = alloc_indexes["uq_alloc_active_serial"]
    assert serial_index.unique is True
    assert [c.name for c in serial_index.columns] == ["tenant_id", "serial_id"]
    assert _normalise_sql(str(serial_index.dialect_options["postgresql"].get("where"))) == (
        "serial_id IS NOT NULL AND released_at IS NULL"
    )
    assert "uq_alloc_serial" not in alloc_indexes
    assert "fk_inventory_commitment_allocation_bin_id" in _fk_names(allocation)

    commitment = _table("inventory_ledger.inventory_commitment")
    assert not [
        c for c in commitment.constraints if isinstance(c, UniqueConstraint) and c.name == "uq_commitment_source"
    ]
    commitment_indexes = {index.name: index for index in commitment.indexes}
    assert "uq_commitment_active_source" in commitment_indexes
    source_index = commitment_indexes["uq_commitment_active_source"]
    assert source_index.unique is True
    assert [c.name for c in source_index.columns] == ["tenant_id", "source_type", "source_line_ref"]
    assert _normalise_sql(str(source_index.dialect_options["postgresql"].get("where"))) == "status = 'ACTIVE'"


def test_costing_document_number_indexes_metadata() -> None:
    for relation, index_name in COSTING_DOC_INDEXES:
        table = _table(relation)
        indexes = {index.name: index for index in table.indexes}
        assert index_name in indexes
        index = indexes[index_name]
        assert index.unique is True
        assert [c.name for c in index.columns] == ["tenant_id", "document_number"]
        assert _normalise_sql(str(index.dialect_options["postgresql"].get("where"))) == (
            "document_number IS NOT NULL"
        )
        # The ledger documents keep their (tenant_id, document_number) unique constraints.
    for relation in (
        "inventory_ledger.inventory_transfer",
        "inventory_ledger.transfer_order",
        "inventory_ledger.inventory_adjustment",
        "inventory_ledger.inventory_worksheet",
        "inventory_ledger.inventory_distribution",
    ):
        table = _table(relation)
        assert any(
            isinstance(c, UniqueConstraint)
            and [col.name for col in c.columns] == ["tenant_id", "document_number"]
            for c in table.constraints
        ), relation


def test_c14_fks_metadata() -> None:
    metadata_fks: dict[tuple[str, str], ForeignKeyConstraint] = {}
    for table in _all_tables():
        for fk in table.foreign_key_constraints:
            metadata_fks[(table.fullname, fk.name)] = fk
    assert len(EXPECTED_NEW_FKS) == 33
    for child, name, column, target in EXPECTED_NEW_FKS:
        fk = metadata_fks.get((child, name))
        assert fk is not None, f"{child}.{name} missing from metadata"
        assert [c.name for c in fk.columns] == ["tenant_id", column]
        assert [element.target_fullname for element in fk.elements] == [
            f"{target}.tenant_id",
            f"{target}.id",
        ]
        # No FK on posted_transaction_id (Phase 3/M-04).
        assert column != "posted_transaction_id"


def test_c14_fk_total_and_no_posted_fk_metadata() -> None:
    # Constraint names are per-table: fk_lot_lot_id / fk_serial_number_serial_id intentionally appear
    # on both count tables, so compare (table, name) pairs (33) rather than bare names (31).
    wanted = {(child, name) for child, name, _col, _target in EXPECTED_NEW_FKS}
    found = {
        (table.fullname, fk.name)
        for table in _all_tables()
        for fk in table.foreign_key_constraints
        if (table.fullname, fk.name) in wanted
    }
    assert found == wanted and len(found) == 33, (sorted(wanted - found), sorted(found - wanted))
    for table in _all_tables():
        for fk in table.foreign_key_constraints:
            assert "posted_transaction_id" not in [c.name for c in fk.columns], (table.fullname, fk.name)


def test_migration_constants_match_metadata() -> None:
    migration = _load_migration()
    assert migration.revision == HEAD_REVISION
    assert migration.down_revision == PRIOR_REVISION
    assert migration.NEW_FKS == EXPECTED_NEW_FKS
    assert len(migration.NEW_FKS) == 33
    assert migration.VALUE_ONLY_MOVEMENT_TYPES == VALUE_ONLY_MOVEMENT_TYPES
    for relation, name, expression in migration.NEW_CHECKS:
        table = _table(relation)
        constraint = _check(table, name)
        assert _normalise_sql(str(constraint.sqltext)) == _normalise_sql(expression), name
    for relation, column, allowed in migration.STATUS_CHECKS:
        assert (relation, column) in STATUS_CHECKS
        assert tuple(allowed) == STATUS_CHECKS[(relation, column)]


def test_0035_revises_0034_and_is_registered() -> None:
    from app.migrations import chain_guard

    revision, down_revision = chain_guard.read_revision_file(MIGRATION_PATH)
    assert revision == HEAD_REVISION
    assert down_revision == PRIOR_REVISION
    result = chain_guard.run_guard(chain_guard.DEFAULT_VERSIONS_DIR, chain_guard.DEFAULT_MANIFEST)
    assert result.ok, result.errors
    position = result.revisions.index(HEAD_REVISION)
    assert result.revisions[position - 1] == PRIOR_REVISION

    manifest = json.loads((REPO_ROOT / "design" / "feature-sets.json").read_text(encoding="utf-8"))
    registered = [entry for fs in manifest["feature_sets"] for entry in fs.get("migrations", [])]
    assert f"alembic:{HEAD_REVISION}" in registered
    data_model = (REPO_ROOT / "design" / "DATA-MODEL.md").read_text(encoding="utf-8")
    assert f"| M19 | `{HEAD_REVISION}` |" in data_model


# --------------------------------------------------------------------------- DB integration helpers


async def _catalog(conn: Any) -> dict[str, Any]:
    constraints = {
        (row["relation"], row["name"]): dict(row)
        for row in await conn.fetch(
            """
            SELECT n.nspname || '.' || c.relname AS relation, con.conname AS name,
                   con.contype::text AS type, con.convalidated AS validated,
                   pg_get_constraintdef(con.oid) AS definition
              FROM pg_constraint con
              JOIN pg_class c ON c.oid = con.conrelid
              JOIN pg_namespace n ON n.oid = c.relnamespace
             WHERE n.nspname IN ('inventory_ledger', 'counts', 'costing')
            """
        )
    }
    indexes = {
        (row["relation"], row["name"]): dict(row)
        for row in await conn.fetch(
            """
            SELECT n.nspname || '.' || c.relname AS relation, ic.relname AS name,
                   i.indisunique AS is_unique, i.indisprimary AS is_primary,
                   con.conname AS constraint_name,
                   pg_get_expr(i.indpred, i.indrelid) AS predicate,
                   pg_get_indexdef(i.indexrelid) AS definition
              FROM pg_index i
              JOIN pg_class c ON c.oid = i.indrelid
              JOIN pg_namespace n ON n.oid = c.relnamespace
              JOIN pg_class ic ON ic.oid = i.indexrelid
              LEFT JOIN pg_constraint con ON con.conindid = i.indexrelid AND con.contype IN ('u', 'p', 'x')
             WHERE n.nspname IN ('inventory_ledger', 'counts', 'costing')
            """
        )
    }
    return {"constraints": constraints, "indexes": indexes}


async def _core_fk_count(conn: Any) -> int:
    return int(
        await conn.fetchval(
            """
            SELECT count(*) FROM pg_constraint con
              JOIN pg_class c ON c.oid = con.conrelid
              JOIN pg_namespace n ON n.oid = c.relnamespace
             WHERE con.contype = 'f' AND con.conparentid = 0
               AND n.nspname IN ('consigned','costing','counts','inventory_ledger','item_master','traceability')
            """
        )
    )


async def _head(conn: Any) -> str:
    return str(await conn.fetchval("select version_num from public.alembic_version"))


async def _assert_upgraded_catalog(conn: Any) -> None:
    assert await _head(conn) in {HEAD_REVISION, FINAL_HEAD}
    catalog = await _catalog(conn)
    constraints, indexes = catalog["constraints"], catalog["indexes"]

    # 33 new FKs installed with the right local/target columns.
    for child, name, column, target in EXPECTED_NEW_FKS:
        row = constraints.get((child, name))
        assert row is not None, f"missing FK {child}.{name}"
        assert row["type"] == "f"
        assert row["validated"] is True
        assert f"FOREIGN KEY (tenant_id, {column}) REFERENCES {target}(tenant_id, id)" in row["definition"], (
            child,
            name,
            row["definition"],
        )

    # C-14 existing line/detail FKs remain.
    for child, name in EXISTING_LEDGER_FKS:
        assert (child, name) in constraints, f"existing FK {child}.{name} was lost"

    # New checks installed.
    for relation, name, _expression in _load_migration().NEW_CHECKS:
        assert (relation, name) in constraints, f"missing check {relation}.{name}"
    assert ("counts.inventory_count_line", "ck_inventory_count_line_ck_inventory_count_line_snapshot") in constraints
    assert "snapshot_qty >= (0)" in constraints[
        ("counts.inventory_count_line", "ck_inventory_count_line_ck_inventory_count_line_snapshot")
    ]["definition"]
    assert ("counts.inventory_count_snapshot", "ck_inventory_count_snapshot_ck_snapshot_qty_class") in constraints
    assert ("inventory_ledger.inventory_worksheet_line", "ck_inventory_worksheet_line_ck_ws_line_ownership") in constraints

    # Snapshot / worksheet target columns installed.
    snapshot_cols = await conn.fetch(
        "SELECT column_name, is_nullable, column_default FROM information_schema.columns "
        "WHERE table_schema='counts' AND table_name='inventory_count_snapshot'"
    )
    snapshot = {row["column_name"]: row for row in snapshot_cols}
    assert snapshot["uom_id"]["is_nullable"] == "YES"
    assert snapshot["qty_class"]["is_nullable"] == "YES"
    assert "ON_HAND" in (snapshot["qty_class"]["column_default"] or "")
    worksheet_cols = await conn.fetch(
        "SELECT column_name, is_nullable, column_default FROM information_schema.columns "
        "WHERE table_schema='inventory_ledger' AND table_name='inventory_worksheet_line'"
    )
    worksheet = {row["column_name"]: row for row in worksheet_cols}
    assert worksheet["uom_id"]["is_nullable"] == "YES"
    assert worksheet["ownership"]["is_nullable"] == "NO"
    assert "OWNED" in (worksheet["ownership"]["column_default"] or "")

    # Allocation PK, no unique constraint named pk_alloc; commitment partial source index only.
    alloc_constraints = [
        (name, row)
        for (relation, name), row in constraints.items()
        if relation == "inventory_ledger.inventory_commitment_allocation" and row["type"] in ("p", "u")
    ]
    assert [(name, row["type"]) for name, row in alloc_constraints] == [("pk_alloc", "p")]
    assert ("inventory_ledger.inventory_commitment_allocation", "pk_alloc") in indexes
    assert indexes[("inventory_ledger.inventory_commitment_allocation", "pk_alloc")]["is_primary"] is True
    assert ("inventory_ledger.inventory_commitment_allocation", "uq_alloc_active_serial") in indexes
    assert ("inventory_ledger.inventory_commitment_allocation", "uq_alloc_serial") not in indexes
    assert ("inventory_ledger.inventory_commitment", "uq_commitment_active_source") in indexes
    assert ("inventory_ledger.inventory_commitment", "uq_commitment_source") not in constraints
    assert ("inventory_ledger.inventory_commitment", "uq_commitment_source") not in indexes

    # Costing document-number partial unique indexes.
    for relation, index_name in COSTING_DOC_INDEXES:
        row = indexes.get((relation, index_name))
        assert row is not None, f"missing index {relation}.{index_name}"
        assert row["is_unique"] is True
        assert row["constraint_name"] is None
        assert "document_number IS NOT NULL" in (row["predicate"] or "")


async def _assert_fk_enforced(conn: Any, query: str, params: tuple[Any, ...], label: str) -> None:
    import asyncpg

    with pytest.raises(asyncpg.ForeignKeyViolationError):
        await conn.execute(query, *params)


async def _insert_count(conn: Any, count_number: str) -> uuid.UUID:
    count_id = uuid.uuid4()
    await conn.execute(
        "INSERT INTO counts.inventory_count (id, tenant_id, count_number, count_type, count_date, status) "
        "VALUES ($1, $2, $3, 'MANUAL', DATE '2028-02-15', 'DRAFT')",
        count_id,
        SYSTEM_TENANT_ID,
        count_number,
    )
    return count_id


async def _exercise_constraints(conn: Any, core: dict[str, uuid.UUID], cost: dict[str, uuid.UUID]) -> None:
    """Allowed/violating cases for the new fields, checks, FKs and identity rules."""
    import asyncpg

    # --- inventory_transaction_line non-zero check -----------------------------------------
    tx = await insert_transaction(conn, ledger_sequence=9001)
    await insert_line(conn, core, tx, line_number=1, qty_base=5, movement_type="RECEIPT")
    line_no = 2
    for movement_type in VALUE_ONLY_MOVEMENT_TYPES:
        await insert_line(
            conn, core, tx, line_number=line_no, qty_base=0, value_base=10, movement_type=movement_type
        )
        line_no += 1
    for movement_type in ("RECEIPT", "ADJUSTMENT", "TRANSFER", "COUNT_VARIANCE"):
        with pytest.raises(asyncpg.CheckViolationError):
            await insert_line(
                conn, core, tx, line_number=line_no, qty_base=0, value_base=10, movement_type=movement_type
            )
        line_no += 1

    # --- counts line snapshot_qty >= 0 -------------------------------------------------------
    count_ok = await _insert_count(conn, f"CNT-OK-{uuid.uuid4().hex[:8]}")
    await conn.execute(
        "INSERT INTO counts.inventory_count_line "
        "(id, tenant_id, inventory_count_id, line_number, item_id, location_id, inventory_status_id, uom_id, snapshot_qty) "
        "VALUES ($1, $2, $3, 1, $4, $5, $6, $7, 0)",
        uuid.uuid4(),
        SYSTEM_TENANT_ID,
        count_ok,
        core["item_id"],
        core["location_id"],
        core["status_id"],
        core["uom_id"],
    )
    count_bad = await _insert_count(conn, f"CNT-BAD-{uuid.uuid4().hex[:8]}")
    with pytest.raises(asyncpg.CheckViolationError):
        await conn.execute(
            "INSERT INTO counts.inventory_count_line "
            "(id, tenant_id, inventory_count_id, line_number, item_id, location_id, inventory_status_id, uom_id, snapshot_qty) "
            "VALUES ($1, $2, $3, 1, $4, $5, $6, $7, -1)",
            uuid.uuid4(),
            SYSTEM_TENANT_ID,
            count_bad,
            core["item_id"],
            core["location_id"],
            core["status_id"],
            core["uom_id"],
        )

    # --- count snapshot target columns + FKs ------------------------------------------------
    async def _snapshot(
        count_id: uuid.UUID,
        *,
        qty_class: Any,
        uom_id: Any,
        snapshot_at: datetime,
        omit_qty_class: bool = False,
    ) -> None:
        if omit_qty_class:
            # New-style insert that omits the target columns: the DB default supplies qty_class.
            await conn.execute(
                "INSERT INTO counts.inventory_count_snapshot "
                "(id, tenant_id, inventory_count_id, item_id, location_id, inventory_status_id, snapshot_qty, "
                " snapshot_at) VALUES ($1, $2, $3, $4, $5, $6, 10, $7)",
                uuid.uuid4(),
                SYSTEM_TENANT_ID,
                count_id,
                core["item_id"],
                core["location_id"],
                core["status_id"],
                snapshot_at,
            )
            return
        await conn.execute(
            "INSERT INTO counts.inventory_count_snapshot "
            "(id, tenant_id, inventory_count_id, item_id, location_id, inventory_status_id, snapshot_qty, "
            " snapshot_at, qty_class, uom_id) "
            "VALUES ($1, $2, $3, $4, $5, $6, 10, $7, $8, $9)",
            uuid.uuid4(),
            SYSTEM_TENANT_ID,
            count_id,
            core["item_id"],
            core["location_id"],
            core["status_id"],
            snapshot_at,
            qty_class,
            uom_id,
        )

    snap_count = await _insert_count(conn, f"CNT-SNAP-{uuid.uuid4().hex[:8]}")
    base_at = datetime(2028, 2, 15, 12, 0, tzinfo=UTC)
    await _snapshot(snap_count, qty_class=None, uom_id=None, snapshot_at=base_at, omit_qty_class=True)
    row = await conn.fetchrow(
        "SELECT qty_class, uom_id FROM counts.inventory_count_snapshot WHERE inventory_count_id = $1",
        snap_count,
    )
    assert row["qty_class"] == "ON_HAND"  # default applies to NEW rows
    assert row["uom_id"] is None
    with pytest.raises(asyncpg.CheckViolationError):
        await _snapshot(snap_count, qty_class="IN_TRANSIT", uom_id=None, snapshot_at=base_at.replace(second=1))
    with pytest.raises(asyncpg.ForeignKeyViolationError):
        await _snapshot(
            snap_count, qty_class="ON_HAND", uom_id=uuid.uuid4(), snapshot_at=base_at.replace(second=2)
        )
    await _snapshot(
        snap_count, qty_class="ON_HAND", uom_id=core["uom_id"], snapshot_at=base_at.replace(second=3)
    )
    # Old-style row with NULL qty_class remains legal (no backfill/update of old snapshots).
    await _snapshot(snap_count, qty_class=None, uom_id=None, snapshot_at=base_at.replace(second=4))
    null_rows = await conn.fetchval(
        "SELECT count(*) FROM counts.inventory_count_snapshot WHERE inventory_count_id = $1 AND qty_class IS NULL",
        snap_count,
    )
    assert null_rows == 1

    # --- worksheet line uom/ownership + FKs --------------------------------------------------
    worksheet_id = uuid.uuid4()
    await conn.execute(
        "INSERT INTO inventory_ledger.inventory_worksheet (id, tenant_id, document_number, status, transaction_date) "
        "VALUES ($1, $2, $3, 'DRAFT', DATE '2028-02-15')",
        worksheet_id,
        SYSTEM_TENANT_ID,
        f"WS-P2-{uuid.uuid4().hex[:8]}",
    )
    line_id = uuid.uuid4()
    await conn.execute(
        "INSERT INTO inventory_ledger.inventory_worksheet_line "
        "(id, tenant_id, inventory_worksheet_id, line_number, item_id, location_id, inventory_status_id, new_qty) "
        "VALUES ($1, $2, $3, 1, $4, $5, $6, 10)",
        line_id,
        SYSTEM_TENANT_ID,
        worksheet_id,
        core["item_id"],
        core["location_id"],
        core["status_id"],
    )
    row = await conn.fetchrow(
        "SELECT ownership, uom_id FROM inventory_ledger.inventory_worksheet_line WHERE id = $1", line_id
    )
    assert row["ownership"] == "OWNED"
    assert row["uom_id"] is None
    with pytest.raises(asyncpg.CheckViolationError):
        await conn.execute(
            "UPDATE inventory_ledger.inventory_worksheet_line SET ownership = 'BOGUS' WHERE id = $1", line_id
        )
    with pytest.raises(asyncpg.ForeignKeyViolationError):
        await conn.execute(
            "UPDATE inventory_ledger.inventory_worksheet_line SET uom_id = $1 WHERE id = $2", uuid.uuid4(), line_id
        )
    await conn.execute(
        "UPDATE inventory_ledger.inventory_worksheet_line SET uom_id = $1, ownership = 'CONSIGNED' WHERE id = $2",
        core["uom_id"],
        line_id,
    )

    # --- 8 ledger status checks: allowed values pass, bogus fails ----------------------------
    transfer_id = uuid.uuid4()
    await conn.execute(
        "INSERT INTO inventory_ledger.inventory_transfer "
        "(id, tenant_id, document_number, from_location_id, to_location_id) VALUES ($1, $2, $3, $4, $5)",
        transfer_id,
        SYSTEM_TENANT_ID,
        f"TRF-P2-{uuid.uuid4().hex[:8]}",
        core["location_id"],
        uuid.uuid4(),
    )
    adjustment_id = uuid.uuid4()
    await conn.execute(
        "INSERT INTO inventory_ledger.inventory_adjustment (id, tenant_id, document_number) VALUES ($1, $2, $3)",
        adjustment_id,
        SYSTEM_TENANT_ID,
        f"ADJ-P2-{uuid.uuid4().hex[:8]}",
    )
    distribution_id = uuid.uuid4()
    await conn.execute(
        "INSERT INTO inventory_ledger.inventory_distribution (id, tenant_id, document_number) VALUES ($1, $2, $3)",
        distribution_id,
        SYSTEM_TENANT_ID,
        f"DIST-P2-{uuid.uuid4().hex[:8]}",
    )
    order_id = uuid.uuid4()
    await conn.execute(
        "INSERT INTO inventory_ledger.transfer_order "
        "(id, tenant_id, document_number, from_location_id, to_location_id) VALUES ($1, $2, $3, $4, $5)",
        order_id,
        SYSTEM_TENANT_ID,
        f"TO-P2-{uuid.uuid4().hex[:8]}",
        core["location_id"],
        uuid.uuid4(),
    )
    to_line_id = uuid.uuid4()
    await conn.execute(
        "INSERT INTO inventory_ledger.transfer_order_line "
        "(id, tenant_id, transfer_order_id, line_number, item_id, qty_requested) VALUES ($1, $2, $3, 1, $4, 1)",
        to_line_id,
        SYSTEM_TENANT_ID,
        order_id,
        core["item_id"],
    )
    to_line_orphan = uuid.uuid4()
    await conn.execute(
        "INSERT INTO inventory_ledger.transfer_order_line "
        "(id, tenant_id, transfer_order_id, line_number, item_id, qty_requested) VALUES ($1, $2, $3, 2, $4, 1)",
        to_line_orphan,
        SYSTEM_TENANT_ID,
        order_id,
        core["item_id"],
    )
    transit_id = uuid.uuid4()
    await conn.execute(
        "INSERT INTO inventory_ledger.inventory_in_transit "
        "(id, tenant_id, transfer_order_line_id, item_id, from_location_id, to_location_id, qty_in_transit, "
        " in_transit_ownership, holder_location_id) "
        "VALUES ($1, $2, $3, $4, $5, $6, 1, 'DAP', $5)",
        transit_id,
        SYSTEM_TENANT_ID,
        to_line_id,
        core["item_id"],
        core["location_id"],
        core["location_id"],
    )

    doc_cases = [
        ("inventory_ledger.inventory_transfer", transfer_id, None),
        ("inventory_ledger.inventory_adjustment", adjustment_id, None),
        ("inventory_ledger.inventory_worksheet", worksheet_id, None),
        ("inventory_ledger.inventory_distribution", distribution_id, None),
        ("inventory_ledger.inventory_in_transit", transit_id, None),
        ("inventory_ledger.transfer_order", order_id, None),
    ]
    # 0040 posted-immutability guards: these are deliberate CHECK-constraint probes on seeded
    # documents, not business mutations. Use the audited maintenance exception for the probe loop.
    await conn.execute("SET app.immutable_maintenance = 'test:0035-check-probe'")
    for relation, row_id, _ in doc_cases:
        for column in ("status",):
            allowed = STATUS_CHECKS[(relation, column)]
            for value in allowed:
                if relation == "inventory_ledger.inventory_in_transit":
                    # 0037: the in-transit state CHECK ties RECEIVED to qty 0 (M-16), so the
                    # allowed status values are exercised with a consistent qty.
                    await conn.execute(
                        f"UPDATE {relation} SET {column} = $1, qty_in_transit = $2 WHERE id = $3",
                        value,
                        0 if value == "RECEIVED" else 1,
                        row_id,
                    )
                else:
                    await conn.execute(f"UPDATE {relation} SET {column} = $1 WHERE id = $2", value, row_id)
            with pytest.raises(asyncpg.CheckViolationError):
                await conn.execute(f"UPDATE {relation} SET {column} = 'BOGUS' WHERE id = $1", row_id)
    for column in ("fulfilment_status", "receipt_status"):
        allowed = STATUS_CHECKS[("inventory_ledger.transfer_order", column)]
        for value in allowed:
            await conn.execute(
                f"UPDATE inventory_ledger.transfer_order SET {column} = $1 WHERE id = $2", value, order_id
            )
        with pytest.raises(asyncpg.CheckViolationError):
            await conn.execute(
                f"UPDATE inventory_ledger.transfer_order SET {column} = 'BOGUS' WHERE id = $1", order_id
            )
    await conn.execute("RESET app.immutable_maintenance")

    # --- FK enforcement (representative of each C-14 family) --------------------------------
    await _assert_fk_enforced(
        conn,
        "INSERT INTO inventory_ledger.inventory_balance "
        "(id, tenant_id, item_id, location_id, inventory_status_id) VALUES ($1, $2, $3, $4, $5)",
        (uuid.uuid4(), SYSTEM_TENANT_ID, uuid.uuid4(), core["location_id"], core["status_id"]),
        "balance item",
    )
    await conn.execute(
        "INSERT INTO inventory_ledger.inventory_balance (id, tenant_id, item_id, location_id, inventory_status_id) "
        "VALUES ($1, $2, $3, $4, $5)",
        uuid.uuid4(),
        SYSTEM_TENANT_ID,
        core["item_id"],
        core["location_id"],
        core["status_id"],
    )
    await _assert_fk_enforced(
        conn,
        "INSERT INTO inventory_ledger.inventory_commitment "
        "(id, tenant_id, source_type, source_line_ref, item_id, location_id, inventory_status_id, qty_committed) "
        "VALUES ($1, $2, 'OTHER', $3, $4, $5, $6, 1)",
        (uuid.uuid4(), SYSTEM_TENANT_ID, f"orphan-{uuid.uuid4().hex[:8]}", uuid.uuid4(), core["location_id"], core["status_id"]),
        "commitment item",
    )
    await _assert_fk_enforced(
        conn,
        "INSERT INTO inventory_ledger.inventory_in_transit "
        "(id, tenant_id, transfer_order_line_id, item_id, from_location_id, to_location_id, qty_in_transit, "
        " in_transit_ownership, holder_location_id) "
        "VALUES ($1, $2, $3, $4, $5, $6, 1, 'DAP', $5)",
        (uuid.uuid4(), SYSTEM_TENANT_ID, to_line_orphan, uuid.uuid4(), core["location_id"], core["location_id"]),
        "in-transit item",
    )
    await _assert_fk_enforced(
        conn,
        "INSERT INTO inventory_ledger.inventory_transaction_detail "
        "(id, tenant_id, inventory_transaction_line_id, inventory_transaction_id, transaction_date, "
        " inventory_status_id, qty_base) VALUES ($1, $2, $3, $4, DATE '2028-02-15', $5, 1)",
        (uuid.uuid4(), SYSTEM_TENANT_ID, uuid.uuid4(), uuid.uuid4(), core["status_id"]),
        "detail header/line",
    )
    await _assert_fk_enforced(
        conn,
        "INSERT INTO counts.inventory_count_line "
        "(id, tenant_id, inventory_count_id, line_number, item_id, location_id, inventory_status_id, uom_id, snapshot_qty, lot_id) "
        "VALUES ($1, $2, $3, 2, $4, $5, $6, $7, 1, $8)",
        (
            uuid.uuid4(),
            SYSTEM_TENANT_ID,
            count_ok,
            core["item_id"],
            core["location_id"],
            core["status_id"],
            core["uom_id"],
            uuid.uuid4(),
        ),
        "count line lot",
    )

    # --- commitment active-source rule + allocation PK / serial uniqueness --------------------
    commitment_id = uuid.uuid4()
    source_ref = f"P2-SRC-{uuid.uuid4().hex[:8]}"
    await conn.execute(
        "INSERT INTO inventory_ledger.inventory_commitment "
        "(id, tenant_id, source_type, source_line_ref, item_id, location_id, inventory_status_id, qty_committed) "
        "VALUES ($1, $2, 'OTHER', $3, $4, $5, $6, 2)",
        commitment_id,
        SYSTEM_TENANT_ID,
        source_ref,
        core["item_id"],
        core["location_id"],
        core["status_id"],
    )
    with pytest.raises(asyncpg.UniqueViolationError):
        await conn.execute(
            "INSERT INTO inventory_ledger.inventory_commitment "
            "(id, tenant_id, source_type, source_line_ref, item_id, location_id, inventory_status_id, qty_committed) "
            "VALUES ($1, $2, 'OTHER', $3, $4, $5, $6, 1)",
            uuid.uuid4(),
            SYSTEM_TENANT_ID,
            source_ref,
            core["item_id"],
            core["location_id"],
            core["status_id"],
        )
    await conn.execute(
        "UPDATE inventory_ledger.inventory_commitment SET status = 'RELEASED' WHERE id = $1", commitment_id
    )
    await conn.execute(
        "INSERT INTO inventory_ledger.inventory_commitment "
        "(id, tenant_id, source_type, source_line_ref, item_id, location_id, inventory_status_id, qty_committed) "
        "VALUES ($1, $2, 'OTHER', $3, $4, $5, $6, 1)",
        uuid.uuid4(),
        SYSTEM_TENANT_ID,
        source_ref,
        core["item_id"],
        core["location_id"],
        core["status_id"],
    )

    active_commitment = uuid.uuid4()
    await conn.execute(
        "INSERT INTO inventory_ledger.inventory_commitment "
        "(id, tenant_id, source_type, source_line_ref, item_id, location_id, inventory_status_id, qty_committed) "
        "VALUES ($1, $2, 'OTHER', $3, $4, $5, $6, 5)",
        active_commitment,
        SYSTEM_TENANT_ID,
        f"P2-ALLOC-{uuid.uuid4().hex[:8]}",
        core["item_id"],
        core["location_id"],
        core["status_id"],
    )
    await conn.execute(
        "INSERT INTO inventory_ledger.inventory_commitment_allocation "
        "(tenant_id, commitment_id, allocation_seq, qty, serial_id) VALUES ($1, $2, 1, 1, $3)",
        SYSTEM_TENANT_ID,
        active_commitment,
        cost["serial_id"],
    )
    with pytest.raises(asyncpg.UniqueViolationError):
        await conn.execute(
            "INSERT INTO inventory_ledger.inventory_commitment_allocation "
            "(tenant_id, commitment_id, allocation_seq, qty) VALUES ($1, $2, 1, 1)",
            SYSTEM_TENANT_ID,
            active_commitment,
        )
    with pytest.raises(asyncpg.UniqueViolationError):
        await conn.execute(
            "INSERT INTO inventory_ledger.inventory_commitment_allocation "
            "(tenant_id, commitment_id, allocation_seq, qty, serial_id) VALUES ($1, $2, 2, 1, $3)",
            SYSTEM_TENANT_ID,
            active_commitment,
            cost["serial_id"],
        )
    with pytest.raises(asyncpg.ForeignKeyViolationError):
        await conn.execute(
            "INSERT INTO inventory_ledger.inventory_commitment_allocation "
            "(tenant_id, commitment_id, allocation_seq, qty, bin_id) VALUES ($1, $2, 3, 1, $3)",
            SYSTEM_TENANT_ID,
            active_commitment,
            uuid.uuid4(),
        )
    await conn.execute(
        "UPDATE inventory_ledger.inventory_commitment_allocation SET released_at = now() "
        "WHERE tenant_id = $1 AND commitment_id = $2 AND allocation_seq = 1",
        SYSTEM_TENANT_ID,
        active_commitment,
    )
    await conn.execute(
        "INSERT INTO inventory_ledger.inventory_commitment_allocation "
        "(tenant_id, commitment_id, allocation_seq, qty, serial_id) VALUES ($1, $2, 3, 1, $3)",
        SYSTEM_TENANT_ID,
        active_commitment,
        cost["serial_id"],
    )

    # --- costing document-number uniqueness --------------------------------------------------
    for relation, extra_values, extra_cols in (
        (
            "costing.cogs_adjustment",
            ("RECALC", "doc-test"),
            ("adjustment_type", "reason"),
        ),
        (
            "costing.landed_cost",
            (date(2028, 2, 15), "QUANTITY", "USD"),
            ("transaction_date", "allocation_basis", "currency_code"),
        ),
        (
            "costing.cost_revaluation",
            ("STANDARD_CHANGE", "doc-test"),
            ("revaluation_type", "reason"),
        ),
    ):
        columns = "id, tenant_id, document_number, " + ", ".join(extra_cols)
        placeholders = ", ".join(f"${n}" for n in range(1, 4 + len(extra_cols)))
        doc_number = f"DUP-P2-{uuid.uuid4().hex[:8]}"
        params = (uuid.uuid4(), SYSTEM_TENANT_ID, doc_number, *extra_values)
        await conn.execute(f"INSERT INTO {relation} ({columns}) VALUES ({placeholders})", *params)
        with pytest.raises(asyncpg.UniqueViolationError):
            await conn.execute(
                f"INSERT INTO {relation} ({columns}) VALUES ({placeholders})",
                uuid.uuid4(),
                SYSTEM_TENANT_ID,
                doc_number,
                *extra_values,
            )
        # Duplicate NULL document numbers remain legal (partial unique index).
        null_cols = "id, tenant_id, " + ", ".join(extra_cols)
        null_placeholders = ", ".join(f"${n}" for n in range(1, 3 + len(extra_cols)))
        await conn.execute(
            f"INSERT INTO {relation} ({null_cols}) VALUES ({null_placeholders})",
            uuid.uuid4(),
            SYSTEM_TENANT_ID,
            *extra_values,
        )
        await conn.execute(
            f"INSERT INTO {relation} ({null_cols}) VALUES ({null_placeholders})",
            uuid.uuid4(),
            SYSTEM_TENANT_ID,
            *extra_values,
        )


async def _assert_legacy_0034_shape(conn: Any) -> None:
    assert await _head(conn) == PRIOR_REVISION
    assert await _core_fk_count(conn) == 261
    snapshot_cols = {
        row["column_name"]
        for row in await conn.fetch(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema='counts' AND table_name='inventory_count_snapshot'"
        )
    }
    assert "uom_id" not in snapshot_cols and "qty_class" not in snapshot_cols
    ws_cols = {
        row["column_name"]
        for row in await conn.fetch(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema='inventory_ledger' AND table_name='inventory_worksheet_line'"
        )
    }
    assert "uom_id" not in ws_cols and "ownership" not in ws_cols
    checks = {
        row["name"]: row["definition"]
        for row in await conn.fetch(
            "SELECT con.conname AS name, pg_get_constraintdef(con.oid) AS definition "
            "FROM pg_constraint con JOIN pg_class c ON c.oid=con.conrelid JOIN pg_namespace n ON n.oid=c.relnamespace "
            "WHERE n.nspname IN ('inventory_ledger','counts','costing') AND con.contype='c'"
        )
    }
    assert "snapshot_qty = snapshot_qty" in checks.get("ck_inventory_count_line_ck_inventory_count_line_snapshot", "")
    assert "ck_inventory_transaction_line_ck_line_nonzero_qty" not in checks
    assert "ck_inventory_transfer_ck_transfer_status" not in checks
    alloc = await conn.fetch(
        "SELECT conname, contype::text AS contype FROM pg_constraint "
        "WHERE conrelid='inventory_ledger.inventory_commitment_allocation'::regclass AND contype IN ('p','u')"
    )
    assert {(row["conname"], row["contype"]) for row in alloc} == {("pk_alloc", "u")}
    assert await conn.fetchval(
        "SELECT count(*) FROM pg_indexes WHERE schemaname='inventory_ledger' "
        "AND tablename='inventory_commitment_allocation' AND indexname='uq_alloc_serial'"
    ) == 1
    assert await conn.fetchval(
        "SELECT count(*) FROM pg_constraint WHERE conname='uq_commitment_source' "
        "AND conrelid='inventory_ledger.inventory_commitment'::regclass"
    ) == 1
    assert await conn.fetchval(
        "SELECT count(*) FROM pg_inherits i JOIN pg_class c ON c.oid=i.inhrelid "
        "JOIN pg_namespace n ON n.oid=c.relnamespace "
        "WHERE n.nspname IN ('costing','traceability') AND pg_get_expr(c.relpartbound,c.oid)='DEFAULT'"
    ) == 0
    assert await conn.fetchval(
        "SELECT count(*) FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace "
        "WHERE n.nspname IN ('costing','traceability') AND p.proname LIKE '%month_partition%'"
    ) == 0


# --------------------------------------------------------------------------- integration tests


@pytest.mark.integration
async def test_fresh_upgrade_catalog_and_allowed_violating_cases() -> None:
    import asyncpg

    db_name, url = await create_temp_db("inv_p2_0035_fresh")
    conn = None
    try:
        upgrade = run_alembic(url, "upgrade", "head")
        assert upgrade.returncode == 0, upgrade.stdout + upgrade.stderr
        conn = await asyncpg.connect(url)
        await _assert_upgraded_catalog(conn)
        assert await _core_fk_count(conn) == 300
        core = await seed_core(conn)
        cost = await seed_cost_targets(conn, core)
        await _exercise_constraints(conn, core, cost)
    finally:
        if conn is not None:
            await conn.close()
        try:
            await drop_temp_db(db_name)
        except Exception:  # pragma: no cover - defensive cleanup
            pass


@pytest.mark.integration
async def test_dirty_0034_upgrade_preflight_downgrade_and_reupgrade() -> None:
    import asyncpg

    db_name, url = await create_temp_db("inv_p2_0035_dirty")
    conn = None
    try:
        up = run_alembic(url, "upgrade", "head")
        assert up.returncode == 0, up.stdout + up.stderr
        down = run_alembic(url, "downgrade", PRIOR_REVISION)
        assert down.returncode == 0, down.stdout + down.stderr
        conn = await asyncpg.connect(url)
        await _assert_legacy_0034_shape(conn)

        core = await seed_core(conn)
        # Seed rows that only a legacy 0034 catalog accepts (each maps to a new 0035 constraint).
        tx = await insert_transaction(conn, ledger_sequence=9002)
        await insert_line(conn, core, tx, line_number=1, qty_base=0, value_base=10, movement_type="RECEIPT")
        await conn.execute(
            "INSERT INTO inventory_ledger.inventory_balance (id, tenant_id, item_id, location_id, inventory_status_id) "
            "VALUES ($1, $2, $3, $4, $5)",
            uuid.uuid4(),
            SYSTEM_TENANT_ID,
            uuid.uuid4(),
            core["location_id"],
            core["status_id"],
        )
        await conn.execute(
            "INSERT INTO inventory_ledger.inventory_transfer "
            "(id, tenant_id, document_number, status, from_location_id, to_location_id) "
            "VALUES ($1, $2, $3, 'BOGUS', $4, $5)",
            uuid.uuid4(),
            SYSTEM_TENANT_ID,
            f"TRF-BAD-{uuid.uuid4().hex[:8]}",
            core["location_id"],
            uuid.uuid4(),
        )
        count_id = await _insert_count(conn, f"CNT-NEG-{uuid.uuid4().hex[:8]}")
        # The new snapshot_qty >= 0 check is on inventory_count_line (the old tautology is there).
        await conn.execute(
            "INSERT INTO counts.inventory_count_line "
            "(id, tenant_id, inventory_count_id, line_number, item_id, location_id, inventory_status_id, uom_id, snapshot_qty) "
            "VALUES ($1, $2, $3, 1, $4, $5, $6, $7, -1)",
            uuid.uuid4(),
            SYSTEM_TENANT_ID,
            count_id,
            core["item_id"],
            core["location_id"],
            core["status_id"],
            core["uom_id"],
        )
        for _ in range(2):
            await conn.execute(
                "INSERT INTO costing.cogs_adjustment "
                "(id, tenant_id, adjustment_type, reason, document_number) VALUES ($1, $2, 'RECALC', 'doc', 'DUP-PRE')",
                uuid.uuid4(),
                SYSTEM_TENANT_ID,
            )

        failed = run_alembic(url, "upgrade", "head")
        output = failed.stdout + failed.stderr
        assert failed.returncode != 0, "upgrade must fail the structural preflight"
        assert "Phase 2 structural preflight failed" in output, output
        assert "zero-qty physical line" in output, output
        assert "orphan inventory_ledger.inventory_balance.item_id" in output, output
        assert "inventory_transfer.status" in output, output
        assert "counts.inventory_count_line: 1 negative snapshot_qty row(s)" in output, output
        assert "duplicate (tenant_id, document_number)" in output, output
        assert "no DDL was executed" in output, output

        # Preflight ran before any DDL: still at 0034, legacy shape intact.
        await _assert_legacy_0034_shape(conn)

        # Cleanup: only our disposable fixture rows (append-only tables truncated, not deleted).
        await conn.execute(
            "TRUNCATE inventory_ledger.inventory_transaction_line, inventory_ledger.inventory_transaction, "
            "inventory_ledger.inventory_balance, inventory_ledger.inventory_transfer, "
            "costing.cogs_adjustment, counts.inventory_count_line, counts.inventory_count_snapshot, "
            "counts.inventory_count CASCADE"
        )
        reupgrade = run_alembic(url, "upgrade", "head")
        assert reupgrade.returncode == 0, reupgrade.stdout + reupgrade.stderr
        await _assert_upgraded_catalog(conn)
        assert await _core_fk_count(conn) == 300
    finally:
        if conn is not None:
            await conn.close()
        try:
            await drop_temp_db(db_name)
        except Exception:  # pragma: no cover - defensive cleanup
            pass

@pytest.mark.integration
async def test_dirty_0034_negative_count_line_fails_preflight_before_ddl() -> None:
    """MAJOR-1 regression: a negative counts.inventory_count_line.snapshot_qty on a 0034 DB must be
    caught by the preflight with an actionable message before any DDL (not by the raw ADD CHECK)."""
    import asyncpg

    db_name, url = await create_temp_db("inv_p2_0035_negline")
    conn = None
    try:
        up = run_alembic(url, "upgrade", "head")
        assert up.returncode == 0, up.stdout + up.stderr
        down = run_alembic(url, "downgrade", PRIOR_REVISION)
        assert down.returncode == 0, down.stdout + down.stderr
        conn = await asyncpg.connect(url)
        await _assert_legacy_0034_shape(conn)

        core = await seed_core(conn)
        count_id = await _insert_count(conn, f"CNT-NEG-ONLY-{uuid.uuid4().hex[:8]}")
        await conn.execute(
            "INSERT INTO counts.inventory_count_line "
            "(id, tenant_id, inventory_count_id, line_number, item_id, location_id, inventory_status_id, uom_id, snapshot_qty) "
            "VALUES ($1, $2, $3, 1, $4, $5, $6, $7, -1)",
            uuid.uuid4(),
            SYSTEM_TENANT_ID,
            count_id,
            core["item_id"],
            core["location_id"],
            core["status_id"],
            core["uom_id"],
        )
        # Legacy 0034 accepts the negative line (tautology check still installed).
        assert await conn.fetchval(
            "SELECT count(*) FROM counts.inventory_count_line WHERE inventory_count_id = $1 AND snapshot_qty < 0",
            count_id,
        ) == 1

        failed = run_alembic(url, "upgrade", "head")
        output = failed.stdout + failed.stderr
        assert failed.returncode != 0, "upgrade must fail preflight on a negative count line"
        assert "Phase 2 structural preflight failed" in output, output
        assert "counts.inventory_count_line: 1 negative snapshot_qty row(s)" in output, output
        assert "no DDL was executed" in output, output
        assert "CheckViolationError" not in output, output

        # No DDL: still at 0034, tautology check intact, no new snapshot/worksheet columns.
        assert await _head(conn) == PRIOR_REVISION
        definition = await conn.fetchval(
            "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
            "WHERE conname = 'ck_inventory_count_line_ck_inventory_count_line_snapshot'"
        )
        assert "snapshot_qty = snapshot_qty" in definition
        assert await conn.fetchval(
            "SELECT count(*) FROM information_schema.columns WHERE table_schema='counts' "
            "AND table_name='inventory_count_snapshot' AND column_name IN ('uom_id','qty_class')"
        ) == 0
        assert await conn.fetchval(
            "SELECT count(*) FROM information_schema.columns WHERE table_schema='inventory_ledger' "
            "AND table_name='inventory_worksheet_line' AND column_name IN ('uom_id','ownership')"
        ) == 0
    finally:
        if conn is not None:
            await conn.close()
        try:
            await drop_temp_db(db_name)
        except Exception:  # pragma: no cover - defensive cleanup
            pass
