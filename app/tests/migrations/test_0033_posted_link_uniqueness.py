"""Tests for migration 0033 (posted-transaction link uniqueness) and matching metadata.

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
from app.modules.counts import tables as counts_tables
from app.modules.inventory_ledger import tables as ledger_tables
from app.tests.utils.migration_lock import serialized_migrations

REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_URL = "postgresql+asyncpg://inventory:inventory-dev-password@localhost:5432/inventory"
HEAD_REVISION = "0033_posted_link_uniqueness"
PRIOR_REVISION = "0032_currency_global_writes"
MIGRATION_PATH = REPO_ROOT / "app" / "migrations" / "versions" / "0033_posted_link_uniqueness.py"
SYSTEM_TENANT_ID = uuid.UUID("00000000-0000-0000-0000-000000000000")

#: ``(schema, table, partial unique index name, old NULLS NOT DISTINCT constraint or None)``.
POSTED_LINKS: tuple[tuple[str, str, str, str | None], ...] = (
    ("costing", "cogs_adjustment", "uq_cogs_adjustment_posted", "uq_cogs_adjustment_posted"),
    ("costing", "landed_cost", "uq_landed_posted", "uq_landed_posted"),
    ("costing", "cost_revaluation", "uq_revaluation_posted", "uq_revaluation_posted"),
    (
        "consigned",
        "consignment_ownership_transfer",
        "uq_consignment_transfer_posted",
        "uq_consignment_transfer_posted",
    ),
    ("inventory_ledger", "inventory_transfer", "uq_inventory_transfer_posted_txn", None),
    ("inventory_ledger", "transfer_order", "uq_transfer_order_posted_txn", None),
    ("inventory_ledger", "inventory_adjustment", "uq_inventory_adjustment_posted_txn", None),
    ("inventory_ledger", "inventory_worksheet", "uq_inventory_worksheet_posted_txn", None),
    ("inventory_ledger", "inventory_distribution", "uq_inventory_distribution_posted_txn", None),
)
#: 0040 retires ``transfer_order.posted_transaction_id`` (D-09/M-14: stage links are the
#: provenance authority). The historical 0033 constants keep the 9-row shape; tests that inspect
#: the current metadata/head schema exclude the retired link.
RETIRED_BY_0040 = {("inventory_ledger", "transfer_order")}
LIVE_POSTED_LINKS: tuple[tuple[str, str, str, str | None], ...] = tuple(
    row for row in POSTED_LINKS if (row[0], row[1]) not in RETIRED_BY_0040
)
DOC_KEYS: tuple[str, ...] = (
    "cogs_adjustment",
    "landed_cost",
    "cost_revaluation",
    "consignment_ownership_transfer",
    "inventory_transfer",
    "inventory_adjustment",
    "inventory_worksheet",
    "inventory_distribution",
)
LEDGER_DOC_KEYS: tuple[str, ...] = (
    "inventory_transfer",
    "inventory_adjustment",
    "inventory_worksheet",
    "inventory_distribution",
)

#: Existing unique constraints on the nine tables that the migration must not touch.
EXPECTED_UNIQUE_CONSTRAINTS: dict[str, tuple[str, ...]] = {
    "costing.cogs_adjustment": ("uq_cogs_adjustment_tenant_id_id",),
    "costing.landed_cost": ("uq_landed_cost_tenant_id_id",),
    "costing.cost_revaluation": ("uq_cost_revaluation_tenant_id_id",),
    "consigned.consignment_ownership_transfer": (
        "uq_consignment_ownership_transfer_tenant_id_id",
        "uq_consignment_transfer_number",
    ),
    "inventory_ledger.inventory_transfer": (
        "uq_inventory_transfer_number",
        "uq_inventory_transfer_tenant_id_id",
    ),
    "inventory_ledger.transfer_order": ("uq_transfer_order_number", "uq_transfer_order_tenant_id_id"),
    "inventory_ledger.inventory_adjustment": (
        "uq_inventory_adjustment_number",
        "uq_inventory_adjustment_tenant_id_id",
    ),
    "inventory_ledger.inventory_worksheet": (
        "uq_inventory_worksheet_number",
        "uq_inventory_worksheet_tenant_id_id",
    ),
    "inventory_ledger.inventory_distribution": (
        "uq_inventory_distribution_number",
        "uq_inventory_distribution_tenant_id_id",
    ),
}

#: Existing index names on the nine tables, including the new partial unique index.
EXPECTED_INDEX_NAMES: dict[str, tuple[str, ...]] = {
    "costing.cogs_adjustment": (
        "ix_cogs_adjustment_type_created",
        "uq_cogs_adjustment_document_number",
        "uq_cogs_adjustment_posted",
    ),
    "costing.landed_cost": (
        "ix_landed_cost_status",
        "ix_landed_cost_vendor_date",
        "uq_landed_cost_document_number",
        "uq_landed_posted",
    ),
    "costing.cost_revaluation": (
        "ix_cost_revaluation_status_created",
        "uq_cost_revaluation_document_number",
        "uq_revaluation_posted",
    ),
    "consigned.consignment_ownership_transfer": (
        "ix_consignment_ownership_transfer_agreement",
        "ix_consignment_ownership_transfer_status",
        "ix_consignment_ownership_transfer_vendor_date",
        "uq_consignment_transfer_posted",
    ),
    "inventory_ledger.inventory_transfer": (
        "ix_transfer_from",
        "ix_transfer_to",
        "uq_inventory_transfer_posted_txn",
    ),
    "inventory_ledger.transfer_order": (
        "ix_to_from_status",
        "ix_to_to_status",
    ),
    "inventory_ledger.inventory_adjustment": (
        "ix_adj_date",
        "ix_adj_import_batch",
        "uq_inventory_adjustment_import_row",
        "uq_inventory_adjustment_posted_txn",
    ),
    "inventory_ledger.inventory_worksheet": ("uq_inventory_worksheet_posted_txn",),
    "inventory_ledger.inventory_distribution": (
        "ix_dist_status",
        "uq_inventory_distribution_posted_txn",
    ),
}


# --------------------------------------------------------------------------- helpers


def _metadata_for(schema: str):
    metadata = {
        "costing": costing_tables.metadata,
        "consigned": consigned_tables.metadata,
        "inventory_ledger": ledger_tables.metadata,
    }[schema]
    return metadata


def _normalise_predicate(predicate: str | None) -> str:
    """Strip PG's pretty-printing parentheses/whitespace from an index predicate."""
    return " ".join((predicate or "").replace("(", " ").replace(")", " ").split())


def _baseline_tool() -> ModuleType:
    """Load ``tools/inventory_baseline.py`` (catalog readers + expected 43-FK model)."""
    spec = importlib.util.spec_from_file_location(
        "inventory_baseline_for_0033", REPO_ROOT / "tools" / "inventory_baseline.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _load_migration_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("migration_0033_under_test", MIGRATION_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


# --------------------------------------------------------------------------- metadata tests


@pytest.mark.parametrize(
    ("schema", "table_name", "index_name", "old_constraint"),
    LIVE_POSTED_LINKS,
    ids=[f"{schema}.{table}" for schema, table, _index, _old in LIVE_POSTED_LINKS],
)
def test_metadata_has_exactly_one_partial_unique_posted_index(
    schema: str, table_name: str, index_name: str, old_constraint: str | None
) -> None:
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

    if old_constraint is not None:
        assert old_constraint not in {constraint.name for constraint in table.constraints}


@pytest.mark.parametrize(
    ("schema", "table_name", "index_name", "old_constraint"),
    LIVE_POSTED_LINKS,
    ids=[f"{schema}.{table}" for schema, table, _index, _old in LIVE_POSTED_LINKS],
)
def test_metadata_leaves_existing_constraints_and_indexes_untouched(
    schema: str, table_name: str, index_name: str, old_constraint: str | None
) -> None:
    table = _metadata_for(schema).tables[f"{schema}.{table_name}"]
    relation = f"{schema}.{table_name}"

    unique_constraints = sorted(
        constraint.name
        for constraint in table.constraints
        if isinstance(constraint, UniqueConstraint)
    )
    assert tuple(unique_constraints) == EXPECTED_UNIQUE_CONSTRAINTS[relation]

    index_names = sorted(index.name for index in table.indexes)
    assert tuple(index_names) == EXPECTED_INDEX_NAMES[relation]
    assert index_name in index_names


def test_counts_0031_partial_unique_index_remains() -> None:
    table = counts_tables.metadata.tables["counts.inventory_count"]

    indexes = [index for index in table.indexes if index.name == "uq_inventory_count_posted_txn"]
    assert len(indexes) == 1
    index = indexes[0]
    assert index.unique is True
    assert [column.name for column in index.columns] == ["tenant_id", "posted_transaction_id"]
    where = index.dialect_options["postgresql"].get("where")
    assert where is not None
    assert _normalise_predicate(str(where)) == "posted_transaction_id IS NOT NULL"

    posted_unique_constraints = [
        constraint
        for constraint in table.constraints
        if isinstance(constraint, UniqueConstraint)
        and "posted_transaction_id" in {column.name for column in constraint.columns}
    ]
    assert posted_unique_constraints == []


def test_migration_targets_match_metadata() -> None:
    migration = _load_migration_module()
    assert migration.revision == HEAD_REVISION
    assert migration.down_revision == PRIOR_REVISION

    assert migration.REPLACED_CONSTRAINTS == tuple(row for row in POSTED_LINKS if row[3] is not None)
    assert migration.ADDED_LEDGER_INDEXES == tuple(
        (schema, table, index) for schema, table, index, old in POSTED_LINKS if old is None
    )
    assert set(migration.LINK_TABLES) == {(schema, table) for schema, table, _index, _old in POSTED_LINKS}

    for schema, table_name, index_name, _old in LIVE_POSTED_LINKS:
        table = _metadata_for(schema).tables[f"{schema}.{table_name}"]
        assert index_name in {index.name for index in table.indexes}
    retired = _metadata_for("inventory_ledger").tables["inventory_ledger.transfer_order"]
    assert "posted_transaction_id" not in {column.name for column in retired.columns}


# --------------------------------------------------------------------------- chain tests


def test_0033_revises_0032_and_is_registered_in_the_chain() -> None:
    from app.migrations import chain_guard

    revision, down_revision = chain_guard.read_revision_file(MIGRATION_PATH)
    assert revision == HEAD_REVISION
    assert down_revision == PRIOR_REVISION

    result = chain_guard.run_guard(chain_guard.DEFAULT_VERSIONS_DIR, chain_guard.DEFAULT_MANIFEST)
    assert result.ok, result.errors
    # 0033 is no longer the head (0034 follows it); it must still directly follow 0032.
    position = result.revisions.index(HEAD_REVISION)
    assert position > 0 and result.revisions[position - 1] == PRIOR_REVISION

    manifest = json.loads((REPO_ROOT / "design" / "feature-sets.json").read_text(encoding="utf-8"))
    registered = [
        entry
        for feature_set in manifest["feature_sets"]
        for entry in feature_set.get("migrations", [])
    ]
    assert f"alembic:{HEAD_REVISION}" in registered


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

    db_name = f"inv_p2_0033_{uuid.uuid4().hex[:12]}"
    temp_url = _raw_url().rsplit("/", 1)[0] + f"/{db_name}"
    try:
        admin = await asyncpg.connect(_admin_url())
    except (OSError, asyncpg.PostgresError) as exc:
        pytest.skip(f"Postgres unavailable; live 0033 migration test skipped ({exc})")
    try:
        await admin.execute(f'CREATE DATABASE "{db_name}"')
    except asyncpg.PostgresError as exc:
        pytest.skip(f"Postgres role cannot CREATE DATABASE; live 0033 migration test skipped ({exc})")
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


async def _fetch_posted_link_indexes(conn: Any) -> list[dict[str, Any]]:
    relations = [f"{schema}.{table}" for schema, table, _index, _old in LIVE_POSTED_LINKS]
    relations.append("counts.inventory_count")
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
        relations,
    )
    return [dict(row) for row in rows]


async def _assert_head_catalog(conn: Any) -> None:
    assert await conn.fetchval("select version_num from public.alembic_version") == HEAD_REVISION
    ib = _baseline_tool()
    constraints = await ib.fetch_constraints(conn)

    for schema, table, _index, old_constraint in LIVE_POSTED_LINKS:
        relation = f"{schema}.{table}"
        if old_constraint is not None:
            assert (relation, old_constraint, "u") not in {
                (c["relation"], c["name"], c["type"]) for c in constraints
            }
        posted_constraints = [
            c
            for c in constraints
            if c["relation"] == relation
            and c["type"] == "u"
            and "posted_transaction_id" in c["columns"]
        ]
        assert posted_constraints == [], (relation, posted_constraints)

    rows = await _fetch_posted_link_indexes(conn)
    got = {(row["relation"], row["name"]): row for row in rows}
    got_nine = {key: row for key, row in got.items() if key[0] != "counts.inventory_count"}
    expected = {(f"{schema}.{table}", index) for schema, table, index, _old in LIVE_POSTED_LINKS}
    assert set(got_nine) == expected, sorted(set(got_nine) ^ expected)
    for (relation, _name), row in got_nine.items():
        assert row["is_unique"] is True, relation
        assert row["is_valid"] is True, relation
        assert row["method"] == "btree", relation
        assert row["constraint_name"] is None, (relation, row["constraint_name"])
        assert list(row["columns"]) == ["tenant_id", "posted_transaction_id"], (relation, row["columns"])
        assert _normalise_predicate(row["predicate"]) == "posted_transaction_id IS NOT NULL", relation

    # The 0031 counts partial unique index must survive this migration untouched.
    counts_row = got.get(("counts.inventory_count", "uq_inventory_count_posted_txn"))
    assert counts_row is not None, "0031 counts partial unique index is missing"
    assert counts_row["is_unique"] is True and counts_row["is_valid"] is True
    assert counts_row["constraint_name"] is None
    assert list(counts_row["columns"]) == ["tenant_id", "posted_transaction_id"]
    assert _normalise_predicate(counts_row["predicate"]) == "posted_transaction_id IS NOT NULL"


async def _assert_fk_preservation(conn: Any) -> None:
    ib = _baseline_tool()
    model = ib.load_expected_model(ib.DEFAULT_MODEL)
    assert model.loaded, model.error
    assert len(model.migration_only_fks) == 43
    # The baseline compares the six core-model schemas (platform tables are the FK *targets*).
    constraints = [c for c in await ib.fetch_constraints(conn) if c["schema"] in ib.CORE_SCHEMAS]

    diff = ib.diff_migration_only_fks(model, constraints)
    assert diff["status"] == "match", diff
    assert diff["installed_matched"] == 43, diff
    assert diff["missing"] == [] and diff["definition_mismatches"] == [], diff

    totals = ib.diff_fk_totals(model, constraints)
    # 0033 is no longer head: at this revision the metadata FKs compiled by 0008/0014 exist; the
    # balance/bin/lot FKs and the deferred reason-code FK are added by 0035, 0037 adds the
    # in-transit holder_location_id FK and 0038 adds the import batch/row/transaction FKs (0038 also
    # adds the inline import_batch_row->inventory_transaction FK compiled by 0008, hence +1 here).
    # P4-1/0041: 0011 no longer compiles group_average_balance on a fresh rebuild, so its 3 FKs
    # (tenant, item, location_costing_group) are absent here: 285 - 3 = 282.
    assert totals["installed"] == 282, totals


def _unrelated_catalog_signature(
    constraints: list[dict[str, Any]], indexes: list[dict[str, Any]]
) -> tuple[list[tuple[Any, ...]], list[tuple[Any, ...]]]:
    old_names = {old for _schema, _table, _index, old in POSTED_LINKS if old is not None}
    target_index_names = {index for _schema, _table, index, _old in POSTED_LINKS}
    constraint_signature = sorted(
        (c["relation"], c["name"], c["type"], tuple(c["columns"]), c["definition"])
        for c in constraints
        if c["name"] not in old_names
    )
    index_signature = sorted(
        (i["relation"], i["name"], i["is_unique"], i["predicate"], i["definition"])
        for i in indexes
        if i["name"] not in target_index_names
    )
    return constraint_signature, index_signature


async def _simulate_legacy_0032_catalog(conn: Any) -> None:
    """Model a pre-fix 0032 installed catalog: four old constraints, no posted-link indexes.

    A fresh DB built from current metadata already carries the new indexes; an existing 0032 DB
    carries the four NULLS NOT DISTINCT constraints. Rewind the throwaway catalog so the upgrade
    path for existing databases is exercised.
    """
    async with conn.transaction():
        for schema, _table, index, _old in POSTED_LINKS:
            await conn.execute(f"DROP INDEX IF EXISTS {schema}.{index}")
        for schema, table, _index, old in POSTED_LINKS:
            if old is not None:
                await conn.execute(
                    f"ALTER TABLE {schema}.{table} ADD CONSTRAINT {old} "
                    "UNIQUE NULLS NOT DISTINCT (tenant_id, posted_transaction_id)"
                )


async def _assert_legacy_catalog(conn: Any) -> None:
    ib = _baseline_tool()
    constraints = await ib.fetch_constraints(conn)
    present = {(c["relation"], c["name"], c["type"]) for c in constraints}
    for schema, table, _index, old in LIVE_POSTED_LINKS:
        if old is not None:
            assert (f"{schema}.{table}", old, "u") in present

    rows = await _fetch_posted_link_indexes(conn)
    by_key = {(row["relation"], row["name"]): row for row in rows}
    for schema, table, index, old in LIVE_POSTED_LINKS:
        relation = f"{schema}.{table}"
        row = by_key.get((relation, index))
        if old is None:
            assert row is None, f"{relation}.{index} must not exist on a legacy 0032 catalog"
        else:
            # The old NULLS NOT DISTINCT constraint owns a constraint-backed unique index.
            assert row is not None, f"legacy constraint index {relation}.{index} is missing"
            assert row["constraint_type"] == "u" and row["constraint_name"] == old, row
            assert row["is_unique"] is True
            assert row["predicate"] is None, "the legacy constraint must not be partial"

    counts_row = by_key.get(("counts.inventory_count", "uq_inventory_count_posted_txn"))
    assert counts_row is not None and counts_row["is_unique"] is True
    assert counts_row["constraint_name"] is None


@dataclass
class _ConsignmentTargets:
    vendor_id: uuid.UUID
    agreement_id: uuid.UUID


async def _ensure_consignment_targets(conn: Any, tenant_id: uuid.UUID) -> _ConsignmentTargets:
    vendor_id = uuid.uuid4()
    agreement_id = uuid.uuid4()
    await conn.execute(
        "INSERT INTO procurement.vendor (id, tenant_id, vendor_number, name) VALUES ($1, $2, $3, $4)",
        vendor_id,
        tenant_id,
        f"P2-V-{vendor_id.hex[:12]}",
        f"Posted-link test vendor {vendor_id.hex[:8]}",
    )
    await conn.execute(
        "INSERT INTO consigned.consignment_agreement "
        "(id, tenant_id, agreement_number, vendor_id, start_date) "
        "VALUES ($1, $2, $3, $4, DATE '2026-01-01')",
        agreement_id,
        tenant_id,
        f"P2-A-{agreement_id.hex[:12]}",
        vendor_id,
    )
    return _ConsignmentTargets(vendor_id=vendor_id, agreement_id=agreement_id)


async def _insert_posted_doc(
    conn: Any,
    key: str,
    tenant_id: uuid.UUID,
    posted_transaction_id: uuid.UUID | None,
    targets: _ConsignmentTargets,
) -> None:
    row_id = uuid.uuid4()
    if key == "cogs_adjustment":
        await conn.execute(
            "INSERT INTO costing.cogs_adjustment "
            "(id, tenant_id, adjustment_type, status, reason, posted_transaction_id) "
            "VALUES ($1, $2, 'RECALC', 'DRAFT', $3, $4)",
            row_id,
            tenant_id,
            f"posted-link test {row_id.hex[:8]}",
            posted_transaction_id,
        )
    elif key == "landed_cost":
        await conn.execute(
            "INSERT INTO costing.landed_cost "
            "(id, tenant_id, transaction_date, allocation_basis, currency_code, posted_transaction_id) "
            "VALUES ($1, $2, DATE '2026-12-01', 'QUANTITY', 'USD', $3)",
            row_id,
            tenant_id,
            posted_transaction_id,
        )
    elif key == "cost_revaluation":
        await conn.execute(
            "INSERT INTO costing.cost_revaluation "
            "(id, tenant_id, revaluation_type, reason, posted_transaction_id) "
            "VALUES ($1, $2, 'STANDARD_CHANGE', $3, $4)",
            row_id,
            tenant_id,
            f"posted-link test {row_id.hex[:8]}",
            posted_transaction_id,
        )
    elif key == "consignment_ownership_transfer":
        await conn.execute(
            "INSERT INTO consigned.consignment_ownership_transfer "
            "(id, tenant_id, document_number, consignment_agreement_id, vendor_id, "
            " transfer_type, transaction_date, posted_transaction_id) "
            "VALUES ($1, $2, $3, $4, $5, 'ADJUST', DATE '2026-12-01', $6)",
            row_id,
            tenant_id,
            f"P2-T-{row_id.hex[:12]}",
            targets.agreement_id,
            targets.vendor_id,
            posted_transaction_id,
        )
    elif key == "inventory_transfer":
        await conn.execute(
            f"INSERT INTO inventory_ledger.{key} "
            "(id, tenant_id, from_location_id, to_location_id, posted_transaction_id) "
            "VALUES ($1, $2, $3, $4, $5)",
            row_id,
            tenant_id,
            uuid.uuid4(),
            uuid.uuid4(),
            posted_transaction_id,
        )
    elif key in {"inventory_adjustment", "inventory_worksheet", "inventory_distribution"}:
        await conn.execute(
            f"INSERT INTO inventory_ledger.{key} (id, tenant_id, posted_transaction_id) "
            "VALUES ($1, $2, $3)",
            row_id,
            tenant_id,
            posted_transaction_id,
        )
    else:  # pragma: no cover - programming error in the test
        raise AssertionError(f"unknown document key {key!r}")


async def _assert_multiple_unposted_allowed(
    conn: Any, tenant_id: uuid.UUID, targets: _ConsignmentTargets
) -> None:
    for key in DOC_KEYS:
        await _insert_posted_doc(conn, key, tenant_id, None, targets)
        await _insert_posted_doc(conn, key, tenant_id, None, targets)


async def _assert_duplicate_non_null_rejected(
    conn: Any, tenant_id: uuid.UUID, targets: _ConsignmentTargets
) -> None:
    import asyncpg

    for key in DOC_KEYS:
        posted_transaction_id = uuid.uuid4()
        await _insert_posted_doc(conn, key, tenant_id, posted_transaction_id, targets)
        with pytest.raises(asyncpg.UniqueViolationError):
            await _insert_posted_doc(conn, key, tenant_id, posted_transaction_id, targets)


# --------------------------------------------------------------------------- DB integration tests


@pytest.mark.integration
async def test_fresh_0032_to_head_upgrade_catalog_fks_and_behavior() -> None:
    import asyncpg

    db_name, url = await _create_temp_db()
    conn = None
    try:
        # Fresh path from current metadata: 0032 already compiles the partial indexes, then 0033
        # must be an idempotent no-op that keeps the head state.
        upgrade_prior = _run_alembic(url, "upgrade", PRIOR_REVISION)
        assert upgrade_prior.returncode == 0, upgrade_prior.stdout + upgrade_prior.stderr

        conn = await asyncpg.connect(url)
        assert await conn.fetchval("select version_num from public.alembic_version") == PRIOR_REVISION
        await _assert_legacy_free_head_shape(conn)

        upgrade_head = _run_alembic(url, "upgrade", HEAD_REVISION)
        assert upgrade_head.returncode == 0, upgrade_head.stdout + upgrade_head.stderr
        await _assert_head_catalog(conn)
        await _assert_fk_preservation(conn)

        targets = await _ensure_consignment_targets(conn, SYSTEM_TENANT_ID)
        await _assert_multiple_unposted_allowed(conn, SYSTEM_TENANT_ID, targets)
        await _assert_duplicate_non_null_rejected(conn, SYSTEM_TENANT_ID, targets)
    finally:
        if conn is not None:
            await conn.close()
        try:
            await _drop_temp_db(db_name)
        except Exception:  # pragma: no cover - defensive cleanup
            pass


async def _assert_legacy_free_head_shape(conn: Any) -> None:
    """At 0032 on a fresh build, current metadata already yields the 0033 target index shape."""
    ib = _baseline_tool()
    constraints = await ib.fetch_constraints(conn)
    present = {(c["relation"], c["name"], c["type"]) for c in constraints}
    for schema, table, _index, old in POSTED_LINKS:
        if old is not None:
            assert (f"{schema}.{table}", old, "u") not in present

    rows = await _fetch_posted_link_indexes(conn)
    got = {(row["relation"], row["name"]): row for row in rows if row["relation"] != "counts.inventory_count"}
    expected = {(f"{schema}.{table}", index) for schema, table, index, _old in LIVE_POSTED_LINKS}
    assert set(got) == expected
    for row in got.values():
        assert row["is_unique"] is True and row["is_valid"] is True
        assert row["constraint_name"] is None
        assert list(row["columns"]) == ["tenant_id", "posted_transaction_id"]
        assert _normalise_predicate(row["predicate"]) == "posted_transaction_id IS NOT NULL"


@pytest.mark.integration
async def test_dirty_0032_upgrade_preflight_downgrade_and_reupgrade() -> None:
    import asyncpg

    db_name, url = await _create_temp_db()
    conn = None
    try:
        upgrade_prior = _run_alembic(url, "upgrade", PRIOR_REVISION)
        assert upgrade_prior.returncode == 0, upgrade_prior.stdout + upgrade_prior.stderr

        conn = await asyncpg.connect(url)
        await _simulate_legacy_0032_catalog(conn)
        await _assert_legacy_catalog(conn)

        ib = _baseline_tool()
        legacy_constraints = await ib.fetch_constraints(conn)
        legacy_indexes = await ib.fetch_indexes(conn)
        legacy_others = _unrelated_catalog_signature(legacy_constraints, legacy_indexes)
        await _assert_fk_preservation(conn)

        # Duplicate non-null links can exist only in the five previously unguarded ledger docs.
        for key in LEDGER_DOC_KEYS:
            posted_transaction_id = uuid.uuid4()
            await _insert_ledger_link(conn, key, posted_transaction_id)
            await _insert_ledger_link(conn, key, posted_transaction_id)

        failed = _run_alembic(url, "upgrade", HEAD_REVISION)
        output = failed.stdout + failed.stderr
        assert failed.returncode != 0, "upgrade must fail on duplicate non-null posted links"
        assert "Posted-link preflight failed" in output, output
        assert "no DDL was executed" in output, output
        for key in LEDGER_DOC_KEYS:
            assert f"inventory_ledger.{key}" in output, output
            assert f"inventory_ledger.{key}: 1 duplicate link(s)" in output, output
        assert "has 2 rows" in output, output

        # Preflight ran before DDL: no index was created, old constraints remain, still at 0032.
        assert await conn.fetchval("select version_num from public.alembic_version") == PRIOR_REVISION
        await _assert_legacy_catalog(conn)
        assert _unrelated_catalog_signature(
            await ib.fetch_constraints(conn), await ib.fetch_indexes(conn)
        ) == legacy_others

        # Resolve the duplicate links without deleting any document permanently; re-run succeeds.
        for key in LEDGER_DOC_KEYS:
            await conn.execute(f"DELETE FROM inventory_ledger.{key} WHERE posted_transaction_id IS NOT NULL")
        upgrade_head = _run_alembic(url, "upgrade", HEAD_REVISION)
        assert upgrade_head.returncode == 0, upgrade_head.stdout + upgrade_head.stderr
        await _assert_head_catalog(conn)
        await _assert_fk_preservation(conn)
        assert _unrelated_catalog_signature(
            await ib.fetch_constraints(conn), await ib.fetch_indexes(conn)
        ) == legacy_others

        targets = await _ensure_consignment_targets(conn, SYSTEM_TENANT_ID)
        await _assert_multiple_unposted_allowed(conn, SYSTEM_TENANT_ID, targets)
        await _assert_duplicate_non_null_rejected(conn, SYSTEM_TENANT_ID, targets)

        # Rollback caveat: two unposted rows now exist in the four header tables, so restoring
        # NULLS NOT DISTINCT cannot succeed. The guarded downgrade fails before any DDL.
        failed_downgrade = _run_alembic(url, "downgrade", PRIOR_REVISION)
        downgrade_output = failed_downgrade.stdout + failed_downgrade.stderr
        assert failed_downgrade.returncode != 0
        assert "Posted-link downgrade preflight failed" in downgrade_output, downgrade_output
        assert "No DDL was executed" in downgrade_output, downgrade_output
        assert "costing.cogs_adjustment" in downgrade_output, downgrade_output
        assert await conn.fetchval("select version_num from public.alembic_version") == HEAD_REVISION
        await _assert_head_catalog(conn)

        # Reconcile to at most one unposted header row per tenant, then the downgrade works.
        for key in (
            "cogs_adjustment",
            "landed_cost",
            "cost_revaluation",
            "consignment_ownership_transfer",
        ):
            schema = "consigned" if key == "consignment_ownership_transfer" else "costing"
            await conn.execute(
                f"DELETE FROM {schema}.{key} WHERE posted_transaction_id IS NULL AND id <> ("
                f"SELECT id FROM {schema}.{key} WHERE posted_transaction_id IS NULL ORDER BY id LIMIT 1)"
            )
        downgrade = _run_alembic(url, "downgrade", PRIOR_REVISION)
        assert downgrade.returncode == 0, downgrade.stdout + downgrade.stderr
        assert await conn.fetchval("select version_num from public.alembic_version") == PRIOR_REVISION
        await _assert_legacy_catalog(conn)
        await _assert_fk_preservation(conn)
        assert _unrelated_catalog_signature(
            await ib.fetch_constraints(conn), await ib.fetch_indexes(conn)
        ) == legacy_others

        reupgrade = _run_alembic(url, "upgrade", HEAD_REVISION)
        assert reupgrade.returncode == 0, reupgrade.stdout + reupgrade.stderr
        await _assert_head_catalog(conn)
        await _assert_fk_preservation(conn)
    finally:
        if conn is not None:
            await conn.close()
        try:
            await _drop_temp_db(db_name)
        except Exception:  # pragma: no cover - defensive cleanup
            pass


async def _insert_ledger_link(conn: Any, key: str, posted_transaction_id: uuid.UUID) -> None:
    row_id = uuid.uuid4()
    if key == "inventory_transfer":
        await conn.execute(
            f"INSERT INTO inventory_ledger.{key} "
            "(id, tenant_id, from_location_id, to_location_id, posted_transaction_id) "
            "VALUES ($1, $2, $3, $4, $5)",
            row_id,
            SYSTEM_TENANT_ID,
            uuid.uuid4(),
            uuid.uuid4(),
            posted_transaction_id,
        )
    else:
        await conn.execute(
            f"INSERT INTO inventory_ledger.{key} (id, tenant_id, posted_transaction_id) "
            "VALUES ($1, $2, $3)",
            row_id,
            SYSTEM_TENANT_ID,
            posted_transaction_id,
        )
