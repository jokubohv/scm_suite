"""Phase 2 exit-gate tests: installed oracle, metadata reconciliation, C-01/C-02a/C-14/C-16 fixtures.

Runs against a disposable, freshly upgraded PostgreSQL database (``TEST_DATABASE_URL`` / ``DATABASE_URL``);
skips gracefully when Postgres is unavailable. No production data is touched.
"""

from __future__ import annotations

import importlib.util
import json
import pkgutil
import sys
from datetime import UTC, date, datetime
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from sqlalchemy import MetaData, PrimaryKeyConstraint, UniqueConstraint

from app.tests.utils.phase2_fixtures import (
    create_temp_db,
    drop_temp_db,
    insert_detail,
    insert_line,
    insert_transaction,
    run_alembic,
    seed_core,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
ORACLE_SNAPSHOT = REPO_ROOT / "inventory-data-model" / "phase2" / "expected-head-catalog.json"
MODEL_JSON = REPO_ROOT / "inventory-data-model" / "inventory-data-model.json"
MIGRATION_0035 = REPO_ROOT / "app" / "migrations" / "versions" / "0035_fields_fks_identity.py"
HEAD_REVISION = "0051_receiving_requirements"
REVISION_0039 = "0039_serial_projection_writers"
PARTITION_PARENTS = (
    "costing.cost_ledger_entry",
    "costing.cost_layer_consumption",
    "traceability.serial_number_history",
    "platform.audit_event",
    "platform.outbox_event",
    "replenishment.demand_history",
)
DEFAULT_PARTITION_NAMES = {
    "costing.cost_ledger_entry": "cost_ledger_entry_default",
    "costing.cost_layer_consumption": "cost_layer_consumption_default",
    "traceability.serial_number_history": "serial_number_history_default",
    "platform.audit_event": "audit_event_default",
    "platform.outbox_event": "outbox_event_default",
    "replenishment.demand_history": "demand_history_default",
}

#: Explicit indexes created only in migration DDL (not declared in metadata): platform + pricing
#: migrations 0002/0006. Everything else explicit in the catalog must come from metadata.
MIGRATION_ONLY_INDEXES: frozenset[tuple[str, str]] = frozenset(
    {
        ("platform.app_user", "ix_app_user_membership_status"),
        ("platform.app_user", "ix_app_user_status"),
        ("platform.tenant_invitation", "uq_tenant_invitation_pending_email"),
        ("pricing.coupon", "ix_coupon_window"),
        ("pricing.customer_group", "ix_customer_group_active"),
        ("pricing.customer_group_member", "ix_customer_group_member_ref"),
        ("pricing.item_collection", "ix_item_collection_active"),
        ("pricing.item_collection_member", "ix_item_collection_member_item"),
        ("pricing.item_group", "ix_item_group_active"),
        ("pricing.item_group_member", "ix_item_group_member_item"),
        ("pricing.item_price", "ix_item_price_effective"),
        ("pricing.item_price", "ix_item_price_lookup"),
        ("pricing.price_level", "ix_price_level_active"),
        ("pricing.price_level", "ix_price_level_currency"),
        ("pricing.price_level", "uq_price_level_default"),
        ("pricing.price_rule", "ix_price_rule_active_priority"),
        ("pricing.price_rule", "ix_price_rule_dates"),
        ("pricing.price_rule_criteria", "ix_price_rule_criteria_rule"),
        ("pricing.price_rule_criteria", "ix_price_rule_criteria_value"),
        ("pricing.price_schedule", "ix_price_schedule_active"),
        ("pricing.price_schedule_break", "ix_price_schedule_break_schedule"),
        ("pricing.price_update", "ix_price_update_range"),
        ("pricing.price_update", "ix_price_update_status"),
        ("pricing.price_update", "ix_price_update_target"),
        ("pricing.price_update_detail", "ix_price_update_detail_item"),
        ("pricing.price_update_detail", "ix_price_update_detail_update"),
        ("pricing.price_update_detail", "uq_price_update_detail_target"),
        ("pricing.pricing_group", "ix_pricing_group_customer"),
    }
)

#: The 44 migration-only local FKs outside metadata: the model's 43 (six core schemas) + the
#: manufacturing routing FK created by 0020 (outside the 86-table core model).
MIGRATION_ONLY_EXTRA_FK = (
    "manufacturing.assembly_item",
    ("tenant_id", "default_routing_id"),
    "manufacturing.routing",
    ("tenant_id", "id"),
)

#: C-01: header totals must equal the sum of their lines (0 = pass; a header with no lines must be 0/0).
C01_SQL = """
SELECT count(*)
  FROM inventory_ledger.inventory_transaction t
  LEFT JOIN (
      SELECT inventory_transaction_id, sum(qty_base) AS qty, sum(value_base) AS value
        FROM inventory_ledger.inventory_transaction_line
       GROUP BY inventory_transaction_id
  ) l ON l.inventory_transaction_id = t.id
 WHERE t.total_qty_base <> COALESCE(l.qty, 0)
    OR t.total_value_base <> COALESCE(l.value, 0)
"""

#: C-02a: every physical (qty_base <> 0) line needs details and SUM(detail.qty_base) = line.qty_base.
#: Value-only lines (qty_base = 0) are excluded; no value comparison is made here.
C02A_SQL = """
SELECT count(*)
  FROM inventory_ledger.inventory_transaction_line l
  LEFT JOIN (
      SELECT inventory_transaction_line_id, sum(qty_base) AS qty, count(*) AS n
        FROM inventory_ledger.inventory_transaction_detail
       GROUP BY inventory_transaction_line_id
  ) d ON d.inventory_transaction_line_id = l.id
 WHERE l.qty_base <> 0
   AND (d.n IS NULL OR d.qty <> l.qty_base)
"""


def _load_module(path: Path, name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _metadata_union() -> MetaData:
    """Union of every module's SQLAlchemy metadata (301 tables), same view the migrations compile."""
    import app.modules as modules
    from app.core.models.platform import metadata as platform_metadata

    metadata = MetaData()
    for table in platform_metadata.tables.values():
        table.to_metadata(metadata)
    for module_info in pkgutil.iter_modules(modules.__path__):
        try:
            module = importlib.import_module(f"app.modules.{module_info.name}.tables")
        except ModuleNotFoundError:
            continue
        source = getattr(module, "metadata", None)
        if isinstance(source, MetaData):
            for table in source.tables.values():
                if table.key not in metadata.tables:
                    table.to_metadata(metadata)
    return metadata


def _expected_migration_only_fks() -> set[tuple[str, tuple[str, ...], str, tuple[str, ...]]]:
    model = json.loads(MODEL_JSON.read_text(encoding="utf-8"))
    expected = {
        (
            row["child_table"],
            tuple(row["child_columns"]),
            row["target_table"],
            tuple(row["target_columns"]),
        )
        for row in model["foreign_key_appendix"]["migration_only_fks"]
    }
    expected.add(MIGRATION_ONLY_EXTRA_FK)
    return expected


# --------------------------------------------------------------------------- oracle / metadata tests


@pytest.mark.integration
async def test_installed_oracle_and_metadata_reconciliation_on_fresh_head() -> None:
    import asyncpg

    oracle = _load_module(REPO_ROOT / "tools" / "phase2_oracle.py", "phase2_oracle_under_test")
    db_name, url = await create_temp_db("inv_p2_oracle")
    conn = None
    try:
        up = run_alembic(url, "upgrade", "head")
        assert up.returncode == 0, up.stdout + up.stderr
        conn = await asyncpg.connect(url)
        assert await conn.fetchval("select version_num from public.alembic_version") == HEAD_REVISION

        # 1. Frozen installed oracle: tables/columns, FKs, unique/PK, checks, indexes, fixed-window
        #    month partitions and DEFAULT partitions must equal expected-head-catalog.json exactly.
        catalog = await oracle.build_catalog(conn)
        expected = json.loads(ORACLE_SNAPSHOT.read_text(encoding="utf-8"))
        diffs = oracle.diff_catalog(expected, catalog)
        assert diffs == [], "\n".join(diffs[:40])
        assert len(catalog["tables"]) == 301
        assert len(catalog["fks"]) == 903
        assert len(catalog["fixed_month_partitions"]) == 72  # 48 costing + 24 demand_history
        assert len(catalog["anchored_month_partitions"]) == 14  # 6 serial + 4 audit + 4 outbox
        assert len(catalog["default_partitions"]) == 6

        # 2. Metadata reconciliation: every metadata table/column is installed, and the only
        #    installed FKs beyond metadata are the expected 44 migration-only ones.
        metadata = _metadata_union()
        assert len(metadata.tables) == 301
        installed_tables = {row["name"]: row["columns"] for row in catalog["tables"]}
        assert set(metadata.tables) == set(installed_tables)
        for table in metadata.tables.values():
            assert sorted(col.name for col in table.columns) == sorted(installed_tables[table.fullname]), table.fullname

        md_fk_semantics: set[tuple[str, tuple[str, ...], str, tuple[str, ...]]] = set()
        for table in metadata.tables.values():
            for fk in table.foreign_key_constraints:
                elements = list(fk.elements)
                target = ".".join(elements[0].target_fullname.split(".")[:2])
                target_columns = tuple(e.target_fullname.rsplit(".", 1)[-1] for e in elements)
                md_fk_semantics.add((table.fullname, tuple(col.name for col in fk.columns), target, target_columns))
        installed_fk_semantics = {
            (row["child"], tuple(row["columns"]), row["target"], tuple(row["target_columns"]))
            for row in catalog["fks"]
        }
        assert md_fk_semantics <= installed_fk_semantics, sorted(md_fk_semantics - installed_fk_semantics)
        assert installed_fk_semantics - md_fk_semantics == _expected_migration_only_fks()
        assert len(md_fk_semantics) == 859  # 842 at 0050 plus 17 receiving FKs
        assert len(installed_fk_semantics) == 903  # 859 + 44 migration-only

        # 3. Unique/PK semantics on metadata tables match installed constraint-backed unique/PK indexes.
        md_uqpk = {
            (table.fullname, tuple(col.name for col in constraint.columns))
            for table in metadata.tables.values()
            for constraint in table.constraints
            if isinstance(constraint, UniqueConstraint | PrimaryKeyConstraint)
        }
        installed_uqpk = {
            (row["table"], tuple(row["columns"]))
            for row in catalog["unique_constraints"]
            if row["table"] in metadata.tables
        }
        assert md_uqpk == installed_uqpk
        # 828 at 0042 + revenue_transaction pk + uq(tenant, transaction_number, line_number) at 0044
        # - uq_approval_request_document at 0045 (replaced by partial unique index, not a constraint)
        # + 2 PK, 2 tenant/ID and 2 scope constraints at 0048
        # + 4 PK, 4 tenant/ID and 4 supplier business keys at 0049
        # + 1 PK, 1 tenant/ID and 1 tenant/shipment key at 0050
        # + 5 PKs, 5 tenant/ID and 5 business keys at 0051
        assert len(md_uqpk) == 865

        # 4. Explicit indexes: all metadata indexes installed; extras are the known 28 migration-only ones.
        md_indexes = {
            (table.fullname, index.name, bool(index.unique))
            for table in metadata.tables.values()
            for index in table.indexes
        }
        installed_explicit = {
            (row["table"], row["name"], row["is_unique"])
            for row in catalog["indexes"]
            if row["constraint_name"] is None and row["table"] in metadata.tables
        }
        assert md_indexes <= installed_explicit, sorted(md_indexes - installed_explicit)
        extra_indexes = {(table, name) for table, name, _unique in installed_explicit - md_indexes}
        assert extra_indexes == set(MIGRATION_ONLY_INDEXES)
        assert len(extra_indexes) == 28

        # 5. The new 0035 checks exist in BOTH metadata and the installed catalog.
        migration_0035 = _load_module(MIGRATION_0035, "migration_0035_for_oracle")
        installed_checks = {(row["table"], row["name"]) for row in catalog["check_constraints"]}
        for relation, name, _expression in migration_0035.NEW_CHECKS:
            assert (relation, name) in installed_checks, (relation, name)
            table = metadata.tables[relation]
            assert any(getattr(c, "name", None) == name for c in table.constraints), (relation, name)
        assert ("counts.inventory_count_line", "ck_inventory_count_line_ck_inventory_count_line_snapshot") in installed_checks

        # 5c. The 0038 import identity checks exist in BOTH metadata and the installed catalog.
        migration_0038 = _load_module(
            REPO_ROOT / "app" / "migrations" / "versions" / "0038_import_batch_links.py",
            "migration_0038_for_oracle",
        )
        for relation, name, _expression in migration_0038.NEW_CHECKS:
            assert (relation, name) in installed_checks, (relation, name)
            table = metadata.tables[relation]
            assert any(getattr(c, "name", None) == name for c in table.constraints), (relation, name)
        import_fks = {name for _child, name, _column, _target in migration_0038.NEW_FKS}
        installed_fk_names = {row["name"] for row in catalog["fks"]}
        assert import_fks <= installed_fk_names, import_fks - installed_fk_names

        # 5e. 0039 replaced the serial projection trigger functions (M-18/C-08): the same 0013
        #     triggers are installed and their bodies carry bins / IN_TRANSIT / allocation guards.
        migration_0039 = _load_module(
            REPO_ROOT / "app" / "migrations" / "versions" / "0039_serial_projection_writers.py",
            "migration_0039_for_oracle",
        )
        assert migration_0039.revision == REVISION_0039
        trigger_names = {
            row["tgname"]
            for row in await conn.fetch(
                "SELECT tgname FROM pg_trigger WHERE tgname IN "
                "('trg_numbered_detail_sync','trg_numbered_allocation_sync','trg_numbered_allocation_release')"
            )
        }
        assert trigger_names == {
            "trg_numbered_detail_sync", "trg_numbered_allocation_sync", "trg_numbered_allocation_release"
        }
        function_sources = {
            row["proname"]: row["prosrc"]
            for row in await conn.fetch(
                "SELECT p.proname, p.prosrc FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace "
                "WHERE n.nspname = 'traceability' AND p.proname IN "
                "('sync_serial_from_ledger','sync_serial_from_commitment','release_serial_from_commitment')"
            )
        }
        ledger_source = function_sources["sync_serial_from_ledger"]
        assert "current_bin_id" in ledger_source and "from_bin_id" in ledger_source and "to_bin_id" in ledger_source
        assert "'IN_TRANSIT'" in ledger_source and "'SCRAPPED'" in ledger_source
        commit_source = function_sources["sync_serial_from_commitment"]
        assert "to_bin_id" in commit_source and "'COMMITTED'" in commit_source
        release_source = function_sources["release_serial_from_commitment"]
        assert "identity.state = 'COMMITTED'" in release_source and "to_bin_id" in release_source
        # No catalog drift: 0039 only replaces trigger functions (counts above stay exact).
        assert len(catalog["tables"]) == 301 and len(catalog["fks"]) == 903
        # RLS gap fix: the 0037 stage-link table now carries the ledger tenant policies.
        stage_policies = await conn.fetch(
            "SELECT policyname FROM pg_policies WHERE schemaname = 'inventory_ledger' "
            "AND tablename = 'transfer_order_stage_link' ORDER BY policyname"
        )
        assert sorted(row["policyname"] for row in stage_policies) == ["system_tenant_read", "tenant_isolation"]

        # 5b. The new 0037 checks (D-02/D-04/G-14/M-16) exist in BOTH metadata and the installed catalog.
        migration_0037 = _load_module(
            REPO_ROOT / "app" / "migrations" / "versions" / "0037_transfer_stage_links.py",
            "migration_0037_for_oracle",
        )
        for relation, name, _expression in migration_0037.NEW_CHECKS:
            assert (relation, name) in installed_checks, (relation, name)
            table = metadata.tables[relation]
            assert any(getattr(c, "name", None) == name for c in table.constraints), (relation, name)
        for name in (
            "ck_transfer_order_stage_link_ck_to_stage_role",
            "ck_transfer_order_stage_link_ck_to_stage_qty",
        ):
            assert ("inventory_ledger.transfer_order_stage_link", name) in installed_checks, name
        # D-08: the installed and metadata costing_method CHECK both allow the 7 methods incl. LOT.
        installed_check_defs = {(row["table"], row["name"]): row["definition"] for row in catalog["check_constraints"]}
        lot_check = installed_check_defs[("item_master.item_inventory", "ck_item_inventory_item_inventory_costing_method")]
        assert "'LOT'" in lot_check, lot_check
        item_inventory = metadata.tables["item_master.item_inventory"]
        assert any(
            getattr(c, "name", None) == "ck_item_inventory_item_inventory_costing_method"
            and "LOT" in str(c.sqltext)
            for c in item_inventory.constraints
        )
        # M-14: the stage-link table and its provenance columns are installed from metadata.
        stage = metadata.tables["inventory_ledger.transfer_order_stage_link"]
        assert "transfer_order_stage_link" in stage.fullname
        assert {"role", "qty", "inventory_transaction_id", "source_doc_id"} <= set(stage.c.keys())

        # 6. C-16 partition bounds (P4-4a): 6 parents, 92 minimum partitions
        #    (48 costing + 24 demand_history fixed months, 6 serial + 4 audit + 4 outbox anchored
        #    months, 6 DEFAULT).
        partitions = [
            dict(row)
            for row in await conn.fetch(
                """
                SELECT pn.nspname || '.' || p.relname AS parent, c.relname AS name,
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
        ]
        assert len(partitions) == 92
        by_parent: dict[str, list[dict[str, Any]]] = {parent: [] for parent in PARTITION_PARENTS}
        for row in partitions:
            by_parent[row["parent"]].append(row)
        for parent in PARTITION_PARENTS:
            defaults = [row for row in by_parent[parent] if row["bound"] == "DEFAULT"]
            assert [row["name"] for row in defaults] == [DEFAULT_PARTITION_NAMES[parent]]
        for parent in ("costing.cost_ledger_entry", "costing.cost_layer_consumption"):
            months = [row for row in by_parent[parent] if row["bound"] != "DEFAULT"]
            assert len(months) == 24, parent
        demand_months = [row for row in by_parent["replenishment.demand_history"] if row["bound"] != "DEFAULT"]
        assert len(demand_months) == 24
        assert min(row["name"] for row in demand_months) == "demand_history_202601"
        assert max(row["name"] for row in demand_months) == "demand_history_202712"
        for parent, expected_count in (("platform.audit_event", 4), ("platform.outbox_event", 4)):
            months = [row for row in by_parent[parent] if row["bound"] != "DEFAULT"]
            assert len(months) == expected_count, parent
        serial = sorted(
            (row for row in by_parent["traceability.serial_number_history"] if row["bound"] != "DEFAULT"),
            key=lambda row: row["name"],
        )
        assert len(serial) == 6
        anchor = (int(serial[0]["name"][-6:-2]), int(serial[0]["name"][-2:]))
        year, month = anchor
        for row in serial:
            start = date(year, month, 1)
            ny, nm = (year + 1, 1) if month == 12 else (year, month + 1)
            end = date(ny, nm, 1)
            expected_bound = (
                f"FOR VALUES FROM ('{start.isoformat()} 00:00:00+00') "
                f"TO ('{end.isoformat()} 00:00:00+00')"
            )
            assert row["name"] == f"serial_number_history_{year:04d}{month:02d}"
            assert row["bound"] == expected_bound
            year, month = ny, nm
    finally:
        if conn is not None:
            await conn.close()
        try:
            await drop_temp_db(db_name)
        except Exception:  # pragma: no cover - defensive cleanup
            pass


# --------------------------------------------------------------------------- C-01/C-02a/C-14 fixture gates


@pytest.mark.integration
async def test_c01_c02a_c14_c16_gates_on_minimal_fixture() -> None:
    import asyncpg

    migration_0035 = _load_module(MIGRATION_0035, "migration_0035_for_gates")
    db_name, url = await create_temp_db("inv_p2_gates")
    conn = None
    try:
        up = run_alembic(url, "upgrade", "head")
        assert up.returncode == 0, up.stdout + up.stderr
        conn = await asyncpg.connect(url)
        core = await seed_core(conn)

        # Fixture: txn1 = one physical line with matching detail; txn2 = physical line + matching
        # detail plus a value-only (T-24 style REVALUATION) zero-qty line that needs no detail.
        txn1 = await insert_transaction(
            conn, ledger_sequence=9101, total_qty_base=5, total_value_base=50, transaction_date=date(2028, 2, 15)
        )
        line1 = await insert_line(
            conn, core, txn1, line_number=1, qty_base=5, value_base=50, movement_type="RECEIPT"
        )
        await insert_detail(conn, core, transaction_id=txn1, line_id=line1, qty_base=5, value_base=50)

        txn2 = await insert_transaction(
            conn, ledger_sequence=9102, total_qty_base=3, total_value_base=100, transaction_date=date(2028, 2, 15)
        )
        line2 = await insert_line(
            conn, core, txn2, line_number=1, qty_base=3, value_base=30, movement_type="ADJUSTMENT"
        )
        await insert_detail(conn, core, transaction_id=txn2, line_id=line2, qty_base=3, value_base=30)
        await insert_line(
            conn, core, txn2, line_number=2, qty_base=0, value_base=70, movement_type="REVALUATION"
        )

        # --- C-01: header totals = sum(lines); pass on fixture, detect a tampered header ----------
        assert await conn.fetchval(C01_SQL) == 0
        # Header rows are append-only, so the negative case is a new header with totals but no lines.
        await insert_transaction(conn, ledger_sequence=9103, total_qty_base=1, total_value_base=1)
        assert await conn.fetchval(C01_SQL) == 1

        # --- C-02a: physical lines need details summing to qty_base; pass on fixture --------------
        assert await conn.fetchval(C02A_SQL) == 0
        # Insert a physical line without any detail: C-02a must flag it (value-only lines are ignored).
        await insert_line(
            conn, core, txn1, line_number=2, qty_base=7, value_base=70, movement_type="ADJUSTMENT"
        )
        assert await conn.fetchval(C02A_SQL) == 1

        # --- C-14: zero orphan rows for every new C-14/systematic FK on the fixture --------------
        orphan_problems: list[str] = []
        for child, name, column, target in migration_0035.NEW_FKS:
            count = await conn.fetchval(
                f"SELECT count(*) FROM {child} c WHERE c.{column} IS NOT NULL AND NOT EXISTS ("
                f"SELECT 1 FROM {target} t WHERE t.tenant_id = c.tenant_id AND t.id = c.{column})"
            )
            if count:
                orphan_problems.append(f"{child}.{column} -> {target} ({name}): {count}")
        assert orphan_problems == [], orphan_problems
        assert len(migration_0035.NEW_FKS) == 33

        # --- C-16: bounds coverage (6 parents, 92 minimum partitions: 86 month + 6 defaults) -----
        partition_rows = await conn.fetch(
            """
            SELECT pn.nspname || '.' || p.relname AS parent, c.relname AS name,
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
        assert len(partition_rows) == 92
        assert sum(1 for row in partition_rows if row["bound"] == "DEFAULT") == 6
        cost_months = [
            row for row in partition_rows if row["parent"] == "costing.cost_ledger_entry" and row["bound"] != "DEFAULT"
        ]
        assert len(cost_months) == 24
        assert min(row["name"] for row in cost_months) == "cost_ledger_entry_202601"
        assert max(row["name"] for row in cost_months) == "cost_ledger_entry_202712"
        serial_months = sorted(
            (
                row
                for row in partition_rows
                if row["parent"] == "traceability.serial_number_history" and row["bound"] != "DEFAULT"
            ),
            key=lambda row: row["name"],
        )
        assert len(serial_months) == 6
        # Serial window is contiguous and anchored at migration month (2026-12 for this run).
        anchor = (int(serial_months[0]["name"][-6:-2]), int(serial_months[0]["name"][-2:]))
        assert anchor == (datetime.now(UTC).year, datetime.now(UTC).month)
        demand_months = [
            row
            for row in partition_rows
            if row["parent"] == "replenishment.demand_history" and row["bound"] != "DEFAULT"
        ]
        assert len(demand_months) == 24
        for parent, expected_count in (("platform.audit_event", 4), ("platform.outbox_event", 4)):
            assert sum(
                1 for row in partition_rows if row["parent"] == parent and row["bound"] != "DEFAULT"
            ) == expected_count
    finally:
        if conn is not None:
            await conn.close()
        try:
            await drop_temp_db(db_name)
        except Exception:  # pragma: no cover - defensive cleanup
            pass
