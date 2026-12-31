"""Tests for migration 0034 (remaining one-to-one posted links) and matching metadata.

Metadata/chain tests run everywhere. The ``integration`` tests create throwaway databases on the
Postgres server named by ``TEST_DATABASE_URL`` / ``DATABASE_URL`` (or the local default) and skip
gracefully when Postgres is unavailable or the role cannot ``CREATE DATABASE``. They never touch an
existing application database; point the DSN at a disposable server (e.g. a local
``postgres:17-alpine`` container) to exercise them.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import uuid
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from sqlalchemy import UniqueConstraint

from app.modules.consigned import tables as consigned_tables
from app.modules.costing import tables as costing_tables
from app.modules.inventory_ledger import tables as ledger_tables
from app.modules.manufacturing import tables as manufacturing_tables
from app.modules.procurement import tables as procurement_tables
from app.tests.utils.migration_lock import serialized_migrations

REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_URL = "postgresql+asyncpg://inventory:inventory-dev-password@localhost:5432/inventory"
HEAD_REVISION = "0034_posted_link_headers"
PRIOR_REVISION = "0033_posted_link_uniqueness"
MIGRATION_PATH = REPO_ROOT / "app" / "migrations" / "versions" / "0034_posted_link_headers.py"
PRIOR_MIGRATION_PATH = REPO_ROOT / "app" / "migrations" / "versions" / "0033_posted_link_uniqueness.py"
SYSTEM_TENANT_ID = uuid.UUID("00000000-0000-0000-0000-000000000000")

#: ``(schema, table, partial unique index name)`` — the eight one-txn-per-row tables guarded here.
TARGETS: tuple[tuple[str, str, str], ...] = (
    ("procurement", "item_receipt", "uq_item_receipt_posted_txn"),
    ("procurement", "vendor_bill", "uq_vendor_bill_posted_txn"),
    ("procurement", "vendor_bill_variance", "uq_vendor_bill_variance_posted_txn"),
    ("procurement", "vendor_credit", "uq_vendor_credit_posted_txn"),
    ("procurement", "vendor_return_authorization", "uq_vendor_return_authorization_posted_txn"),
    ("procurement", "special_order_link", "uq_special_order_link_posted_txn"),
    ("manufacturing", "assembly_build", "uq_assembly_build_posted_txn"),
    ("manufacturing", "assembly_unbuild", "uq_assembly_unbuild_posted_txn"),
)
TARGET_KEYS: tuple[str, ...] = tuple(table for _schema, table, _index in TARGETS)

#: The nine indexes created by 0033 — they must remain and be disjoint from this slice.
SLICE_ONE_LINKS: tuple[tuple[str, str, str], ...] = (
    ("costing", "cogs_adjustment", "uq_cogs_adjustment_posted"),
    ("costing", "landed_cost", "uq_landed_posted"),
    ("costing", "cost_revaluation", "uq_revaluation_posted"),
    ("consigned", "consignment_ownership_transfer", "uq_consignment_transfer_posted"),
    ("inventory_ledger", "inventory_transfer", "uq_inventory_transfer_posted_txn"),
    ("inventory_ledger", "transfer_order", "uq_transfer_order_posted_txn"),
    ("inventory_ledger", "inventory_adjustment", "uq_inventory_adjustment_posted_txn"),
    ("inventory_ledger", "inventory_worksheet", "uq_inventory_worksheet_posted_txn"),
    ("inventory_ledger", "inventory_distribution", "uq_inventory_distribution_posted_txn"),
)

#: 0040 retires ``transfer_order.posted_transaction_id`` (D-09/M-14 stage links) — the historical
#: 0033 constant keeps 9 rows, current metadata/fresh head carries 8 of those indexes.
RETIRED_SLICE_ONE = {("inventory_ledger", "transfer_order")}
LIVE_SLICE_ONE_LINKS: tuple[tuple[str, str, str], ...] = tuple(
    row for row in SLICE_ONE_LINKS if (row[0], row[1]) not in RETIRED_SLICE_ONE
)

#: Multi-row child tables deliberately excluded from 0034 (no unique posted-link index).
#: ``None`` means the table must have no index at all containing ``posted_transaction_id``.
EXCLUDED: tuple[tuple[str, str, str | None], ...] = (
    ("manufacturing", "assembly_unbuild_component", "ix_assembly_unbuild_component_posted"),
    ("costing", "cogs_adjustment_line", None),
)

#: Existing unique constraints that must remain untouched.
EXPECTED_UNIQUE_CONSTRAINTS: dict[str, tuple[str, ...]] = {
    "procurement.item_receipt": ("uq_item_receipt_number", "uq_item_receipt_tenant_id_id"),
    "procurement.vendor_bill": (
        "uq_vendor_bill_document",
        "uq_vendor_bill_number",
        "uq_vendor_bill_tenant_id_id",
    ),
    "procurement.vendor_bill_variance": ("uq_vendor_bill_variance_tenant_id_id",),
    "procurement.vendor_credit": (
        "uq_vendor_credit_document",
        "uq_vendor_credit_number",
        "uq_vendor_credit_tenant_id_id",
    ),
    "procurement.vendor_return_authorization": (
        "uq_vendor_return_authorization_tenant_id_id",
        "uq_vendor_return_number",
    ),
    "procurement.special_order_link": ("uq_special_order_link", "uq_special_order_link_tenant_id_id"),
    "manufacturing.assembly_build": ("uq_assembly_build_number", "uq_assembly_build_tenant_id_id"),
    "manufacturing.assembly_unbuild": ("uq_assembly_unbuild_number", "uq_assembly_unbuild_tenant_id_id"),
    "manufacturing.assembly_unbuild_component": (
        "uq_assembly_unbuild_component_line",
        "uq_assembly_unbuild_component_tenant_id_id",
    ),
    "costing.cogs_adjustment_line": ("uq_cogs_adjustment_line_tenant_id_id", "uq_cogs_line"),
}

#: Full index-name sets (existing + the new partial unique index where included).
EXPECTED_INDEX_NAMES: dict[str, tuple[str, ...]] = {
    "procurement.item_receipt": (
        "ix_item_receipt_po",
        "ix_item_receipt_status_received",
        "uq_item_receipt_posted_txn",
    ),
    "procurement.vendor_bill": (
        "ix_vendor_bill_receipt",
        "ix_vendor_bill_vendor_status",
        "uq_vendor_bill_posted_txn",
    ),
    "procurement.vendor_bill_variance": (
        "ix_vendor_bill_variance_bill_line",
        "uq_vendor_bill_variance_posted_txn",
    ),
    "procurement.vendor_credit": ("ix_vendor_credit_vendor_status", "uq_vendor_credit_posted_txn"),
    "procurement.vendor_return_authorization": (
        "ix_vendor_return_authorization_vendor_status",
        "uq_vendor_return_authorization_posted_txn",
    ),
    "procurement.special_order_link": (
        "ix_special_order_link_item",
        "ix_special_order_link_po",
        "uq_special_order_link_posted_txn",
    ),
    "manufacturing.assembly_build": (
        "ix_assembly_build_assembly_date",
        "ix_assembly_build_wo",
        "uq_assembly_build_posted_txn",
    ),
    "manufacturing.assembly_unbuild": (
        "ix_assembly_unbuild_assembly_date",
        "uq_assembly_unbuild_posted_txn",
    ),
    "manufacturing.assembly_unbuild_component": (
        "ix_assembly_unbuild_component_component",
        "ix_assembly_unbuild_component_condition",
        "ix_assembly_unbuild_component_posted",
    ),
    "costing.cogs_adjustment_line": (
        "ix_cogs_adjustment_line_item",
        "ix_cogs_adjustment_line_period",
    ),
}


# --------------------------------------------------------------------------- helpers


def _metadata_for(schema: str):
    return {
        "procurement": procurement_tables.metadata,
        "manufacturing": manufacturing_tables.metadata,
        "costing": costing_tables.metadata,
    }[schema]


def _normalise_predicate(predicate: str | None) -> str:
    return " ".join((predicate or "").replace("(", " ").replace(")", " ").split())


def _baseline_tool() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "inventory_baseline_for_0034", REPO_ROOT / "tools" / "inventory_baseline.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _load_migration_module(path: Path = MIGRATION_PATH, name: str = "migration_0034_under_test") -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


# --------------------------------------------------------------------------- metadata tests


@pytest.mark.parametrize(
    ("schema", "table_name", "index_name"),
    TARGETS,
    ids=[f"{schema}.{table}" for schema, table, _index in TARGETS],
)
def test_metadata_has_exactly_one_partial_unique_posted_index(schema: str, table_name: str, index_name: str) -> None:
    table = _metadata_for(schema).tables[f"{schema}.{table_name}"]

    posted_unique_constraints = [
        constraint
        for constraint in table.constraints
        if isinstance(constraint, UniqueConstraint)
        and "posted_transaction_id" in {column.name for column in constraint.columns}
    ]
    assert posted_unique_constraints == [], (
        f"{schema}.{table_name} still carries a UNIQUE constraint on posted_transaction_id"
    )

    posted_indexes = [
        index
        for index in table.indexes
        if {column.name for column in index.columns} == {"tenant_id", "posted_transaction_id"}
    ]
    assert [index.name for index in posted_indexes] == [index_name]

    index = posted_indexes[0]
    assert index.unique is True
    assert [column.name for column in index.columns] == ["tenant_id", "posted_transaction_id"]
    where = index.dialect_options["postgresql"].get("where")
    assert where is not None, f"{index_name} is not a partial index"
    assert _normalise_predicate(str(where)) == "posted_transaction_id IS NOT NULL"


@pytest.mark.parametrize(
    ("schema", "table_name", "index_name"),
    TARGETS,
    ids=[f"{schema}.{table}" for schema, table, _index in TARGETS],
)
def test_metadata_leaves_existing_constraints_and_indexes_untouched(
    schema: str, table_name: str, index_name: str
) -> None:
    table = _metadata_for(schema).tables[f"{schema}.{table_name}"]
    relation = f"{schema}.{table_name}"

    unique_constraints = sorted(
        constraint.name for constraint in table.constraints if isinstance(constraint, UniqueConstraint)
    )
    assert tuple(unique_constraints) == EXPECTED_UNIQUE_CONSTRAINTS[relation]

    index_names = sorted(index.name for index in table.indexes)
    assert tuple(index_names) == EXPECTED_INDEX_NAMES[relation]
    assert index_name in index_names


@pytest.mark.parametrize(
    ("schema", "table_name", "existing_index"),
    EXCLUDED,
    ids=[f"{schema}.{table}" for schema, table, _index in EXCLUDED],
)
def test_excluded_multi_row_child_tables_get_no_unique_posted_index(
    schema: str, table_name: str, existing_index: str | None
) -> None:
    table = _metadata_for(schema).tables[f"{schema}.{table_name}"]
    relation = f"{schema}.{table_name}"

    posted_indexes = [
        index for index in table.indexes if "posted_transaction_id" in {column.name for column in index.columns}
    ]
    assert all(index.unique is False for index in posted_indexes), relation
    assert [index.name for index in posted_indexes] == ([existing_index] if existing_index else [])

    posted_unique_constraints = [
        constraint
        for constraint in table.constraints
        if isinstance(constraint, UniqueConstraint)
        and "posted_transaction_id" in {column.name for column in constraint.columns}
    ]
    assert posted_unique_constraints == [], relation

    assert (
        tuple(sorted(constraint.name for constraint in table.constraints if isinstance(constraint, UniqueConstraint)))
        == EXPECTED_UNIQUE_CONSTRAINTS[relation]
    )
    assert tuple(sorted(index.name for index in table.indexes)) == EXPECTED_INDEX_NAMES[relation]


def test_0033_partial_unique_indexes_remain_in_metadata() -> None:
    modules = {
        "costing": costing_tables.metadata,
        "consigned": consigned_tables.metadata,
        "inventory_ledger": ledger_tables.metadata,
    }
    for schema, table_name, index_name in LIVE_SLICE_ONE_LINKS:
        table = modules[schema].tables[f"{schema}.{table_name}"]
        matching = [index for index in table.indexes if index.name == index_name]
        assert len(matching) == 1, f"{schema}.{table_name}.{index_name} missing from metadata"
        index = matching[0]
        assert index.unique is True
        assert [column.name for column in index.columns] == ["tenant_id", "posted_transaction_id"]
        where = index.dialect_options["postgresql"].get("where")
        assert where is not None and _normalise_predicate(str(where)) == "posted_transaction_id IS NOT NULL"

        posted_constraints = [
            constraint
            for constraint in table.constraints
            if isinstance(constraint, UniqueConstraint)
            and "posted_transaction_id" in {column.name for column in constraint.columns}
        ]
        assert posted_constraints == []
    retired = ledger_tables.metadata.tables["inventory_ledger.transfer_order"]
    assert "posted_transaction_id" not in {column.name for column in retired.columns}
    assert "uq_transfer_order_posted_txn" not in {index.name for index in retired.indexes}


def test_migration_targets_match_metadata_and_do_not_overlap_0033() -> None:
    migration = _load_migration_module()
    assert migration.revision == HEAD_REVISION
    assert migration.down_revision == PRIOR_REVISION
    assert migration.TARGET_TABLES == TARGETS
    assert len(migration.TARGET_TABLES) == 8

    prior = _load_migration_module(PRIOR_MIGRATION_PATH, name="migration_0033_for_0034_test")
    prior_tables = {f"{schema}.{table}" for schema, table in prior.LINK_TABLES}
    target_tables = {f"{schema}.{table}" for schema, table, _index in TARGETS}
    excluded_tables = {f"{schema}.{table}" for schema, table, _index in EXCLUDED}

    assert len(prior.LINK_TABLES) == 9 and len(prior_tables) == 9
    assert prior_tables.isdisjoint(target_tables)
    assert target_tables.isdisjoint(excluded_tables)
    # Every remaining one-to-one/multi-row posted-link table is classified exactly once.
    expected_remaining = {
        "procurement.item_receipt",
        "procurement.vendor_bill",
        "procurement.vendor_bill_variance",
        "procurement.vendor_credit",
        "procurement.vendor_return_authorization",
        "procurement.special_order_link",
        "manufacturing.assembly_build",
        "manufacturing.assembly_unbuild",
        "manufacturing.assembly_unbuild_component",
        "costing.cogs_adjustment_line",
    }
    assert target_tables | excluded_tables == expected_remaining


# --------------------------------------------------------------------------- chain tests


def test_chain_guard_rejects_revision_ids_longer_than_alembic_version_num(tmp_path) -> None:
    from app.migrations import chain_guard

    long_id = "0001_" + "a" * 28  # 33 characters > varchar(32)
    (tmp_path / f"{long_id}.py").write_text(
        f'revision = "{long_id}"\ndown_revision = None\n', encoding="utf-8"
    )
    result = chain_guard.validate_chain(tmp_path, None)
    assert not result.ok
    assert any("must be <= 32" in error and long_id in error for error in result.errors)


def test_0034_revises_0033_and_is_registered_head() -> None:
    from app.migrations import chain_guard

    revision, down_revision = chain_guard.read_revision_file(MIGRATION_PATH)
    assert revision == HEAD_REVISION
    assert down_revision == PRIOR_REVISION
    # public.alembic_version.version_num is varchar(32); revision ids must fit.
    assert len(HEAD_REVISION) <= 32

    result = chain_guard.run_guard(chain_guard.DEFAULT_VERSIONS_DIR, chain_guard.DEFAULT_MANIFEST)
    assert result.ok, result.errors
    position = result.revisions.index(HEAD_REVISION)
    assert position > 0 and result.revisions[position - 1] == PRIOR_REVISION
    assert "0035_fields_fks_identity" in result.revisions
    assert "0036_default_partitions" in result.revisions

    manifest = json.loads((REPO_ROOT / "design" / "feature-sets.json").read_text(encoding="utf-8"))
    registered = [
        entry for feature_set in manifest["feature_sets"] for entry in feature_set.get("migrations", [])
    ]
    assert f"alembic:{HEAD_REVISION}" in registered

    parallel = json.loads((REPO_ROOT / "design" / "parallel-plan.json").read_text(encoding="utf-8"))
    plan_revisions = [rev for task in parallel["tasks"] for rev in task.get("migration_revisions", [])]
    assert HEAD_REVISION in plan_revisions

    data_model = (REPO_ROOT / "design" / "DATA-MODEL.md").read_text(encoding="utf-8")
    assert f"| M18 | `{HEAD_REVISION}` |" in data_model


# --------------------------------------------------------------------------- DB integration helpers


def _raw_url() -> str:
    url = os.environ.get("TEST_DATABASE_URL") or os.environ.get("DATABASE_URL") or DEFAULT_URL
    return url.replace("postgresql+asyncpg://", "postgresql://")


def _admin_url() -> str:
    prefix, _, _database = _raw_url().rpartition("/")
    return f"{prefix}/postgres"


def _run_alembic(url: str, *args: str) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["ALEMBIC_DATABASE_URL"] = url
    env.pop("DATABASE_URL", None)
    with serialized_migrations():
        return subprocess.run(
            [sys.executable, "-m", "alembic", "-c", "alembic.ini", *args],
            cwd=REPO_ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=300,
        )


async def _create_temp_db() -> tuple[str, str]:
    import asyncpg

    db_name = f"inv_p2_0034_{uuid.uuid4().hex[:12]}"
    temp_url = _raw_url().rsplit("/", 1)[0] + f"/{db_name}"
    try:
        admin = await asyncpg.connect(_admin_url())
    except (OSError, asyncpg.PostgresError) as exc:
        pytest.skip(f"Postgres unavailable; live 0034 migration test skipped ({exc})")
    try:
        await admin.execute(f'CREATE DATABASE "{db_name}"')
    except asyncpg.PostgresError as exc:
        pytest.skip(f"Postgres role cannot CREATE DATABASE; live 0034 migration test skipped ({exc})")
    finally:
        await admin.close()
    return db_name, temp_url


async def _drop_temp_db(db_name: str) -> None:
    import asyncpg

    try:
        admin = await asyncpg.connect(_admin_url())
    except (OSError, asyncpg.PostgresError):
        return
    try:
        await admin.execute(f'DROP DATABASE IF EXISTS "{db_name}" WITH (FORCE)')
    finally:
        await admin.close()


def _catalog_relations() -> list[str]:
    relations = [f"{schema}.{table}" for schema, table, _index in TARGETS]
    relations += [f"{schema}.{table}" for schema, table, _index in SLICE_ONE_LINKS]
    relations += [f"{schema}.{table}" for schema, table, _index in EXCLUDED]
    relations.append("counts.inventory_count")
    return list(dict.fromkeys(relations))


async def _fetch_posted_link_indexes(conn: Any) -> list[dict[str, Any]]:
    rows = await conn.fetch(
        """
        SELECT n.nspname || '.' || c.relname AS relation,
               ic.relname AS name,
               i.indisunique AS is_unique,
               i.indisvalid AS is_valid,
               am.amname AS method,
               pg_get_expr(i.indpred, i.indrelid) AS predicate,
               con.conname AS constraint_name,
               con.contype::text AS constraint_type,
               ARRAY(
                   SELECT a.attname
                   FROM unnest(i.indkey::int2[]) WITH ORDINALITY AS k(attnum, ord)
                   JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = k.attnum
                   ORDER BY k.ord
               ) AS columns
        FROM pg_index i
        JOIN pg_class c ON c.oid = i.indrelid
        JOIN pg_namespace n ON n.oid = c.relnamespace
        JOIN pg_class ic ON ic.oid = i.indexrelid
        JOIN pg_am am ON am.oid = ic.relam
        LEFT JOIN pg_constraint con ON con.conindid = i.indexrelid AND con.contype IN ('u', 'p', 'x')
        WHERE (n.nspname || '.' || c.relname) = ANY($1::text[])
          AND EXISTS (
              SELECT 1
              FROM unnest(i.indkey::int2[]) AS k(attnum)
              JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = k.attnum
              WHERE a.attname = 'posted_transaction_id'
          )
        ORDER BY relation, name
        """,
        _catalog_relations(),
    )
    return [dict(row) for row in rows]


def _assert_partial_unique_row(row: dict[str, Any], relation: str) -> None:
    assert row["is_unique"] is True, relation
    assert row["is_valid"] is True, relation
    assert row["method"] == "btree", relation
    assert row["constraint_name"] is None, (relation, row["constraint_name"])
    assert list(row["columns"]) == ["tenant_id", "posted_transaction_id"], (relation, row["columns"])
    assert _normalise_predicate(row["predicate"]) == "posted_transaction_id IS NOT NULL", relation


async def _assert_catalog(conn: Any, *, expected_head: str) -> None:
    assert await conn.fetchval("select version_num from public.alembic_version") == expected_head
    rows = await _fetch_posted_link_indexes(conn)
    by_key = {(row["relation"], row["name"]): row for row in rows}

    for schema, table, index in TARGETS:
        relation = f"{schema}.{table}"
        row = by_key.get((relation, index))
        assert row is not None, f"missing {relation}.{index}"
        _assert_partial_unique_row(row, relation)
        relation_rows = [item for item in rows if item["relation"] == relation]
        assert [item["name"] for item in relation_rows] == [index], (relation, [item["name"] for item in relation_rows])

    for schema, table, index in LIVE_SLICE_ONE_LINKS:
        relation = f"{schema}.{table}"
        row = by_key.get((relation, index))
        assert row is not None, f"0033 index {relation}.{index} was lost"
        _assert_partial_unique_row(row, relation)
    assert by_key.get(("inventory_ledger.transfer_order", "uq_transfer_order_posted_txn")) is None

    counts_row = by_key.get(("counts.inventory_count", "uq_inventory_count_posted_txn"))
    assert counts_row is not None, "0031 counts partial unique index is missing"
    _assert_partial_unique_row(counts_row, "counts.inventory_count")

    component_rows = [row for row in rows if row["relation"] == "manufacturing.assembly_unbuild_component"]
    assert [row["name"] for row in component_rows] == ["ix_assembly_unbuild_component_posted"]
    assert component_rows[0]["is_unique"] is False and component_rows[0]["constraint_name"] is None
    assert [row for row in rows if row["relation"] == "costing.cogs_adjustment_line"] == []

    ib = _baseline_tool()
    constraints = await ib.fetch_constraints(conn)
    target_relations = {f"{schema}.{table}" for schema, table, _index in TARGETS}
    posted_unique_constraints = [
        c
        for c in constraints
        if c["relation"] in target_relations
        and c["type"] == "u"
        and "posted_transaction_id" in c["columns"]
    ]
    assert posted_unique_constraints == []


async def _assert_legacy_catalog(conn: Any) -> None:
    """At a pre-0034 0033 catalog: none of the eight target indexes, 0033's eight live indexes intact (transfer_order retired by 0040)."""
    assert await conn.fetchval("select version_num from public.alembic_version") == PRIOR_REVISION
    rows = await _fetch_posted_link_indexes(conn)
    by_key = {(row["relation"], row["name"]): row for row in rows}

    target_relations = {f"{schema}.{table}" for schema, table, _index in TARGETS}
    assert [row for row in rows if row["relation"] in target_relations] == []

    for schema, table, index in LIVE_SLICE_ONE_LINKS:
        row = by_key.get((f"{schema}.{table}", index))
        assert row is not None, f"0033 index {schema}.{table}.{index} was lost"
        _assert_partial_unique_row(row, f"{schema}.{table}")

    counts_row = by_key.get(("counts.inventory_count", "uq_inventory_count_posted_txn"))
    assert counts_row is not None
    _assert_partial_unique_row(counts_row, "counts.inventory_count")

    component_rows = [row for row in rows if row["relation"] == "manufacturing.assembly_unbuild_component"]
    assert [row["name"] for row in component_rows] == ["ix_assembly_unbuild_component_posted"]
    assert component_rows[0]["is_unique"] is False
    assert [row for row in rows if row["relation"] == "costing.cogs_adjustment_line"] == []


async def _assert_fk_preservation(conn: Any) -> None:
    ib = _baseline_tool()
    model = ib.load_expected_model(ib.DEFAULT_MODEL)
    assert model.loaded, model.error
    assert len(model.migration_only_fks) == 43
    constraints = [c for c in await ib.fetch_constraints(conn) if c["schema"] in ib.CORE_SCHEMAS]

    diff = ib.diff_migration_only_fks(model, constraints)
    assert diff["status"] == "match", diff
    assert diff["installed_matched"] == 43, diff
    assert diff["missing"] == [] and diff["definition_mismatches"] == [], diff

    totals = ib.diff_fk_totals(model, constraints)
    # 0034 is no longer head: 22 metadata FKs from 0008/0014 exist here; 0035 adds the remaining 11
    # (10 balance/bin/lot FKs + the deferred reason-code FK); 0037 adds the in-transit holder FK and
    # 0038 adds the import FKs (incl. the inline import_batch_row->inventory_transaction FK compiled
    # by 0008, hence +1 here). P4-1/0041 also removes the 3 group_average_balance FKs from the fresh
    # 0011 build (285 - 3 = 282 here; head core total is 300 at 0041, not 303).
    assert totals["installed"] == 282, totals


def _unrelated_catalog_signature(
    constraints: list[dict[str, Any]], indexes: list[dict[str, Any]]
) -> tuple[list[tuple[Any, ...]], list[tuple[Any, ...]]]:
    target_index_names = {index for _schema, _table, index in TARGETS}
    constraint_signature = sorted(
        (c["relation"], c["name"], c["type"], tuple(c["columns"]), c["definition"]) for c in constraints
    )
    index_signature = sorted(
        (i["relation"], i["name"], i["is_unique"], i["predicate"], i["definition"])
        for i in indexes
        if i["name"] not in target_index_names
    )
    return constraint_signature, index_signature


async def _simulate_legacy_0033_catalog(conn: Any) -> None:
    """Model an existing pre-0034 0033 DB: the eight indexes do not exist yet.

    A fresh build compiles current metadata, so 0017/0020 already create them; an existing 0033 DB
    does not have them. Dropping them from the throwaway catalog exercises the real upgrade path.
    """
    async with conn.transaction():
        for schema, _table, index in TARGETS:
            await conn.execute(f"DROP INDEX IF EXISTS {schema}.{index}")


@dataclass
class _HeaderTargets:
    vendor_id: uuid.UUID
    item_id: uuid.UUID
    uom_id: uuid.UUID
    location_id: uuid.UUID
    assembly_item_id: uuid.UUID
    purchase_order_id: uuid.UUID
    purchase_order_line_id: uuid.UUID
    vendor_bill_id: uuid.UUID
    vendor_bill_line_id: uuid.UUID


async def _ensure_targets(conn: Any, tenant_id: uuid.UUID) -> _HeaderTargets:
    """Create the minimal parent rows needed by the eight document headers."""
    suffix = uuid.uuid4().hex[:10]
    vendor_id = uuid.uuid4()
    await conn.execute(
        "INSERT INTO procurement.vendor (id, tenant_id, vendor_number, name) VALUES ($1, $2, $3, $4)",
        vendor_id,
        tenant_id,
        f"P2H-V-{suffix}",
        f"P2H vendor {suffix}",
    )
    item_type_id = uuid.uuid4()
    await conn.execute(
        "INSERT INTO item_master.item_type_definition (id, tenant_id, code, name) VALUES ($1, $2, $3, $4)",
        item_type_id,
        tenant_id,
        f"P2H-IT-{suffix}",
        f"P2H item type {suffix}",
    )
    uom_type_id = uuid.uuid4()
    await conn.execute(
        "INSERT INTO item_master.uom_type (id, tenant_id, name, code) VALUES ($1, $2, $3, $4)",
        uom_type_id,
        tenant_id,
        f"P2H uom type {suffix}",
        f"P2H-UT-{suffix}",
    )
    uom_id = uuid.uuid4()
    await conn.execute(
        "INSERT INTO item_master.uom (id, tenant_id, uom_type_id, code, name) VALUES ($1, $2, $3, $4, $5)",
        uom_id,
        tenant_id,
        uom_type_id,
        f"P2H-EA-{suffix}",
        f"P2H each {suffix}",
    )
    item_id = uuid.uuid4()
    await conn.execute(
        "INSERT INTO item_master.item (id, tenant_id, item_number, display_name, item_type_id) "
        "VALUES ($1, $2, $3, $4, $5)",
        item_id,
        tenant_id,
        f"P2H-ITEM-{suffix}",
        f"P2H item {suffix}",
        item_type_id,
    )
    location_id = uuid.uuid4()
    await conn.execute(
        "INSERT INTO traceability.location (id, tenant_id, code, name, location_type) "
        "VALUES ($1, $2, $3, $4, 'WAREHOUSE')",
        location_id,
        tenant_id,
        f"P2H-LOC-{suffix}",
        f"P2H location {suffix}",
    )
    assembly_item_id = uuid.uuid4()
    await conn.execute(
        "INSERT INTO manufacturing.assembly_item (id, tenant_id, item_id) VALUES ($1, $2, $3)",
        assembly_item_id,
        tenant_id,
        item_id,
    )
    purchase_order_id = uuid.uuid4()
    await conn.execute(
        "INSERT INTO procurement.purchase_order "
        "(id, tenant_id, document_number, transaction_date, vendor_id) "
        "VALUES ($1, $2, $3, DATE '2026-12-01', $4)",
        purchase_order_id,
        tenant_id,
        f"P2H-PO-{suffix}",
        vendor_id,
    )
    purchase_order_line_id = uuid.uuid4()
    await conn.execute(
        "INSERT INTO procurement.purchase_order_line "
        "(id, tenant_id, purchase_order_id, line_number, qty_ordered) VALUES ($1, $2, $3, 1, 1)",
        purchase_order_line_id,
        tenant_id,
        purchase_order_id,
    )
    vendor_bill_id = uuid.uuid4()
    await conn.execute(
        "INSERT INTO procurement.vendor_bill "
        "(id, tenant_id, document_number, vendor_id, vendor_bill_number, transaction_date) "
        "VALUES ($1, $2, $3, $4, $5, DATE '2026-12-01')",
        vendor_bill_id,
        tenant_id,
        f"P2H-BILL-{suffix}",
        vendor_id,
        f"P2H-VB-{suffix}",
    )
    vendor_bill_line_id = uuid.uuid4()
    await conn.execute(
        "INSERT INTO procurement.vendor_bill_line (id, tenant_id, vendor_bill_id, line_number) "
        "VALUES ($1, $2, $3, 1)",
        vendor_bill_line_id,
        tenant_id,
        vendor_bill_id,
    )
    return _HeaderTargets(
        vendor_id=vendor_id,
        item_id=item_id,
        uom_id=uom_id,
        location_id=location_id,
        assembly_item_id=assembly_item_id,
        purchase_order_id=purchase_order_id,
        purchase_order_line_id=purchase_order_line_id,
        vendor_bill_id=vendor_bill_id,
        vendor_bill_line_id=vendor_bill_line_id,
    )


async def _insert_posted_doc(
    conn: Any,
    key: str,
    tenant_id: uuid.UUID,
    posted_transaction_id: uuid.UUID | None,
    targets: _HeaderTargets,
) -> None:
    row_id = uuid.uuid4()
    tag = row_id.hex[:12]
    if key == "item_receipt":
        await conn.execute(
            "INSERT INTO procurement.item_receipt "
            "(id, tenant_id, document_number, vendor_id, posted_transaction_id) VALUES ($1, $2, $3, $4, $5)",
            row_id,
            tenant_id,
            f"P2H-IR-{tag}",
            targets.vendor_id,
            posted_transaction_id,
        )
    elif key == "vendor_bill":
        await conn.execute(
            "INSERT INTO procurement.vendor_bill "
            "(id, tenant_id, document_number, vendor_id, vendor_bill_number, transaction_date, "
            " posted_transaction_id) VALUES ($1, $2, $3, $4, $5, DATE '2026-12-01', $6)",
            row_id,
            tenant_id,
            f"P2H-BILL-{tag}",
            targets.vendor_id,
            f"P2H-VB-{tag}",
            posted_transaction_id,
        )
    elif key == "vendor_bill_variance":
        await conn.execute(
            "INSERT INTO procurement.vendor_bill_variance "
            "(id, tenant_id, vendor_bill_line_id, variance_type, variance_amount, posted_transaction_id) "
            "VALUES ($1, $2, $3, 'PRICE', 5, $4)",
            row_id,
            tenant_id,
            targets.vendor_bill_line_id,
            posted_transaction_id,
        )
    elif key == "vendor_credit":
        await conn.execute(
            "INSERT INTO procurement.vendor_credit "
            "(id, tenant_id, document_number, vendor_id, vendor_credit_number, transaction_date, "
            " posted_transaction_id) VALUES ($1, $2, $3, $4, $5, DATE '2026-12-01', $6)",
            row_id,
            tenant_id,
            f"P2H-VC-{tag}",
            targets.vendor_id,
            f"P2H-VCN-{tag}",
            posted_transaction_id,
        )
    elif key == "vendor_return_authorization":
        await conn.execute(
            "INSERT INTO procurement.vendor_return_authorization "
            "(id, tenant_id, document_number, vendor_id, transaction_date, posted_transaction_id) "
            "VALUES ($1, $2, $3, $4, DATE '2026-12-01', $5)",
            row_id,
            tenant_id,
            f"P2H-VR-{tag}",
            targets.vendor_id,
            posted_transaction_id,
        )
    elif key == "special_order_link":
        await conn.execute(
            "INSERT INTO procurement.special_order_link "
            "(id, tenant_id, link_type, external_sales_ref, external_sales_line_ref, item_id, "
            " purchase_order_id, purchase_order_line_id, qty, posted_transaction_id) "
            "VALUES ($1, $2, 'DROP_SHIP', $3, $4, $5, $6, $7, 1, $8)",
            row_id,
            tenant_id,
            f"P2H-SO-{tag}",
            f"P2H-LINE-{tag}",
            targets.item_id,
            targets.purchase_order_id,
            targets.purchase_order_line_id,
            posted_transaction_id,
        )
    elif key in {"assembly_build", "assembly_unbuild"}:
        qty_column = "qty_built" if key == "assembly_build" else "qty_unbuilt"
        prefix = "P2H-AB" if key == "assembly_build" else "P2H-AU"
        await conn.execute(
            f"INSERT INTO manufacturing.{key} "
            "(id, tenant_id, document_number, transaction_date, assembly_item_id, "
            f" {qty_column}, uom_id, location_id, posted_transaction_id) "
            "VALUES ($1, $2, $3, DATE '2026-12-01', $4, 1, $5, $6, $7)",
            row_id,
            tenant_id,
            f"{prefix}-{tag}",
            targets.assembly_item_id,
            targets.uom_id,
            targets.location_id,
            posted_transaction_id,
        )
    else:  # pragma: no cover - programming error in the test
        raise AssertionError(f"unknown document key {key!r}")


async def _assert_multiple_unposted_allowed(conn: Any, tenant_id: uuid.UUID, targets: _HeaderTargets) -> None:
    for key in TARGET_KEYS:
        await _insert_posted_doc(conn, key, tenant_id, None, targets)
        await _insert_posted_doc(conn, key, tenant_id, None, targets)


async def _assert_duplicate_non_null_rejected(
    conn: Any, tenant_id: uuid.UUID, targets: _HeaderTargets
) -> None:
    import asyncpg

    for key in TARGET_KEYS:
        posted_transaction_id = uuid.uuid4()
        await _insert_posted_doc(conn, key, tenant_id, posted_transaction_id, targets)
        with pytest.raises(asyncpg.UniqueViolationError):
            await _insert_posted_doc(conn, key, tenant_id, posted_transaction_id, targets)


async def _target_row_counts(conn: Any) -> dict[str, int]:
    counts: dict[str, int] = {}
    for schema, table, _index in TARGETS:
        counts[f"{schema}.{table}"] = int(await conn.fetchval(f"SELECT count(*) FROM {schema}.{table}"))
    return counts


# --------------------------------------------------------------------------- DB integration tests


@pytest.mark.integration
async def test_fresh_0033_to_head_upgrade_catalog_fks_and_behavior() -> None:
    import asyncpg

    db_name, url = await _create_temp_db()
    conn = None
    try:
        # Fresh path from current metadata: 0017/0020 already compile the eight new indexes, so at
        # 0033 the target shape exists and 0034's CREATE IF NOT EXISTS must be an idempotent no-op.
        upgrade_prior = _run_alembic(url, "upgrade", PRIOR_REVISION)
        assert upgrade_prior.returncode == 0, upgrade_prior.stdout + upgrade_prior.stderr
        conn = await asyncpg.connect(url)
        await _assert_catalog(conn, expected_head=PRIOR_REVISION)

        upgrade_head = _run_alembic(url, "upgrade", HEAD_REVISION)
        assert upgrade_head.returncode == 0, upgrade_head.stdout + upgrade_head.stderr
        await _assert_catalog(conn, expected_head=HEAD_REVISION)
        await _assert_fk_preservation(conn)

        targets = await _ensure_targets(conn, SYSTEM_TENANT_ID)
        await _assert_multiple_unposted_allowed(conn, SYSTEM_TENANT_ID, targets)
        await _assert_duplicate_non_null_rejected(conn, SYSTEM_TENANT_ID, targets)
    finally:
        if conn is not None:
            await conn.close()
        try:
            await _drop_temp_db(db_name)
        except Exception:  # pragma: no cover - defensive cleanup
            pass


@pytest.mark.integration
async def test_dirty_0033_upgrade_preflight_downgrade_and_reupgrade() -> None:
    import asyncpg

    db_name, url = await _create_temp_db()
    conn = None
    try:
        upgrade_prior = _run_alembic(url, "upgrade", PRIOR_REVISION)
        assert upgrade_prior.returncode == 0, upgrade_prior.stdout + upgrade_prior.stderr
        conn = await asyncpg.connect(url)
        await _simulate_legacy_0033_catalog(conn)
        await _assert_legacy_catalog(conn)

        ib = _baseline_tool()
        legacy_others = _unrelated_catalog_signature(
            await ib.fetch_constraints(conn), await ib.fetch_indexes(conn)
        )
        await _assert_fk_preservation(conn)

        targets = await _ensure_targets(conn, SYSTEM_TENANT_ID)
        for key in TARGET_KEYS:
            posted_transaction_id = uuid.uuid4()
            await _insert_posted_doc(conn, key, SYSTEM_TENANT_ID, posted_transaction_id, targets)
            await _insert_posted_doc(conn, key, SYSTEM_TENANT_ID, posted_transaction_id, targets)

        failed = _run_alembic(url, "upgrade", HEAD_REVISION)
        output = failed.stdout + failed.stderr
        assert failed.returncode != 0, "upgrade must fail on duplicate non-null posted links"
        assert "Posted-link preflight failed" in output, output
        assert "0034 header tables" in output, output
        assert "no DDL was executed" in output, output
        for schema, table, _index in TARGETS:
            assert f"{schema}.{table}: 1 duplicate link(s)" in output, output
        assert "has 2 rows" in output, output
        # 0034's preflight must not recheck/name the nine tables already guarded by 0033.
        for slice_one_schema in ("inventory_ledger.", "costing.", "consigned."):
            assert slice_one_schema not in output, output

        # Preflight ran before DDL: no index was created, still at 0033, catalog unchanged.
        await _assert_legacy_catalog(conn)
        assert _unrelated_catalog_signature(
            await ib.fetch_constraints(conn), await ib.fetch_indexes(conn)
        ) == legacy_others

        # Resolve duplicates, then upgrade succeeds.
        for schema, table, _index in TARGETS:
            await conn.execute(f"DELETE FROM {schema}.{table} WHERE posted_transaction_id IS NOT NULL")
        upgrade_head = _run_alembic(url, "upgrade", HEAD_REVISION)
        assert upgrade_head.returncode == 0, upgrade_head.stdout + upgrade_head.stderr
        await _assert_catalog(conn, expected_head=HEAD_REVISION)
        await _assert_fk_preservation(conn)
        assert _unrelated_catalog_signature(
            await ib.fetch_constraints(conn), await ib.fetch_indexes(conn)
        ) == legacy_others

        await _assert_multiple_unposted_allowed(conn, SYSTEM_TENANT_ID, targets)
        await _assert_duplicate_non_null_rejected(conn, SYSTEM_TENANT_ID, targets)

        # Downgrade only drops the eight indexes; it restores no constraint, so multiple unposted
        # rows must not block it and no rows may be deleted.
        before = await _target_row_counts(conn)
        downgrade = _run_alembic(url, "downgrade", PRIOR_REVISION)
        assert downgrade.returncode == 0, downgrade.stdout + downgrade.stderr
        await _assert_legacy_catalog(conn)
        assert await _target_row_counts(conn) == before
        await _assert_fk_preservation(conn)
        assert _unrelated_catalog_signature(
            await ib.fetch_constraints(conn), await ib.fetch_indexes(conn)
        ) == legacy_others

        reupgrade = _run_alembic(url, "upgrade", HEAD_REVISION)
        assert reupgrade.returncode == 0, reupgrade.stdout + reupgrade.stderr
        await _assert_catalog(conn, expected_head=HEAD_REVISION)
        assert await _target_row_counts(conn) == before
        await _assert_fk_preservation(conn)
    finally:
        if conn is not None:
            await conn.close()
        try:
            await _drop_temp_db(db_name)
        except Exception:  # pragma: no cover - defensive cleanup
            pass
