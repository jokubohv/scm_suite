"""Tests for migration 0044 — D-13 reporting completeness (revenue source/views + scoped dimensions).

Covers:
* static registration (revision/down_revision, chain guard 44 revisions, manifest/parallel-plan/
  DATA-MODEL M28 row), the frozen 0029 historical 21-view snapshot vs the current 23 read models,
  and the reporting-owned ``revenue_transaction`` metadata;
* a fresh rebuild: 0029 creates the historical 21 views, 0030 verifies 21 views / 5 materialised,
  then 0044 creates the revenue table + V-22/V-23 and replaces the 5 changed views -> 23 views
  (18 plain + 5 materialised), security_invoker on the plain views, RLS policies, unique indexes,
  concurrent refresh of the unchanged 5-view materialised set and the revenue table guards;
* a populated 0043 -> 0044 upgrade: existing COGS/procurement/manufacturing/serial rows gain the
  new location/class dimensions and the recreated materialised views are populated immediately;
* downgrade: preflight refuses before any DDL when ``reporting.revenue_transaction`` holds rows,
  and once empty restores the 0043 definitions/indexes/21-view count and drops V-22/V-23 + the
  revenue table; re-upgrading returns to 0044.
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
MIGRATION_PATH = REPO_ROOT / "app" / "migrations" / "versions" / "0044_reporting_completeness.py"
HEAD_REVISION = "0044_reporting_completeness"
PRIOR_REVISION = "0043_partition_defaults"
FINAL_HEAD = "0051_receiving_requirements"
HISTORICAL_VIEWS_JSON = "reporting_views_0029"
NEW_VIEW_COLUMNS = {
    "v_inventory_turnover_inputs": {
        "location_id", "location_code", "class_ref", "department_ref", "subsidiary_ref",
    },
    "v_inventory_profitability_inputs": {
        "location_id", "location_code", "class_ref", "department_ref", "subsidiary_ref",
        "period_end", "gross_margin", "category_id",
    },
    "v_purchase_history": {"location_id", "location_code"},
    "v_manufacturing_workbench": {"location_id", "location_code"},
    "v_serial_history": {
        "location_id", "location_code", "class_ref", "department_ref", "subsidiary_ref",
    },
    "v_revenue": {
        "tenant_id", "item_id", "item_number", "item_name", "location_id", "location_code",
        "period_start", "period_end", "currency_code", "quantity_sold", "total_revenue",
    },
    "v_revenue_detail": {
        "tenant_id", "transaction_number", "line_number", "transaction_date", "item_id",
        "item_number", "item_name", "location_id", "location_code", "quantity_sold",
        "sales_price", "total_revenue", "currency_code", "external_ref",
    },
}


def _load_migration() -> ModuleType:
    spec = importlib.util.spec_from_file_location("migration_0044_under_test", MIGRATION_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


async def _view_columns(conn: Any, view: str) -> set[str]:
    rows = await conn.fetch(
        "SELECT a.attname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
        "JOIN pg_attribute a ON a.attrelid = c.oid "
        "WHERE n.nspname = 'reporting' AND c.relname = $1 AND a.attnum > 0 AND NOT a.attisdropped",
        view,
    )
    return {str(row["attname"]) for row in rows}


async def _view_counts(conn: Any) -> tuple[int, int]:
    plain = await conn.fetchval(
        "SELECT count(*) FROM information_schema.views WHERE table_schema = 'reporting' AND table_name LIKE 'v\\_%'"
    )
    mat = await conn.fetchval(
        "SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = 'reporting' AND c.relkind = 'm' AND c.relname LIKE 'v\\_%'"
    )
    return int(plain), int(mat)


# --------------------------------------------------------------------------- static tests
def test_0044_static_registration_chain_and_manifests() -> None:
    from app.migrations import chain_guard
    from app.modules.reporting import views as current_views
    from app.modules.reporting.historical_views import VIEWS as historical_views

    revision, down_revision = chain_guard.read_revision_file(MIGRATION_PATH)
    assert revision == HEAD_REVISION and down_revision == PRIOR_REVISION
    assert len(HEAD_REVISION) <= 32

    result = chain_guard.run_guard(chain_guard.DEFAULT_VERSIONS_DIR, chain_guard.DEFAULT_MANIFEST)
    assert result.ok, result.errors
    assert len(result.revisions) == 51
    assert result.revisions[-8:] == [HEAD_REVISION, "0045_defaults_approval_rounds", "0046_outbox_relay", "0047_vendor_credit_location", "0048_attribute_libraries", "0049_supplier_integrations", "0050_carrier_tracking", FINAL_HEAD]

    manifest = json.loads((REPO_ROOT / "design" / "feature-sets.json").read_text(encoding="utf-8"))
    registered = [entry for fs in manifest["feature_sets"] for entry in fs.get("migrations", [])]
    assert f"alembic:{HEAD_REVISION}" in registered
    fs15 = next(fs for fs in manifest["feature_sets"] if fs.get("id") == "FS-15")
    assert f"alembic:{HEAD_REVISION}" in fs15["migrations"]
    parallel = json.loads((REPO_ROOT / "design" / "parallel-plan.json").read_text(encoding="utf-8"))
    plan_revisions = [rev for task in parallel["tasks"] for rev in task.get("migration_revisions", [])]
    assert HEAD_REVISION in plan_revisions
    data_model = (REPO_ROOT / "design" / "DATA-MODEL.md").read_text(encoding="utf-8")
    assert f"| M28 | `{HEAD_REVISION}` |" in data_model

    # Migration 0029 stays pinned to the historical 21 views (so 0030's 21-view gate passes on a
    # fresh rebuild); the current module has 23 views (V-22/V-23 added by 0044).
    assert len(historical_views) == 21
    assert [v.number for v in historical_views] == [f"V-{i:02d}" for i in range(1, 22)]
    assert len(current_views.VIEWS) == 23
    assert [v.number for v in current_views.VIEWS] == [f"V-{i:02d}" for i in range(1, 24)]
    old_v11 = next(v for v in historical_views if v.name == "v_inventory_turnover_inputs")
    old_v12 = next(v for v in historical_views if v.name == "v_inventory_profitability_inputs")
    assert "location_id" not in old_v11.sql and "reporting.revenue_transaction" not in old_v12.sql
    assert "0::numeric(38,12) AS revenue_base" in old_v12.sql
    # 0044's changed/new view constants match the current view specs.
    migration = _load_migration()
    assert set(migration.CHANGED_VIEWS) == {
        "v_inventory_turnover_inputs", "v_inventory_profitability_inputs", "v_purchase_history",
        "v_manufacturing_workbench", "v_serial_history",
    }
    assert set(migration.NEW_VIEWS) == {"v_revenue", "v_revenue_detail"}
    assert set(migration.MATERIALIZED_CHANGED) == {
        "v_inventory_turnover_inputs", "v_inventory_profitability_inputs", "v_manufacturing_workbench",
    }
    assert {name for name, _keys in migration.UNIQUE_INDEXES} == set(migration.MATERIALIZED_CHANGED)
    # BLOCKER-1 fix: SECURITY DEFINER refresh functions with locked search_path (migration-role owner).
    assert migration.MATERIALIZED_VIEWS == (
        "v_inventory_valuation_detail", "v_inventory_turnover_inputs",
        "v_inventory_profitability_inputs", "v_manufacturing_workbench", "v_available_to_build",
    )
    assert "SECURITY DEFINER" in migration.REFRESH_ALL_SQL
    assert "SET search_path = reporting, pg_catalog" in migration.REFRESH_ALL_SQL
    assert "SECURITY DEFINER" in migration.REFRESH_PROFITABILITY_SQL
    assert "SET search_path = reporting, pg_catalog" in migration.REFRESH_PROFITABILITY_SQL
    assert "SECURITY DEFINER" not in migration.OLD_REFRESH_ALL_SQL  # 0030 invoker function restored on downgrade
    # Review 23 addendum: platform_auth keeps SELECT/INSERT but loses UPDATE/DELETE on append-only tables.
    assert migration.APPEND_ONLY_PLATFORM_TABLES == (
        "audit_event", "outbox_event", "finance_journal_intent", "approval_action", "document_link",
    )
    assert "REVOKE UPDATE, DELETE" in migration.REVOKE_PLATFORM_AUTH_APPEND_ONLY_SQL
    assert "FROM platform_auth" in migration.REVOKE_PLATFORM_AUTH_APPEND_ONLY_SQL


# --------------------------------------------------------------------------- fresh rebuild
@pytest.mark.integration
async def test_0044_fresh_rebuild_historical_0030_gate_then_head() -> None:
    import asyncpg

    db_name, url = await create_temp_db("inv_d13_fresh")
    conn = None
    try:
        # 0029 + 0030 must still see the historical 21 views on a fresh rebuild (V-22/V-23 do not
        # exist yet and the revenue table is only created by 0044).
        up = run_alembic(url, "upgrade", "0029_reporting_views")
        assert up.returncode == 0, up.stdout + up.stderr
        conn = await asyncpg.connect(url)
        assert await _view_counts(conn) == (16, 5)
        assert await conn.fetchval("SELECT to_regclass('reporting.revenue_transaction')") is None
        assert await conn.fetchval(
            "SELECT to_regclass('reporting.v_revenue')"
        ) is None

        gate = run_alembic(url, "upgrade", "0030_rls_grants_verify")
        assert gate.returncode == 0, gate.stdout + gate.stderr
        assert await conn.fetchval("select version_num from public.alembic_version") == "0030_rls_grants_verify"
        assert await _view_counts(conn) == (16, 5)

        up = run_alembic(url, "upgrade", "head")
        assert up.returncode == 0, up.stdout + up.stderr
        assert await conn.fetchval("select version_num from public.alembic_version") == FINAL_HEAD
        assert await _view_counts(conn) == (18, 5)

        # New/changed view columns and security_invoker on every plain reporting view.
        for view, required in NEW_VIEW_COLUMNS.items():
            columns = await _view_columns(conn, view)
            assert required <= columns, (view, required - columns)
        for view in ("v_inventory_turnover_inputs", "v_inventory_profitability_inputs",
                     "v_purchase_history", "v_manufacturing_workbench", "v_serial_history"):
            columns = await _view_columns(conn, view)
            assert "location_id" in columns and "location_code" in columns, view
        bad_security = await conn.fetchval(
            "SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = 'reporting' AND c.relkind = 'v' "
            "AND COALESCE((c.reloptions::text LIKE '%security_invoker=true%'), false) = false"
        )
        assert bad_security == 0

        # Revenue table: columns, constraints, indexes, RLS + policies.
        table_cols = {
            row["column_name"]: (row["data_type"], row["is_nullable"])
            for row in await conn.fetch(
                "SELECT column_name, data_type, is_nullable FROM information_schema.columns "
                "WHERE table_schema = 'reporting' AND table_name = 'revenue_transaction'"
            )
        }
        expected_cols = {
            "id", "tenant_id", "transaction_number", "line_number", "transaction_date", "item_id",
            "location_id", "quantity_sold", "sales_price", "total_revenue", "currency_code",
            "external_ref", "created_at", "updated_at", "version",
        }
        assert set(table_cols) == expected_cols
        assert table_cols["location_id"] == ("uuid", "NO")
        assert table_cols["transaction_number"] == ("text", "NO")
        constraints = {
            row["conname"]: (row["contype"].decode() if isinstance(row["contype"], bytes) else row["contype"])
            for row in await conn.fetch(
                "SELECT conname, contype FROM pg_constraint WHERE conrelid = 'reporting.revenue_transaction'::regclass"
            )
        }
        assert constraints["pk_revenue_transaction"] == "p"
        assert constraints["uq_revenue_transaction_line"] == "u"
        for fk in ("fk_revenue_transaction_tenant", "fk_revenue_transaction_item",
                   "fk_revenue_transaction_location"):
            assert constraints[fk] == "f"
        for check in ("ck_revenue_transaction_qty_positive", "ck_revenue_transaction_sales_price_nonneg",
                      "ck_revenue_transaction_total_nonneg", "ck_revenue_transaction_currency",
                      "ck_revenue_transaction_line_number", "ck_revenue_transaction_version"):
            assert constraints[check] == "c"
        indexes = {
            row["indexname"]
            for row in await conn.fetch("SELECT indexname FROM pg_indexes WHERE schemaname = 'reporting'")
        }
        assert {
            "ix_revenue_transaction_item_date", "ix_revenue_transaction_location_date",
            "ix_revenue_transaction_date", "uq_revenue_transaction_line",
            "uq_reporting_v_inventory_turnover_inputs", "uq_reporting_v_inventory_profitability_inputs",
            "uq_reporting_v_manufacturing_workbench", "uq_reporting_v_available_to_build",
            "uq_reporting_v_inventory_valuation_detail",
        } <= indexes
        rls = await conn.fetchval(
            "SELECT relrowsecurity FROM pg_class WHERE oid = 'reporting.revenue_transaction'::regclass"
        )
        assert rls is True
        policies = {
            row["policyname"]
            for row in await conn.fetch(
                "SELECT policyname FROM pg_policies WHERE schemaname = 'reporting' "
                "AND tablename = 'revenue_transaction'"
            )
        }
        assert policies == {"tenant_isolation", "system_tenant_read"}

        # The materialised set is unchanged (5) and both non-concurrent and concurrent refresh work
        # with the new NULLS NOT DISTINCT unique indexes on V-11/V-12.
        mat_refresh = await conn.fetch("SELECT * FROM reporting.refresh_materialized_views(false)")
        assert {row["view_name"] for row in mat_refresh} == {
            "v_inventory_valuation_detail", "v_inventory_turnover_inputs",
            "v_inventory_profitability_inputs", "v_manufacturing_workbench", "v_available_to_build",
        }
        assert all(row["refreshed"] for row in mat_refresh), mat_refresh
        mat_refresh = await conn.fetch("SELECT * FROM reporting.refresh_materialized_views(true)")
        assert all(row["refreshed"] for row in mat_refresh), mat_refresh

        # Table guards: positive qty, non-negative amounts, uppercase currency, unique line.
        core = await seed_core(conn)
        valid_id = uuid.uuid4()
        insert_sql = (
            "INSERT INTO reporting.revenue_transaction "
            "(id, tenant_id, transaction_number, line_number, transaction_date, item_id, location_id, "
            " quantity_sold, sales_price, total_revenue, currency_code, created_at, updated_at, version) "
            "VALUES ($1, $2, $3, $4, DATE '2026-11-05', $5, $6, $7, $8, $9, $10, now(), now(), 1)"
        )
        await conn.execute(insert_sql, valid_id, SYSTEM_TENANT_ID, "MIG-1", 1, core["item_id"],
                           core["location_id"], 1, 1, 1, "USD")
        bad_rows = [
            ("MIG-BAD-QTY", 0, 1, 1, "USD"),
            ("MIG-BAD-PRICE", 1, -1, 1, "USD"),
            ("MIG-BAD-TOTAL", 1, 1, -1, "USD"),
            ("MIG-BAD-CURRENCY", 1, 1, 1, "usd"),
            ("MIG-BAD-LINE", 1, 1, 1, "USD"),
        ]
        for number, qty, price, total, currency in bad_rows:
            line = 0 if number == "MIG-BAD-LINE" else 1
            with pytest.raises(asyncpg.PostgresError):
                await conn.execute(insert_sql, uuid.uuid4(), SYSTEM_TENANT_ID, number, line,
                                   core["item_id"], core["location_id"], qty, price, total, currency)
        # Duplicate (tenant_id, transaction_number, line_number) rejected.
        with pytest.raises(asyncpg.UniqueViolationError):
            await conn.execute(insert_sql, uuid.uuid4(), SYSTEM_TENANT_ID, "MIG-1", 1,
                               core["item_id"], core["location_id"], 1, 1, 1, "USD")
        # Plain revenue views are live immediately over the new row.
        assert await conn.fetchval(
            "SELECT count(*) FROM reporting.v_revenue_detail WHERE transaction_number = 'MIG-1'"
        ) == 1
        assert await conn.fetchval(
            "SELECT count(*) FROM reporting.v_revenue WHERE total_revenue = 1"
        ) == 1

        # BLOCKER-1: both refresh functions are SECURITY DEFINER, owned by the migration role (not
        # the API role), lock search_path and are executable by platform_app when that role exists.
        fn_rows = {
            row["proname"]: row
            for row in await conn.fetch(
                "SELECT p.proname, p.prosecdef, pg_get_userbyid(p.proowner) AS owner, "
                "       COALESCE(array_to_string(p.proconfig, ';'), '') AS cfg "
                "  FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace "
                " WHERE n.nspname = 'reporting' AND p.proname IN "
                "       ('refresh_materialized_views', 'refresh_profitability_inputs')"
            )
        }
        assert set(fn_rows) == {"refresh_materialized_views", "refresh_profitability_inputs"}
        admin_user = await conn.fetchval("SELECT current_user")
        for name, row in fn_rows.items():
            assert row["prosecdef"] is True, name
            assert row["owner"] == admin_user, name  # owned by the migration role, not the API role
            assert "search_path=reporting, pg_catalog" in row["cfg"], (name, row["cfg"])
        if await conn.fetchval("SELECT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'platform_app')"):
            assert all(row["owner"] != "platform_app" for row in fn_rows.values())
            assert await conn.fetchval(
                "SELECT has_function_privilege('platform_app', "
                "'reporting.refresh_materialized_views(boolean)', 'EXECUTE')"
            ) is True
            assert await conn.fetchval(
                "SELECT has_function_privilege('platform_app', "
                "'reporting.refresh_profitability_inputs()', 'EXECUTE')"
            ) is True
        # Concurrent refresh through the function also works (owner privileges, updated indexes).
        refreshed = await conn.fetch("SELECT * FROM reporting.refresh_materialized_views(true)")
        assert all(row["refreshed"] for row in refreshed), refreshed
    finally:
        if conn is not None:
            await conn.close()
        await drop_temp_db(db_name)


# --------------------------------------------------------------------------- populated upgrade / downgrade
async def _seed_0043_rows(conn: Any) -> dict[str, Any]:
    """Seed real base rows at 0043 for the changed views (linked COGS line, PO, WO, serial history)."""
    core = await seed_core(conn)
    tenant, item, location, status = (
        SYSTEM_TENANT_ID, core["item_id"], core["location_id"], core["status_id"],
    )
    txn_id, line_id = uuid.uuid4(), uuid.uuid4()
    await conn.execute(
        "INSERT INTO inventory_ledger.inventory_transaction "
        "(id, tenant_id, transaction_type, transaction_date, ledger_sequence) "
        "VALUES ($1, $2, 'T-01', DATE '2026-11-02', 1)",
        txn_id, tenant,
    )
    await conn.execute(
        "INSERT INTO inventory_ledger.inventory_transaction_line "
        "(id, tenant_id, inventory_transaction_id, line_number, item_id, location_id, "
        " inventory_status_id, qty_uom, qty_base, movement_type, movement_direction, class_ref, "
        " department_ref, subsidiary_ref, transaction_date) "
        "VALUES ($1, $2, $3, 1, $4, $5, $6, 10, 10, 'RECEIPT', 'IN', 'CLASS-M', 'DEPT-M', 'SUB-M', "
        " DATE '2026-11-02')",
        line_id, tenant, txn_id, item, location, status,
    )
    item_cost_id = uuid.uuid4()
    await conn.execute(
        "INSERT INTO costing.item_cost "
        "(id, tenant_id, item_id, location_id, costing_method, qty_on_hand, value_base, avg_cost) "
        "VALUES ($1, $2, $3, $4, 'AVERAGE', 4, 40, 10)",
        item_cost_id, tenant, item, location,
    )
    await conn.execute(
        "INSERT INTO costing.cost_ledger_entry "
        "(id, tenant_id, entry_seq, item_cost_id, inventory_transaction_line_id, movement_type, "
        " qty_delta, unit_cost, value_delta, costing_method, effective_date) "
        "VALUES ($1, $2, 1, $3, $4, 'IN', 10, 10, 100, 'AVERAGE', DATE '2026-11-05')",
        uuid.uuid4(), tenant, item_cost_id, line_id,
    )
    await conn.execute(
        "INSERT INTO costing.cost_ledger_entry "
        "(id, tenant_id, entry_seq, item_cost_id, inventory_transaction_line_id, movement_type, "
        " qty_delta, unit_cost, value_delta, costing_method, effective_date) "
        "VALUES ($1, $2, 2, $3, $4, 'OUT', -1, 10, -10, 'AVERAGE', DATE '2026-11-06')",
        uuid.uuid4(), tenant, item_cost_id, line_id,
    )
    vendor_id, po_id, po_line_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    await conn.execute(
        "INSERT INTO procurement.vendor (id, tenant_id, vendor_number, name, currency_code) "
        "VALUES ($1, $2, $3, 'Migration Vendor', 'USD')",
        vendor_id, tenant, f"MIG-V-{uuid.uuid4().hex[:6]}",
    )
    await conn.execute(
        "INSERT INTO procurement.purchase_order "
        "(id, tenant_id, document_number, transaction_date, vendor_id, po_type, status, currency_code, "
        " exchange_rate, subtotal, total, ship_to_location_id) "
        "VALUES ($1, $2, $3, DATE '2026-11-04', $4, 'STANDARD', 'APPROVED', 'USD', 1, 50, 50, $5)",
        po_id, tenant, f"MIG-PO-{uuid.uuid4().hex[:6]}", vendor_id, location,
    )
    await conn.execute(
        "INSERT INTO procurement.purchase_order_line "
        "(id, tenant_id, purchase_order_id, line_number, item_id, qty_ordered, qty_received, "
        " qty_billed, qty_returned, qty_cancelled, unit_price, currency_code) "
        "VALUES ($1, $2, $3, 1, $4, 5, 0, 0, 0, 0, 10, 'USD')",
        po_line_id, tenant, po_id, item,
    )
    assembly_id, work_order_id = uuid.uuid4(), uuid.uuid4()
    await conn.execute(
        "INSERT INTO manufacturing.assembly_item (id, tenant_id, item_id) VALUES ($1, $2, $3)",
        assembly_id, tenant, item,
    )
    await conn.execute(
        "INSERT INTO manufacturing.work_order "
        "(id, tenant_id, document_number, transaction_date, status, assembly_item_id, wo_type, "
        " qty_ordered, qty_built, qty_scrapped, uom_id, start_date, end_date, wip_location_id) "
        "VALUES ($1, $2, $3, DATE '2026-11-05', 'RELEASED', $4, 'STANDARD', 5, 0, 0, $5, "
        " DATE '2026-11-05', DATE '2026-11-10', $6)",
        work_order_id, tenant, f"MIG-WO-{uuid.uuid4().hex[:6]}", assembly_id, core["uom_id"], location,
    )
    serial_id = uuid.uuid4()
    await conn.execute(
        "INSERT INTO traceability.serial_number "
        "(id, tenant_id, item_id, serial_number, state, ownership, current_location_id, current_status_id) "
        "VALUES ($1, $2, $3, $4, 'AVAILABLE', 'OWNED', $5, $6)",
        serial_id, tenant, item, f"MIG-SN-{uuid.uuid4().hex[:8]}", location, status,
    )
    await conn.execute(
        "INSERT INTO traceability.serial_number_history "
        "(id, tenant_id, serial_id, event, from_location_id, to_location_id, to_status_id, ownership, "
        " occurred_at, inventory_transaction_line_id) "
        "VALUES ($1, $2, $3, 'RECEIVED', NULL, $4, $5, 'OWNED', now(), $6)",
        uuid.uuid4(), tenant, serial_id, location, status, line_id,
    )
    return {"core": core, "line_id": line_id, "location": location, "item": item, "serial_id": serial_id}


@pytest.mark.integration
async def test_0044_upgrade_populated_0043_downgrade_preflight_and_roundtrip() -> None:
    import asyncpg

    db_name, url = await create_temp_db("inv_d13_up")
    conn = None
    try:
        up = run_alembic(url, "upgrade", PRIOR_REVISION)
        assert up.returncode == 0, up.stdout + up.stderr
        conn = await asyncpg.connect(url)
        assert await _view_counts(conn) == (16, 5)
        seeded = await _seed_0043_rows(conn)
        location = seeded["location"]

        # Upgrade to 0044: existing rows gain the new dimensions and V-11/V-12/V-16 are populated
        # immediately by the migration's non-concurrent refresh of the recreated materialised views.
        up = run_alembic(url, "upgrade", "head")
        assert up.returncode == 0, up.stdout + up.stderr
        assert await conn.fetchval("select version_num from public.alembic_version") == FINAL_HEAD
        assert await _view_counts(conn) == (18, 5)

        v11 = await conn.fetch("SELECT * FROM reporting.v_inventory_turnover_inputs")
        assert len(v11) == 1
        assert v11[0]["location_id"] == location
        assert v11[0]["class_ref"] == "CLASS-M" and v11[0]["department_ref"] == "DEPT-M"
        assert v11[0]["subsidiary_ref"] == "SUB-M"
        assert float(v11[0]["cogs"]) == 10.0
        v12 = await conn.fetch("SELECT * FROM reporting.v_inventory_profitability_inputs")
        assert len(v12) == 1
        assert v12[0]["location_id"] == location and v12[0]["class_ref"] == "CLASS-M"
        assert float(v12[0]["revenue_base"]) == 0.0 and float(v12[0]["cogs_base"]) == 10.0
        assert float(v12[0]["gross_margin"]) == -10.0
        assert str(v12[0]["period_end"]) == "2026-11-30"
        v15 = await conn.fetch("SELECT * FROM reporting.v_purchase_history")
        assert len(v15) == 1 and v15[0]["location_id"] == location
        v16 = await conn.fetch("SELECT * FROM reporting.v_manufacturing_workbench")
        assert len(v16) == 1 and v16[0]["location_id"] == location
        v18 = await conn.fetch("SELECT * FROM reporting.v_serial_history")
        assert len(v18) == 1 and v18[0]["location_id"] == location
        assert v18[0]["class_ref"] == "CLASS-M" and v18[0]["from_location_id"] is None
        assert await conn.fetchval("SELECT count(*) FROM reporting.v_revenue") == 0
        assert await conn.fetchval("SELECT count(*) FROM reporting.v_revenue_detail") == 0

        # Revenue rows make profitability real after a refresh; a row blocks downgrade before DDL.
        await conn.execute(
            "INSERT INTO reporting.revenue_transaction "
            "(id, tenant_id, transaction_number, line_number, transaction_date, item_id, location_id, "
            " quantity_sold, sales_price, total_revenue, currency_code, created_at, updated_at, version) "
            "VALUES ($1, $2, 'MIG-REV-1', 1, DATE '2026-11-10', $3, $4, 3, 15, 45, 'USD', now(), now(), 1)",
            uuid.uuid4(), SYSTEM_TENANT_ID, seeded["item"], location,
        )
        await conn.execute("REFRESH MATERIALIZED VIEW reporting.v_inventory_profitability_inputs")
        profit = await conn.fetch("SELECT * FROM reporting.v_inventory_profitability_inputs")
        assert float(profit[0]["revenue_base"]) == 45.0
        assert float(profit[0]["gross_margin"]) == 35.0

        blocked = run_alembic(url, "downgrade", PRIOR_REVISION)
        assert blocked.returncode != 0, blocked.stdout + blocked.stderr
        assert "0044 downgrade preflight failed" in (blocked.stdout + blocked.stderr)
        # No DDL ran: still at 0044 with 23 views, the revenue table and the row intact.
        assert await conn.fetchval("select version_num from public.alembic_version") == HEAD_REVISION
        assert await _view_counts(conn) == (18, 5)
        assert await conn.fetchval(
            "SELECT count(*) FROM reporting.revenue_transaction WHERE transaction_number = 'MIG-REV-1'"
        ) == 1

        # Removing the revenue rows lets the downgrade restore the 0043 definitions/indexes.
        await conn.execute("DELETE FROM reporting.revenue_transaction")
        down = run_alembic(url, "downgrade", PRIOR_REVISION)
        assert down.returncode == 0, down.stdout + down.stderr
        assert await conn.fetchval("select version_num from public.alembic_version") == PRIOR_REVISION
        assert await _view_counts(conn) == (16, 5)
        assert await conn.fetchval("SELECT to_regclass('reporting.revenue_transaction')") is None
        assert await conn.fetchval("SELECT to_regclass('reporting.v_revenue')") is None
        assert "location_id" not in await _view_columns(conn, "v_inventory_turnover_inputs")
        assert "location_id" not in await _view_columns(conn, "v_inventory_profitability_inputs")
        assert "location_id" not in await _view_columns(conn, "v_purchase_history")
        assert "location_id" not in await _view_columns(conn, "v_manufacturing_workbench")
        assert "location_id" not in await _view_columns(conn, "v_serial_history")
        # Old unique-index shapes restored; recreated materialised views were refreshed on downgrade.
        idx = {
            row["indexname"]: row["indexdef"]
            for row in await conn.fetch(
                "SELECT indexname, indexdef FROM pg_indexes WHERE schemaname = 'reporting'"
            )
        }
        assert "(tenant_id, item_id, period_start)" in idx["uq_reporting_v_inventory_turnover_inputs"]
        assert "(tenant_id, item_id, period_start)" in idx["uq_reporting_v_inventory_profitability_inputs"]
        v11_old = await conn.fetch("SELECT * FROM reporting.v_inventory_turnover_inputs")
        v12_old = await conn.fetch("SELECT * FROM reporting.v_inventory_profitability_inputs")
        assert len(v11_old) == 1 and len(v12_old) == 1
        assert float(v12_old[0]["revenue_base"]) == 0.0
        refresh = await conn.fetch("SELECT * FROM reporting.refresh_materialized_views(true)")
        assert all(row["refreshed"] for row in refresh), refresh
        # BLOCKER-1 downgrade: new V-12 function removed, 0030 invoker all-views function restored.
        fns = {
            row["proname"]: row
            for row in await conn.fetch(
                "SELECT p.proname, p.prosecdef, COALESCE(array_to_string(p.proconfig, ';'), '') AS cfg "
                "  FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace "
                " WHERE n.nspname = 'reporting' AND p.proname LIKE 'refresh%'"
            )
        }
        assert set(fns) == {"refresh_materialized_views"}
        assert fns["refresh_materialized_views"]["prosecdef"] is False
        assert fns["refresh_materialized_views"]["cfg"] == ""

        # Re-upgrade returns to 0044 with the revenue table empty and the new views available.
        up = run_alembic(url, "upgrade", "head")
        assert up.returncode == 0, up.stdout + up.stderr
        assert await conn.fetchval("select version_num from public.alembic_version") == FINAL_HEAD
        assert await _view_counts(conn) == (18, 5)
        assert await conn.fetchval("SELECT count(*) FROM reporting.v_revenue") == 0
        assert await conn.fetchval("SELECT count(*) FROM reporting.v_revenue_detail") == 0
        assert await conn.fetchval("SELECT count(*) FROM reporting.v_purchase_history") == 1
        assert await conn.fetchval("SELECT count(*) FROM reporting.v_serial_history") == 1
        assert await conn.fetchval(
            "SELECT prosecdef FROM pg_proc WHERE oid = to_regprocedure('reporting.refresh_profitability_inputs()')"
        ) is True
    finally:
        if conn is not None:
            await conn.close()
        await drop_temp_db(db_name)
