"""D-13 remaining: typed pages for every reporting view, real-row serialization, projection, export.

Runs on a disposable Postgres upgraded to the repo head. The tenant is seeded through the real
``LedgerService`` writer for the balance/snapshot/activity reports; the remaining views get one
minimal real base-table row each (guards/FKs/checks satisfied) so every typed row model is exercised
against live view data, not only empty results. Each test's tenant is rolled back by ``db_session``.
"""

from __future__ import annotations

import csv
import io
import json
import re
import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import text

from app.api.schemas import reporting as rpt
from app.core.outbox import emit
from app.modules.inventory_ledger.service import LedgerService
from app.modules.reporting.catalogue import ENDPOINTS_BY_PATH
from app.modules.reporting.refresh import refresh_materialized_views
from app.tests.integration.inventory_ledger.conftest import _insert_location, seed_world

pytestmark = pytest.mark.integration

PERIOD_FROM = "2026-11-01"
PERIOD_TO = "2026-11-30"
_DEC12 = re.compile(r"^-?[0-9]+\.[0-9]{12}$")
_NUMERIC = re.compile(r"^-?[0-9]+(\.[0-9]+)?$")

#: view name -> (typed row model, typed page model), excluding the Stock Ledger (P4-2 tests).
REMAINING_MODELS = {
    view: models for view, models in rpt.TYPED_VIEW_MODELS.items() if view != "v_stock_ledger"
}
VIEW_ENDPOINTS: dict[str, list[str]] = {}
for _path, _spec in ENDPOINTS_BY_PATH.items():
    if _spec.view_name and _spec.view_name != "v_stock_ledger":
        VIEW_ENDPOINTS.setdefault(_spec.view_name, []).append(_path)


@pytest.fixture()
async def world(db_session):
    return await seed_world(db_session, code_prefix="TYPD")


# --------------------------------------------------------------------------- fixtures / helpers
async def _new_item(db_session, tenant_id, label: str) -> tuple[uuid.UUID, str]:
    from app.modules.item_master.service import ItemMasterService

    item = await ItemMasterService(db_session, tenant_id).create_item({
        "item_number": f"TYP-{label}-{uuid.uuid4().hex[:8]}",
        "display_name": f"Typed {label}",
        "item_type_code": "INVENTORY",
    })
    return uuid.UUID(str(item["id"])), str(item["item_number"])


def _mv(item_id, location_id, status_id, qty, value, **extra):
    movement = {
        "item_id": str(item_id), "location_id": str(location_id),
        "inventory_status_id": str(status_id), "qty": str(qty), "value_base": str(value),
        "movement_type": "RECEIPT", "ownership": "OWNED", "qty_class": "ON_HAND",
    }
    movement.update(extra)
    return movement


async def _post(service, key, posting_type, transaction_date, movements, **extra):
    command = {
        "posting_type": posting_type, "transaction_date": transaction_date,
        "idempotency_key": f"typ-{key}", "movements": movements,
    }
    command.update(extra)
    return await service.post(command)


async def _insert_location_child(db_session, tenant_id, *, code: str, parent_id) -> uuid.UUID:
    location_id = uuid.uuid4()
    await db_session.execute(text(
        "INSERT INTO traceability.location "
        "(id, tenant_id, code, name, parent_id, location_type, is_bins_enabled, is_statuses_enabled, "
        " is_consignment_allowed, allow_commit_from_non_available, timezone, is_unallocated, is_inactive) "
        "VALUES (:id, :tenant, :code, :code, :parent, 'WAREHOUSE', false, false, false, false, 'UTC', false, false)"
    ), {"id": location_id, "tenant": tenant_id, "code": code, "parent": parent_id})
    return location_id


async def _sql(db_session, sql: str, **params) -> None:
    await db_session.execute(text(sql), params)


async def _seed_reporting_rows(db_session, world) -> dict:
    """Seed one real row per remaining view for the tenant (rolled back with the test)."""
    tenant = world["tenant_id"]
    user = world["app_user_id"]
    item1 = world["item_id"]
    location1 = world["location_id"]
    status = world["status_id"]
    item2, item2_number = await _new_item(db_session, tenant, "B")
    location2 = await _insert_location(db_session, tenant, code=f"TYP-L2-{uuid.uuid4().hex[:5]}")
    location3 = await _insert_location(db_session, tenant, code=f"TYP-L3-{uuid.uuid4().hex[:5]}")
    location4 = await _insert_location(db_session, tenant, code=f"TYP-L4-{uuid.uuid4().hex[:5]}")

    # --- real ledger postings: V-02/V-05/V-10 rows + negative/owned positions ---------------
    ledger = LedgerService(db_session, tenant)
    await _post(ledger, "r1", "T-01", "2026-11-02", [_mv(
        item1, location1, status, 10, 100, class_ref="CLASS-A", department_ref="DEPT-1",
        subsidiary_ref="SUB-1",
    )])
    await _post(ledger, "r2", "T-01", "2026-11-03", [_mv(
        item1, location2, status, 4, 40, class_ref="CLASS-B",
    )])
    await _post(ledger, "r3", "T-01", "2026-11-04", [_mv(item1, location3, status, 3, 30)])
    await _post(ledger, "r4", "T-01", "2026-11-05", [_mv(item2, location1, status, 5, 50)])

    # Negative position (V-06) and a consigned position (V-19) are direct balance projections.
    negative_balance_id, consigned_balance_id = uuid.uuid4(), uuid.uuid4()
    await _sql(
        db_session,
        "INSERT INTO inventory_ledger.inventory_balance "
        "(id, tenant_id, item_id, location_id, inventory_status_id, ownership, qty_class, "
        " qty_on_hand, qty_committed, qty_on_order, qty_backordered, value_base) "
        "VALUES (:id, :tenant, :item, :loc, :status, 'OWNED', 'ON_HAND', -2, 0, 0, 0, -20)",
        id=negative_balance_id, tenant=tenant, item=item2, loc=location4, status=status,
    )

    # --- commitments (V-07/V-08/V-09) --------------------------------------------------------
    commit1, commit2 = uuid.uuid4(), uuid.uuid4()
    commit_sql = (
        "INSERT INTO inventory_ledger.inventory_commitment "
        "(id, tenant_id, source_type, source_line_ref, external_ref, item_id, location_id, "
        " inventory_status_id, ownership, qty_committed, qty_fulfilled, qty_backordered, status, "
        " priority, required_by_date) "
        "VALUES (:id, :tenant, 'SALES_ORDER', :ref, :ext, :item, :loc, :status, 'OWNED', :qty, "
        " :fulfilled, :backordered, :state, 100, :required_by)"
    )
    await _sql(
        db_session, commit_sql, id=commit1, tenant=tenant, ref="TYP-C1", ext="EXT-C1", item=item1,
        loc=location1, status=status, qty=5, fulfilled=1, backordered=2, state="ACTIVE",
        required_by=date(2026, 11, 25),
    )
    await _sql(
        db_session, commit_sql, id=commit2, tenant=tenant, ref="TYP-C2", ext="EXT-C2", item=item1,
        loc=location1, status=status, qty=3, fulfilled=1, backordered=0, state="PARTIALLY_FULFILLED",
        required_by=date(2026, 11, 28),
    )

    # --- costing: V-03 / V-04 / V-11 / V-12 ---------------------------------------------------
    item_cost_id = uuid.uuid4()
    await _sql(
        db_session,
        "INSERT INTO costing.item_cost "
        "(id, tenant_id, item_id, location_id, costing_method, qty_on_hand, value_base, avg_cost, "
        " status, cost_provisional) "
        "VALUES (:id, :tenant, :item, :loc, 'AVERAGE', 5, 50, 10, 'CURRENT', false)",
        id=item_cost_id, tenant=tenant, item=item2, loc=location1,
    )
    layer_id = uuid.uuid4()
    await _sql(
        db_session,
        "INSERT INTO costing.cost_layer "
        "(id, tenant_id, item_cost_id, layer_seq, layer_date, qty_original, qty_remaining, "
        " unit_cost, value_remaining, status, estimated) "
        "VALUES (:id, :tenant, :ic, 1, '2026-11-05', 5, 5, 10, 50, 'OPEN', false)",
        id=layer_id, tenant=tenant, ic=item_cost_id,
    )
    entry_sql = (
        "INSERT INTO costing.cost_ledger_entry "
        "(id, tenant_id, entry_seq, item_cost_id, movement_type, qty_delta, unit_cost, value_delta, "
        " costing_method, estimated, rounding_residual, effective_date) "
        "VALUES (:id, :tenant, :seq, :ic, :mt, :qty, :unit, :value, 'AVERAGE', false, false, :eff)"
    )
    await _sql(
        db_session, entry_sql, id=uuid.uuid4(), tenant=tenant, seq=1, ic=item_cost_id,
        mt="IN", qty=5, unit=10, value=50, eff=date(2026, 11, 5),
    )
    await _sql(
        db_session, entry_sql, id=uuid.uuid4(), tenant=tenant, seq=2, ic=item_cost_id,
        mt="OUT", qty=-1, unit=10, value=-10, eff=date(2026, 11, 6),
    )

    # --- ATP (V-13) ---------------------------------------------------------------------------
    atp_id = uuid.uuid4()
    await _sql(
        db_session,
        "INSERT INTO replenishment.atp_projection "
        "(id, tenant_id, item_id, location_id, bucket_date, method, policy_version, begin_qty, "
        " supply_qty, demand_qty, projected_available, earliest_full_date, shortage_qty, shortage_date) "
        "VALUES (:id, :tenant, :item, :loc, '2026-11-20', 'DISCRETE_ATP', 'atp-v1', 10, 2, 4, "
        " 8, '2026-11-25', 2, '2026-11-20')",
        id=atp_id, tenant=tenant, item=item1, loc=location1,
    )

    # --- planning (V-14) ----------------------------------------------------------------------
    plan_id, suggestion_id, message_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    await _sql(
        db_session,
        "INSERT INTO replenishment.supply_plan "
        "(id, tenant_id, plan_number, horizon_start, horizon_end, status, run_key) "
        "VALUES (:id, :tenant, 'TYP-PLAN-1', '2026-11-01', '2026-11-30', 'CALCULATED', 'typ-run-1')",
        id=plan_id, tenant=tenant,
    )
    await _sql(
        db_session,
        "INSERT INTO replenishment.supply_plan_suggestion "
        "(id, tenant_id, supply_plan_id, item_id, location_id, action_type, qty, due_date, status, priority) "
        "VALUES (:id, :tenant, :plan, :item, :loc, 'CREATE_PO', 5, '2026-11-20', 'OPEN', 100)",
        id=suggestion_id, tenant=tenant, plan=plan_id, item=item1, loc=location1,
    )
    await _sql(
        db_session,
        "INSERT INTO replenishment.planning_action_message "
        "(id, tenant_id, supply_plan_id, supply_plan_suggestion_id, message_type, severity, item_id, "
        " location_id, message, status) "
        "VALUES (:id, :tenant, :plan, :suggestion, 'SHORTAGE', 'INFO', :item, :loc, 'TYP action', 'OPEN')",
        id=message_id, tenant=tenant, plan=plan_id, suggestion=suggestion_id, item=item1, loc=location1,
    )

    # --- procurement (V-15) + vendor reused by consignment (V-19) ----------------------------
    vendor_id, po_id, po_line_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    receipt_id, receipt_line_id = uuid.uuid4(), uuid.uuid4()
    bill_id, bill_line_id = uuid.uuid4(), uuid.uuid4()
    await _sql(
        db_session,
        "INSERT INTO procurement.vendor (id, tenant_id, vendor_number, name, currency_code) "
        "VALUES (:id, :tenant, :number, 'Typed Vendor', 'USD')",
        id=vendor_id, tenant=tenant, number=f"TYP-V-{uuid.uuid4().hex[:6]}",
    )
    await _sql(
        db_session,
        "INSERT INTO procurement.purchase_order "
        "(id, tenant_id, document_number, transaction_date, vendor_id, po_type, status, currency_code, "
        " exchange_rate, subtotal, total, ship_to_location_id) "
        "VALUES (:id, :tenant, :doc, '2026-11-04', :vendor, 'STANDARD', 'APPROVED', 'USD', 1, 50, 50, :loc)",
        id=po_id, tenant=tenant, doc=f"TYP-PO-{uuid.uuid4().hex[:6]}", vendor=vendor_id, loc=location1,
    )
    await _sql(
        db_session,
        "INSERT INTO procurement.purchase_order_line "
        "(id, tenant_id, purchase_order_id, line_number, item_id, qty_ordered, qty_received, "
        " qty_billed, qty_returned, qty_cancelled, unit_price, currency_code) "
        "VALUES (:id, :tenant, :po, 1, :item, 5, 2, 1, 0, 0, 10, 'USD')",
        id=po_line_id, tenant=tenant, po=po_id, item=item1,
    )
    await _sql(
        db_session,
        "INSERT INTO procurement.item_receipt "
        "(id, tenant_id, document_number, purchase_order_id, vendor_id, receipt_type, status, "
        " currency_code, exchange_rate, deferred_posting) "
        "VALUES (:id, :tenant, :doc, :po, :vendor, 'PO', 'POSTED', 'USD', 1, false)",
        id=receipt_id, tenant=tenant, doc=f"TYP-IR-{uuid.uuid4().hex[:6]}", po=po_id, vendor=vendor_id,
    )
    await _sql(
        db_session,
        "INSERT INTO procurement.item_receipt_line "
        "(id, tenant_id, item_receipt_id, line_number, purchase_order_line_id, item_id, qty_expected, "
        " qty_received, unit_cost, currency_code, exchange_rate) "
        "VALUES (:id, :tenant, :receipt, 1, :po_line, :item, 5, 2, 10, 'USD', 1)",
        id=receipt_line_id, tenant=tenant, receipt=receipt_id, po_line=po_line_id, item=item1,
    )
    await _sql(
        db_session,
        "INSERT INTO procurement.vendor_bill "
        "(id, tenant_id, document_number, vendor_id, vendor_bill_number, transaction_date, status, "
        " currency_code, exchange_rate, subtotal, total, amount_paid) "
        "VALUES (:id, :tenant, :doc, :vendor, :bill_number, '2026-11-05', 'OPEN', 'USD', 1, 10, 10, 0)",
        id=bill_id, tenant=tenant, doc=f"TYP-VB-{uuid.uuid4().hex[:6]}", vendor=vendor_id,
        bill_number=f"TYP-BN-{uuid.uuid4().hex[:6]}",
    )
    await _sql(
        db_session,
        "INSERT INTO procurement.vendor_bill_line "
        "(id, tenant_id, vendor_bill_id, line_number, item_id, qty, unit_price, amount, "
        " purchase_order_line_id, is_landed_cost) "
        "VALUES (:id, :tenant, :bill, 1, :item, 1, 10, 10, :po_line, false)",
        id=bill_line_id, tenant=tenant, bill=bill_id, item=item1, po_line=po_line_id,
    )

    # --- manufacturing (V-16) ------------------------------------------------------------------
    uom_type_id, uom_id, assembly_item_id, work_order_id = (
        uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4(),
    )
    work_order_line_id, component_id, wip_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    await _sql(
        db_session,
        "INSERT INTO item_master.uom_type (id, tenant_id, name, code) VALUES (:id, :tenant, 'Unit', :code)",
        id=uom_type_id, tenant=tenant, code=f"TYP-UT-{uuid.uuid4().hex[:6]}",
    )
    await _sql(
        db_session,
        "INSERT INTO item_master.uom "
        "(id, tenant_id, uom_type_id, code, name, conversion_factor, is_base, rounding_precision, is_active) "
        "VALUES (:id, :tenant, :type, :code, 'Each', 1, true, 0, true)",
        id=uom_id, tenant=tenant, type=uom_type_id, code=f"TYP-EA-{uuid.uuid4().hex[:6]}",
    )
    await _sql(
        db_session,
        "INSERT INTO manufacturing.assembly_item "
        "(id, tenant_id, item_id, assembly_type, revision_control, build_cost) "
        "VALUES (:id, :tenant, :item, 'STANDARD', 'NONE', 0)",
        id=assembly_item_id, tenant=tenant, item=item1,
    )
    await _sql(
        db_session,
        "INSERT INTO manufacturing.work_order "
        "(id, tenant_id, document_number, transaction_date, status, assembly_item_id, wo_type, "
        " qty_ordered, qty_built, qty_scrapped, uom_id, start_date, end_date, wip_location_id) "
        "VALUES (:id, :tenant, :doc, '2026-11-05', 'RELEASED', :assembly, 'STANDARD', 5, 0, 0, "
        " :uom, '2026-11-05', '2026-11-10', :loc)",
        id=work_order_id, tenant=tenant, doc=f"TYP-WO-{uuid.uuid4().hex[:6]}",
        assembly=assembly_item_id, uom=uom_id, loc=location1,
    )
    await _sql(
        db_session,
        "INSERT INTO manufacturing.work_order_line "
        "(id, tenant_id, work_order_id, line_number, assembly_item_id, qty_ordered, qty_built, "
        " qty_scrapped, uom_id, due_date, status) "
        "VALUES (:id, :tenant, :wo, 1, :assembly, 5, 0, 0, :uom, '2026-11-10', 'RELEASED')",
        id=work_order_line_id, tenant=tenant, wo=work_order_id, assembly=assembly_item_id, uom=uom_id,
    )
    await _sql(
        db_session,
        "INSERT INTO manufacturing.work_order_component "
        "(id, tenant_id, work_order_line_id, line_number, component_item_id, qty_required, "
        " qty_issued, qty_committed, uom_id, is_phantom) "
        "VALUES (:id, :tenant, :line, 1, :component, 3, 1, 0, :uom, false)",
        id=component_id, tenant=tenant, line=work_order_line_id, component=item2, uom=uom_id,
    )
    await _sql(
        db_session,
        "INSERT INTO manufacturing.work_order_wip_balance "
        "(id, tenant_id, work_order_id, qty_issued, value_issued, qty_completed, value_completed, "
        " wip_value, status) "
        "VALUES (:id, :tenant, :wo, 2, 20, 0, 0, 20, 'OPEN')",
        id=wip_id, tenant=tenant, wo=work_order_id,
    )

    # --- lot expiry (V-17) --------------------------------------------------------------------
    lot_id = uuid.uuid4()
    await _sql(
        db_session,
        "INSERT INTO traceability.lot "
        "(id, tenant_id, item_id, lot_number, manufacture_date, expiry_date, is_active) "
        "VALUES (:id, :tenant, :item, 'TYP-LOT-1', '2026-11-01', '2026-12-31', true)",
        id=lot_id, tenant=tenant, item=item1,
    )
    await _sql(
        db_session,
        "INSERT INTO inventory_ledger.inventory_balance_lot "
        "(id, tenant_id, item_id, location_id, lot_id, inventory_status_id, ownership, qty_on_hand) "
        "VALUES (:id, :tenant, :item, :loc, :lot, :status, 'OWNED', 2)",
        id=uuid.uuid4(), tenant=tenant, item=item1, loc=location1, lot=lot_id, status=status,
    )

    # --- serial history (V-18) ----------------------------------------------------------------
    serial_id = uuid.uuid4()
    await _sql(
        db_session,
        "INSERT INTO traceability.serial_number "
        "(id, tenant_id, item_id, serial_number, state, ownership, current_location_id, current_status_id) "
        "VALUES (:id, :tenant, :item, 'TYP-SN-1', 'AVAILABLE', 'OWNED', :loc, :status)",
        id=serial_id, tenant=tenant, item=item1, loc=location1, status=status,
    )
    await _sql(
        db_session,
        "INSERT INTO traceability.serial_number_history "
        "(id, tenant_id, serial_id, event, from_location_id, to_location_id, to_status_id, ownership, occurred_at) "
        "VALUES (:id, :tenant, :serial, 'RECEIVED', NULL, :loc, :status, 'OWNED', :occurred_at)",
        id=uuid.uuid4(), tenant=tenant, serial=serial_id, loc=location1, status=status,
        occurred_at=datetime.now(UTC) - timedelta(hours=1),
    )

    # --- consigned balance (V-19) -------------------------------------------------------------
    consigned_status_id = uuid.uuid4()
    await _sql(
        db_session,
        "INSERT INTO traceability.inventory_status "
        "(id, tenant_id, code, name, is_available_for_allocation, is_committable, is_sellable, "
        " is_consigned, is_default, is_system, is_active) "
        "VALUES (:id, :tenant, :code, 'Consigned', true, true, true, true, false, false, true)",
        id=consigned_status_id, tenant=tenant, code=f"TYP-CONS-{uuid.uuid4().hex[:6]}",
    )
    agreement_id = uuid.uuid4()
    await _sql(
        db_session,
        "INSERT INTO consigned.consignment_agreement "
        "(id, tenant_id, agreement_number, vendor_id, status, start_date, payment_trigger, currency_code) "
        "VALUES (:id, :tenant, :number, :vendor, 'ACTIVE', '2026-11-01', 'ON_SALE', 'USD')",
        id=agreement_id, tenant=tenant, number=f"TYP-CA-{uuid.uuid4().hex[:6]}", vendor=vendor_id,
    )
    await _sql(
        db_session,
        "INSERT INTO consigned.consignment_agreement_item "
        "(id, tenant_id, consignment_agreement_id, item_id, location_id, consigned_status_id, "
        " owned_status_id, unit_cost, min_qty, is_active) "
        "VALUES (:id, :tenant, :agreement, :item, :loc, :consigned, :owned, 10, 0, true)",
        id=uuid.uuid4(), tenant=tenant, agreement=agreement_id, item=item1, loc=location1,
        consigned=consigned_status_id, owned=status,
    )
    await _sql(
        db_session,
        "INSERT INTO inventory_ledger.inventory_balance "
        "(id, tenant_id, item_id, location_id, inventory_status_id, ownership, qty_class, "
        " qty_on_hand, qty_committed, qty_on_order, qty_backordered, value_base) "
        "VALUES (:id, :tenant, :item, :loc, :status, 'CONSIGNED', 'ON_HAND', 3, 0, 0, 0, 30)",
        id=consigned_balance_id, tenant=tenant, item=item1, loc=location1, status=consigned_status_id,
    )

    # --- quality inspection (V-20) ------------------------------------------------------------
    inspection_id = uuid.uuid4()
    now = datetime.now(UTC)
    await _sql(
        db_session,
        "INSERT INTO quality.inspection "
        "(id, tenant_id, inspection_number, source_entity_type, source_entity_id, item_id, location_id, "
        " status, inspector_id, started_at, completed_at, disposition, result_summary) "
        "VALUES (:id, :tenant, 'TYP-QI-1', 'RECEIPT', :source, :item, :loc, 'PASSED', :inspector, "
        " :started, :completed, 'ACCEPT', CAST(:summary AS jsonb))",
        id=inspection_id, tenant=tenant, source=receipt_id, item=item1, loc=location1,
        inspector=user, started=now - timedelta(hours=2), completed=now - timedelta(hours=1),
        summary=json.dumps({"rows": 1, "passed": 1, "failed": 0}),
    )
    await _sql(
        db_session,
        "INSERT INTO quality.inspection_result "
        "(id, tenant_id, inspection_id, sequence, characteristic, measured_value_number, is_pass) "
        "VALUES (:id, :tenant, :inspection, 1, 'weight', 5, true)",
        id=uuid.uuid4(), tenant=tenant, inspection=inspection_id,
    )

    # --- available-to-build pass-through (V-21) ----------------------------------------------
    await emit(
        db_session,
        event_type="available_to_build.calculated",
        tenant_id=str(tenant),
        aggregate_type="ASSEMBLY_ITEM",
        aggregate_id=str(assembly_item_id),
        payload={
            "tenant_id": str(tenant), "item_id": str(item1),
            "assembly_item_id": str(item1), "location_id": str(location1),
            "level_mode": "ALL_LEVELS", "basis": "ON_HAND", "as_of": "2026-11-05T00:00:00+00:00",
            "buildable_qty": "9",
            "limiting_component": {"component_item_id": str(item2), "available": "12", "qty_per": "2"},
            "limiting_component_id": str(item2), "qty_per_component": "2",
            "available_component_qty": "12", "per_level": [{"level": 1, "components": []}],
            "policy_version": "atb-v1", "input_hash": "typ-hash", "degraded": False,
        },
    )

    # --- external revenue feed rows (V-22/V-23 + V-12 real revenue_base) ------------------------
    revenue_sql = (
        "INSERT INTO reporting.revenue_transaction "
        "(id, tenant_id, transaction_number, line_number, transaction_date, item_id, location_id, "
        " quantity_sold, sales_price, total_revenue, currency_code, external_ref, created_at, "
        " updated_at, version) "
        "VALUES (:id, :tenant, 'TYP-RV-1', :line, '2026-11-10', :item, :loc, :qty, 15, :total, "
        " 'USD', :ext, now(), now(), 1)"
    )
    await _sql(
        db_session, revenue_sql, id=uuid.uuid4(), tenant=tenant, line=1, item=item2, loc=location1,
        qty=2, total=30, ext="TYP-EXT-1",
    )
    await _sql(
        db_session, revenue_sql, id=uuid.uuid4(), tenant=tenant, line=2, item=item2, loc=location1,
        qty=1, total=15, ext=None,
    )

    refreshed = await refresh_materialized_views(db_session, concurrent=False)
    assert {row["view_name"] for row in refreshed if row["refreshed"]} >= {
        "v_inventory_valuation_detail", "v_inventory_turnover_inputs",
        "v_inventory_profitability_inputs", "v_manufacturing_workbench", "v_available_to_build",
    }
    return {
        "tenant_id": tenant, "item1": item1, "item2": item2, "item2_number": item2_number,
        "location1": location1, "location2": location2, "location3": location3,
        "location4": location4, "status": status, "commit1": commit1, "commit2": commit2,
        "negative_balance_id": negative_balance_id, "consigned_balance_id": consigned_balance_id,
        "lot_id": lot_id, "serial_id": serial_id, "agreement_id": agreement_id,
        "vendor_id": vendor_id, "work_order_id": work_order_id, "inspection_id": inspection_id,
        "po_id": po_id, "bill_id": bill_id, "item_cost_id": item_cost_id, "layer_id": layer_id,
    }


def _pg_kind(column: str, pg_type: str) -> str:
    mapping = {
        "uuid": "uuid", "text": "text", "date": "date", "timestamp with time zone": "timestamptz",
        "boolean": "bool", "integer": "int", "bigint": "int", "numeric(38,12)": "decimal12",
        "numeric": "numeric",
    }
    if pg_type == "jsonb":
        return "jsonb_list" if column == "per_level" else "jsonb_dict"
    return mapping[pg_type]


def _check_value_kind(view: str, column: str, kind: str, value) -> None:
    if value is None:
        return
    if kind == "uuid":
        assert isinstance(value, str) and str(uuid.UUID(value)) == value, (view, column, value)
    elif kind == "text":
        assert isinstance(value, str), (view, column, value)
    elif kind == "date":
        assert isinstance(value, str) and date.fromisoformat(value).isoformat() == value, (view, column, value)
    elif kind == "timestamptz":
        assert isinstance(value, str) and value.endswith("+00:00"), (view, column, value)
        assert datetime.fromisoformat(value).tzinfo is not None, (view, column, value)
    elif kind == "bool":
        assert isinstance(value, bool), (view, column, value)
    elif kind == "int":
        assert isinstance(value, int) and not isinstance(value, bool), (view, column, value)
    elif kind == "decimal12":
        assert isinstance(value, str) and _DEC12.match(value), (view, column, value)
    elif kind == "numeric":
        assert isinstance(value, str) and _NUMERIC.match(value) and "e" not in value.lower(), (
            view, column, value,
        )
    elif kind == "jsonb_list":
        assert isinstance(value, list), (view, column, value)
    elif kind == "jsonb_dict":
        assert isinstance(value, dict), (view, column, value)
    else:  # pragma: no cover - the static test mapping covers all kinds
        raise AssertionError((view, column, kind))


# --------------------------------------------------------------------------- all view endpoints
async def test_all_remaining_view_endpoints_return_typed_real_rows(db_session, world, reporting_client_for) -> None:
    facts = await _seed_reporting_rows(db_session, world)
    tenant_id = str(facts["tenant_id"])
    # Live view columns from pg_attribute (materialised views included) for all 20 remaining views.
    live: dict[str, list[tuple[str, str]]] = {}
    rows = await db_session.execute(text(
        "SELECT c.relname, a.attname, format_type(a.atttypid, a.atttypmod) "
        "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
        "JOIN pg_attribute a ON a.attrelid = c.oid "
        "WHERE n.nspname = 'reporting' AND c.relkind IN ('v', 'm') AND a.attnum > 0 AND NOT a.attisdropped "
        "ORDER BY c.relname, a.attnum"
    ))
    for view, column, pg_type in rows.all():
        live.setdefault(str(view), []).append((str(column), str(pg_type)))
    assert set(live) == set(rpt.TYPED_VIEW_MODELS)

    for view in REMAINING_MODELS:
        row_cls = REMAINING_MODELS[view][0]
        assert list(row_cls.model_fields) == [name for name, _ in live[view]], view

    async with reporting_client_for(tenant_id=tenant_id) as client:
        for view, endpoints in VIEW_ENDPOINTS.items():
            row_cls = REMAINING_MODELS[view][0]
            kinds = {column: _pg_kind(column, pg_type) for column, pg_type in live[view]}
            for path in endpoints:
                response = await client.get(f"/api/v1{path}")
                assert response.status_code == 200, (path, response.text)
                body = response.json()
                assert set(body) == {"items", "next_cursor", "freshness"}, path
                assert body["freshness"]["view_name"] == view, path
                assert body["items"], f"{path}: expected a real seeded row"
                for item in body["items"]:
                    assert set(item) == set(row_cls.model_fields), path
                    for column, value in item.items():
                        _check_value_kind(view, column, kinds[column], value)
                # fields= projection still emits exactly the requested keys (no null padding).
                sample = body["items"][0]
                requested = list(row_cls.model_fields)[:3]
                projected = await client.get(
                    f"/api/v1{path}", params={"fields": ",".join(requested)}
                )
                assert projected.status_code == 200, (path, projected.text)
                for item in projected.json()["items"]:
                    assert set(item) == set(requested), (path, set(item))
                for key in requested:
                    assert projected.json()["items"][0][key] == sample[key], (path, key)
                unknown = await client.get(f"/api/v1{path}", params={"fields": "not_a_column"})
                assert unknown.status_code == 422 and unknown.json()["code"] == "REPORT_FIELD_NOT_ALLOWED", path

        # Cost/read scopes are preserved per typed route (read-only principal on cost reports -> 403).
        async with reporting_client_for(
            tenant_id=tenant_id, scopes=frozenset({"reporting.read"})
        ) as read_only:
            for path in ("/reports/inventory-valuation", "/reports/turnover", "/reports/profitability"):
                denied = await read_only.get(f"/api/v1{path}")
                assert denied.status_code == 403 and denied.json()["code"] == "FORBIDDEN_SCOPE", path
            allowed = await read_only.get("/api/v1/reports/inventory-snapshot")
            assert allowed.status_code == 200, allowed.text
            assert allowed.json()["items"]

        # Tenant isolation: another tenant sees no rows on typed endpoints.
        async with reporting_client_for(tenant_id=str(uuid.uuid4())) as other:
            for path in ("/inventory/balances/search", "/reports/inventory-valuation",
                         "/reports/purchase-history", "/reports/available-to-build"):
                empty = await other.get(f"/api/v1{path}")
                assert empty.status_code == 200 and empty.json()["items"] == [], path


async def test_typed_row_field_values_and_projection_on_real_rows(db_session, world, reporting_client_for) -> None:
    facts = await _seed_reporting_rows(db_session, world)
    tenant_id = str(facts["tenant_id"])
    async with reporting_client_for(tenant_id=tenant_id) as client:
        # V-02: fixed 12dp decimals, numeric zero ("0", no scientific notation), UUIDs, +00:00 timestamp.
        balances = (await client.get("/api/v1/inventory/balances/search")).json()["items"]
        by_key = {(row["item_id"], row["location_id"], row["ownership"]): row for row in balances}
        owned = by_key[(str(facts["item1"]), str(facts["location1"]), "OWNED")]
        assert owned["item_number"] == world["item_number"]
        assert owned["qty_on_hand"] == "10.000000000000"
        assert owned["value_base"] == "100.000000000000"
        assert owned["qty_available"] == "10.000000000000"
        assert owned["in_transit"] == "0"  # unconstrained numeric: non-scientific, scale 0
        assert owned["last_ledger_sequence"] == 1 and owned["last_posting_at"].endswith("+00:00")
        assert owned["status_code"] == "AVAILABLE" and owned["location_code"].startswith("TYPD-WH-")
        projected = (await client.get(
            "/api/v1/inventory/balances/search",
            params={"fields": "item_id,in_transit,qty_on_hand,last_posting_at"},
        )).json()["items"]
        assert set(projected[0]) == {"item_id", "in_transit", "qty_on_hand", "last_posting_at"}
        assert projected[0]["qty_on_hand"].endswith("000000000000")

        # V-06: the negative balance row.
        negatives = (await client.get("/api/v1/reports/negative-inventory")).json()["items"]
        assert len(negatives) == 1
        assert negatives[0]["item_id"] == str(facts["item2"])
        assert negatives[0]["qty_on_hand"] == "-2.000000000000"
        assert negatives[0]["value_base"] == "-20.000000000000"
        assert negatives[0]["estimated_negative"] is True

        # V-10: activity detail rows from the real ledger postings (typed decimals/dates).
        activity = (await client.get("/api/v1/reports/inventory-activity")).json()["items"]
        assert len(activity) >= 4
        assert set(activity[0]) == set(rpt.InventoryActivityDetailRow.model_fields)
        assert all(row["transaction_date"].startswith("2026-11-") for row in activity)
        assert all(row["qty_delta"].endswith("000000000000") for row in activity)
        details = (await client.get("/api/v1/inventory/details/search")).json()
        assert len(details["items"]) == len(activity)
        assert {row["detail_id"] for row in details["items"]} == {row["detail_id"] for row in activity}
        projected = (await client.get(
            "/api/v1/reports/inventory-activity",
            params={"fields": "detail_id,qty_positive,qty_negative"},
        )).json()["items"]
        assert set(projected[0]) == {"detail_id", "qty_positive", "qty_negative"}

        # V-07/V-08/V-09: commitment rows and the typed integer/date/numeric columns.
        commitments = (await client.get("/api/v1/reports/open-commitments")).json()["items"]
        assert {row["commitment_id"] for row in commitments} == {str(facts["commit1"]), str(facts["commit2"])}
        c1 = next(row for row in commitments if row["commitment_id"] == str(facts["commit1"]))
        assert c1["qty_committed"] == "5.000000000000" and c1["qty_open"] == "4.000000000000"
        assert c1["required_by_date"] == "2026-11-25" and c1["priority"] == 100
        assert c1["committed_at"].endswith("+00:00") and c1["external_ref"] == "EXT-C1"
        backorders = (await client.get("/api/v1/reports/backorders")).json()["items"]
        assert [row["commitment_id"] for row in backorders] == [str(facts["commit1"])]
        assert backorders[0]["qty_backordered"] == "2.000000000000"
        assert isinstance(backorders[0]["days_overdue"], int)
        pending = (await client.get("/api/v1/reports/pending-fulfillment")).json()["items"]
        assert len(pending) == 2
        pending_by_id = {row["commitment_id"]: row for row in pending}
        assert pending_by_id[str(facts["commit1"])]["qty_pending"] == "4.000000000000"
        assert pending_by_id[str(facts["commit2"])]["qty_pending"] == "2.000000000000"
        assert isinstance(pending_by_id[str(facts["commit1"])]["days_pending"], int)

        # Cursor paging works on a typed non-stock-ledger view (open-commitments, order key commitment_id).
        first = await client.get("/api/v1/reports/open-commitments", params={"limit": "1"})
        assert len(first.json()["items"]) == 1 and first.json()["next_cursor"]
        second = await client.get(
            "/api/v1/reports/open-commitments",
            params={"limit": "1", "cursor": first.json()["next_cursor"]},
        )
        assert len(second.json()["items"]) == 1 and second.json()["next_cursor"] is None
        assert {first.json()["items"][0]["commitment_id"], second.json()["items"][0]["commitment_id"]} == {
            str(facts["commit1"]), str(facts["commit2"]),
        }

        # V-03/V-04: costing aggregates and layer rows (typed booleans / decimals).
        valuation = (await client.get("/api/v1/reports/inventory-valuation")).json()["items"]
        row = next(row for row in valuation if row["item_id"] == str(facts["item2"]))
        assert row["qty_on_hand"] == "5.000000000000" and row["avg_cost"] == "10.000000000000"
        assert row["standard_cost"] == "10.000000000000" and row["value_base"] == "50.000000000000"
        assert row["cost_provisional"] is False and row["status"] == "CURRENT"
        layers = (await client.get("/api/v1/reports/inventory-valuation-detail")).json()["items"]
        assert len(layers) == 1 and layers[0]["layer_id"] == str(facts["layer_id"])
        assert layers[0]["layer_date"] == "2026-11-05" and layers[0]["layer_seq"] == 1
        assert layers[0]["estimated"] is False and layers[0]["status"] == "OPEN"

        # V-11/V-12: turnover + profitability; revenue_base is real revenue from the external feed
        # (two lines of TYP-RV-1 for item2@location1: 2*15 + 1*15 = 45; COGS = 10; margin = 35).
        turnover = (await client.get("/api/v1/reports/turnover")).json()["items"]
        assert len(turnover) == 1
        assert turnover[0]["period_start"] == "2026-11-01" and turnover[0]["period_end"] == "2026-11-30"
        assert Decimal(turnover[0]["cogs"]) == Decimal("10")
        assert Decimal(turnover[0]["qty_delta"]) == Decimal("4")
        assert turnover[0]["entry_count"] == 2
        assert turnover[0]["location_id"] == str(facts["location1"])
        assert turnover[0]["location_code"].startswith("TYPD-WH-")
        assert turnover[0]["class_ref"] is None and turnover[0]["department_ref"] is None
        assert turnover[0]["subsidiary_ref"] is None
        profitability = (await client.get("/api/v1/reports/profitability")).json()["items"]
        assert len(profitability) == 1
        assert profitability[0]["revenue_base"] == "45.000000000000"
        assert Decimal(profitability[0]["cogs_base"]) == Decimal("10")
        assert Decimal(profitability[0]["gross_margin"]) == Decimal("35")
        assert profitability[0]["period_end"] == "2026-11-30"
        assert profitability[0]["location_id"] == str(facts["location1"])
        assert profitability[0]["location_code"].startswith("TYPD-WH-")
        assert profitability[0]["category_id"] is None

        # V-13/V-14: ATP + planning workbench typed rows.
        atp = (await client.get("/api/v1/reports/atp-workbench")).json()["items"]
        assert len(atp) == 1
        assert atp[0]["method"] == "DISCRETE_ATP" and atp[0]["bucket_date"] == "2026-11-20"
        assert atp[0]["projected_available"] == "8.000000000000" and atp[0]["shortage_qty"] == "2.000000000000"
        assert atp[0]["last_rebuilt_at"].endswith("+00:00")
        planning = (await client.get("/api/v1/reports/planning-workbench")).json()["items"]
        assert len(planning) == 1
        assert planning[0]["action_type"] == "CREATE_PO" and planning[0]["priority"] == 100
        assert planning[0]["action_message_id"] and planning[0]["message_type"] == "SHORTAGE"
        assert planning[0]["severity"] == "INFO" and planning[0]["action_message"] == "TYP action"
        projected = (await client.get(
            "/api/v1/reports/planning-workbench", params={"fields": "suggestion_id,qty,action_message"},
        )).json()["items"]
        assert set(projected[0]) == {"suggestion_id", "qty", "action_message"}

        # V-15: purchase history with coalesced receipt/bill amounts (unconstrained numeric).
        purchases = (await client.get("/api/v1/reports/purchase-history")).json()["items"]
        assert len(purchases) == 1
        purchase = purchases[0]
        assert purchase["purchase_order_id"] == str(facts["po_id"])
        assert purchase["vendor_name"] == "Typed Vendor" and purchase["document_number"].startswith("TYP-PO-")
        assert purchase["qty_ordered"] == "5.000000000000"
        assert Decimal(purchase["qty_received"]) == Decimal("2")
        assert Decimal(purchase["amount_received_base"]) == Decimal("20")
        assert Decimal(purchase["qty_billed"]) == Decimal("1")
        assert Decimal(purchase["amount_billed_base"]) == Decimal("10")
        assert purchase["unit_price"] == "10.000000000000" and purchase["currency_code"] == "USD"
        assert purchase["location_id"] == str(facts["location1"])
        assert purchase["location_code"].startswith("TYPD-WH-")
        projected = (await client.get(
            "/api/v1/reports/purchase-history",
            params={"fields": "purchase_order_id,qty_received,amount_billed_base"},
        )).json()["items"]
        assert set(projected[0]) == {"purchase_order_id", "qty_received", "amount_billed_base"}

        # V-16: manufacturing workbench (shortage from component, WIP value, dates/uom).
        wip = (await client.get("/api/v1/reports/manufacturing-workbench")).json()["items"]
        assert len(wip) == 1
        work_order = wip[0]
        assert work_order["work_order_id"] == str(facts["work_order_id"])
        assert work_order["status"] == "RELEASED" and work_order["wo_type"] == "STANDARD"
        assert work_order["qty_ordered"] == "5.000000000000" and work_order["qty_built"] == "0.000000000000"
        assert Decimal(work_order["shortage_qty"]) == Decimal("2")
        assert work_order["wip_value"] == "20.000000000000"
        assert work_order["start_date"] == "2026-11-05" and work_order["end_date"] == "2026-11-10"
        assert work_order["location_id"] == str(facts["location1"])
        assert work_order["location_code"].startswith("TYPD-WH-")

        # V-17: lot expiry (bool is_active, date expiry, lot balance projection).
        lots = (await client.get("/api/v1/reports/lot-expiry")).json()["items"]
        assert len(lots) == 1
        assert lots[0]["lot_id"] == str(facts["lot_id"]) and lots[0]["lot_number"] == "TYP-LOT-1"
        assert lots[0]["expiry_date"] == "2026-12-31" and lots[0]["is_active"] is True
        assert lots[0]["qty_on_hand"] == "2.000000000000"

        # V-18: serial history (timestamptz, uuid refs, location codes).
        history = (await client.get("/api/v1/reports/serial-history")).json()["items"]
        assert len(history) == 1
        assert history[0]["serial_id"] == str(facts["serial_id"]) and history[0]["event"] == "RECEIVED"
        assert history[0]["occurred_at"].endswith("+00:00")
        assert history[0]["to_location_id"] == str(facts["location1"])
        assert history[0]["from_location_id"] is None
        assert history[0]["location_id"] == str(facts["location1"])
        assert history[0]["class_ref"] is None and history[0]["department_ref"] is None
        assert history[0]["subsidiary_ref"] is None

        # V-19: consigned balance with agreement/vendor join.
        consigned = (await client.get("/api/v1/reports/consigned-balance")).json()["items"]
        assert len(consigned) == 1
        assert consigned[0]["agreement_id"] == str(facts["agreement_id"])
        assert consigned[0]["vendor_id"] == str(facts["vendor_id"])
        assert consigned[0]["vendor_name"] == "Typed Vendor"
        assert consigned[0]["qty_consigned"] == "3.000000000000"
        assert consigned[0]["value_consigned"] == "30.000000000000"

        # V-20: quality inspections (jsonb dict result_summary, timestamptz, bigint count).
        inspections = (await client.get("/api/v1/reports/quality-inspections")).json()["items"]
        assert len(inspections) == 1
        inspection = inspections[0]
        assert inspection["inspection_id"] == str(facts["inspection_id"])
        assert inspection["status"] == "PASSED" and inspection["disposition"] == "ACCEPT"
        assert inspection["started_at"].endswith("+00:00") and inspection["completed_at"].endswith("+00:00")
        assert inspection["result_summary"] == {"rows": 1, "passed": 1, "failed": 0}
        assert inspection["result_count"] == 1
        projected = (await client.get(
            "/api/v1/reports/quality-inspections", params={"fields": "inspection_id,result_summary,result_count"},
        )).json()["items"]
        assert set(projected[0]) == {"inspection_id", "result_summary", "result_count"}

        # V-21: ATB pass-through (jsonb list per_level, unconstrained numeric, timestamptz, bool).
        atb = (await client.get("/api/v1/reports/available-to-build")).json()["items"]
        assert len(atb) == 1
        row = atb[0]
        assert row["assembly_item"] == str(facts["item1"]) and row["location_id"] == str(facts["location1"])
        assert Decimal(row["buildable_qty"]) == Decimal("9")
        assert row["per_level"] == [{"level": 1, "components": []}]
        # Unconstrained numeric inputs from the ATB payload keep their source scale ("2", "12").
        assert Decimal(row["qty_per_component"]) == Decimal("2")
        assert Decimal(row["available_component_qty"]) == Decimal("12")
        assert row["degraded"] is False and row["input_hash"] == "typ-hash"
        assert row["as_of"].endswith("+00:00") and row["policy_version"] == "atb-v1"
        projected = (await client.get(
            "/api/v1/reports/available-to-build", params={"fields": "assembly_item,per_level,degraded"},
        )).json()["items"]
        assert set(projected[0]) == {"assembly_item", "per_level", "degraded"}
        assert projected[0]["per_level"] == [{"level": 1, "components": []}]

        # Filters still work on a typed non-stock-ledger report.
        filtered = await client.get(
            "/api/v1/reports/inventory-valuation", params={"item_id": str(facts["item2"])}
        )
        assert [row["item_id"] for row in filtered.json()["items"]] == [str(facts["item2"])]
        none = await client.get("/api/v1/reports/inventory-valuation", params={"item_id": str(uuid.uuid4())})
        assert none.status_code == 200 and none.json()["items"] == []


# --------------------------------------------------------------------------- summary export
async def test_summary_export_json_csv_filters_paging_and_scopes(db_session, world, reporting_client_for) -> None:
    facts = await _seed_reporting_rows(db_session, world)
    tenant_id = str(facts["tenant_id"])
    base = {"date_from": PERIOD_FROM, "date_to": PERIOD_TO}
    async with reporting_client_for(tenant_id=tenant_id) as client:
        catalogue = await client.get("/api/v1/reports")
        assert catalogue.status_code == 200
        derived = catalogue.json()["derived"]
        assert len(derived) == 1
        assert derived[0]["path"] == "/api/v1/reports/stock-ledger-summary"
        assert derived[0]["exportable"] is True
        assert derived[0]["export_path"] == "/api/v1/reports/stock-ledger-summary/export"
        assert catalogue.json()["total"] == 23 and len(catalogue.json()["items"]) == 23

        summary = await client.get("/api/v1/reports/stock-ledger-summary", params=base)
        assert summary.status_code == 200, summary.text
        summary_body = summary.json()
        assert summary_body["items"], "expected seeded summary rows"

        # JSON export == the summary page (same typed serialization), except the computed as_of instant.
        exported = await client.get(
            "/api/v1/reports/stock-ledger-summary/export", params=base | {"format": "json"}
        )
        assert exported.status_code == 200, exported.text
        assert exported.headers["content-type"].startswith("application/json")
        export_body = exported.json()
        assert set(export_body) == {
            "items", "next_cursor", "freshness", "as_of", "date_from", "date_to", "currency_code",
        }
        assert export_body["items"] == summary_body["items"]
        for key in ("next_cursor", "freshness", "date_from", "date_to", "currency_code"):
            assert export_body[key] == summary_body[key], key
        assert export_body["as_of"].endswith("Z") and summary_body["as_of"].endswith("Z")
        assert export_body["currency_code"] == "USD"
        assert all(
            row["receipts_qty"].endswith("000000000000") for row in export_body["items"]
        )

        # CSV export: typed row column order, JSON-safe cell values (null -> empty), same rows.
        csv_response = await client.get(
            "/api/v1/reports/stock-ledger-summary/export", params=base | {"format": "csv"}
        )
        assert csv_response.status_code == 200, csv_response.text
        assert csv_response.headers["content-type"].startswith("text/csv")
        csv_rows = list(csv.DictReader(io.StringIO(csv_response.text)))
        assert len(csv_rows) == len(summary_body["items"])
        assert list(csv_rows[0]) == list(rpt.StockLedgerSummaryRow.model_fields)
        for csv_row, json_row in zip(csv_rows, export_body["items"], strict=True):
            for column in rpt.StockLedgerSummaryRow.model_fields:
                expected = "" if json_row[column] is None else str(json_row[column])
                assert csv_row[column] == expected, column

        # Required date range + optional filters are honoured on the export route.
        expected_item2 = [row for row in summary_body["items"] if row["item_id"] == str(facts["item2"])]
        assert expected_item2 and all(row["class_ref"] is None for row in expected_item2)
        filtered = await client.get(
            "/api/v1/reports/stock-ledger-summary/export",
            params=base | {"format": "json", "item_id": str(facts["item2"])},
        )
        assert filtered.status_code == 200
        assert filtered.json()["items"] == expected_item2
        class_a = await client.get(
            "/api/v1/reports/stock-ledger-summary/export",
            params=base | {"format": "json", "class_ref": "CLASS-A"},
        )
        assert class_a.status_code == 200
        assert [row["class_ref"] for row in class_a.json()["items"]] == ["CLASS-A"] * len(class_a.json()["items"])
        assert class_a.json()["items"]
        wrong_class = await client.get(
            "/api/v1/reports/stock-ledger-summary/export",
            params=base | {"format": "json", "item_id": str(facts["item2"]), "class_ref": "CLASS-B"},
        )
        assert wrong_class.status_code == 200 and wrong_class.json()["items"] == []

        # Cursor/limit paging: limit=1 returns one row + next_cursor; following it covers all rows.
        first = await client.get(
            "/api/v1/reports/stock-ledger-summary/export", params=base | {"format": "json", "limit": "1"}
        )
        first_body = first.json()
        assert len(first_body["items"]) == 1 and first_body["next_cursor"]
        seen = [row["item_id"] + "|" + row["location_id"] for row in first_body["items"]]
        cursor = first_body["next_cursor"]
        for _ in range(20):
            if not cursor:
                break
            page = await client.get(
                "/api/v1/reports/stock-ledger-summary/export",
                params=base | {"format": "json", "limit": "1", "cursor": cursor},
            )
            assert page.status_code == 200, page.text
            payload = page.json()
            seen.extend(row["item_id"] + "|" + row["location_id"] for row in payload["items"])
            cursor = payload["next_cursor"]
        assert cursor is None
        assert len(seen) == len(set(seen)) == len(summary_body["items"])
        csv_limited = await client.get(
            "/api/v1/reports/stock-ledger-summary/export", params=base | {"format": "csv", "limit": "1"}
        )
        assert len(list(csv.DictReader(io.StringIO(csv_limited.text)))) == 1

        # Empty period: JSON envelope with no rows; CSV has no header/rows (generic export pattern).
        empty = await client.get(
            "/api/v1/reports/stock-ledger-summary/export",
            params={"date_from": "2026-10-01", "date_to": "2026-10-31", "format": "json"},
        )
        assert empty.status_code == 200 and empty.json()["items"] == []
        empty_csv = await client.get(
            "/api/v1/reports/stock-ledger-summary/export",
            params={"date_from": "2026-10-01", "date_to": "2026-10-31", "format": "csv"},
        )
        assert empty_csv.status_code == 200 and empty_csv.text == ""

        # Validation/error behaviour matches the summary report + existing export conventions.
        missing = await client.get("/api/v1/reports/stock-ledger-summary/export", params={"date_from": PERIOD_FROM})
        assert missing.status_code == 422 and missing.json()["code"] == "VALIDATION_ERROR"
        reversed_range = await client.get(
            "/api/v1/reports/stock-ledger-summary/export",
            params={"date_from": PERIOD_TO, "date_to": PERIOD_FROM},
        )
        assert reversed_range.status_code == 422 and reversed_range.json()["code"] == "REPORT_DATE_RANGE_INVALID"
        bad_owner = await client.get(
            "/api/v1/reports/stock-ledger-summary/export", params=base | {"ownership": "BOGUS"}
        )
        assert bad_owner.status_code == 422 and bad_owner.json()["code"] == "REPORT_FILTER_INVALID"
        bad_cursor = await client.get(
            "/api/v1/reports/stock-ledger-summary/export", params=base | {"cursor": "not-base64!"}
        )
        assert bad_cursor.status_code == 400 and bad_cursor.json()["code"] == "REPORT_CURSOR_INVALID"
        bad_format = await client.get(
            "/api/v1/reports/stock-ledger-summary/export", params=base | {"format": "xml"}
        )
        assert bad_format.status_code == 422 and bad_format.json()["code"] == "VALIDATION_ERROR"

        # Generic export route still serves the view reports and still 404s unknown report names.
        generic = await client.get("/api/v1/reports/stock-ledger/export", params={"format": "json", "limit": "2"})
        assert generic.status_code == 200 and "items" in generic.json()
        unknown = await client.get("/api/v1/reports/not-a-report/export")
        assert unknown.status_code == 404 and unknown.json()["code"] == "REPORT_NOT_FOUND"

    # Export scope: reporting.export is required (existing export pattern), independent of cost.view.
    async with reporting_client_for(
        tenant_id=tenant_id,
        scopes=frozenset({"reporting.read", "reporting.cost.view"}),
    ) as no_export:
        denied = await no_export.get("/api/v1/reports/stock-ledger-summary/export", params=base)
        assert denied.status_code == 403 and denied.json()["code"] == "FORBIDDEN_SCOPE"
        # The report itself works with cost.view.
        allowed = await no_export.get("/api/v1/reports/stock-ledger-summary", params=base)
        assert allowed.status_code == 200, allowed.text
    async with reporting_client_for(
        tenant_id=tenant_id,
        scopes=frozenset({"reporting.read", "reporting.export"}),
    ) as exporter:
        allowed_export = await exporter.get("/api/v1/reports/stock-ledger-summary/export", params=base)
        assert allowed_export.status_code == 200, allowed_export.text
        denied_report = await exporter.get("/api/v1/reports/stock-ledger-summary", params=base)
        assert denied_report.status_code == 403 and denied_report.json()["code"] == "FORBIDDEN_SCOPE"


# --------------------------------------------------------------------------- revenue (D-13/0044)
async def test_revenue_views_and_profitability_reflect_the_external_feed(
    db_session, world, reporting_client_for,
) -> None:
    facts = await _seed_reporting_rows(db_session, world)
    async with reporting_client_for(tenant_id=str(facts["tenant_id"])) as client:
        revenue = await client.get("/api/v1/reports/revenue")
        assert revenue.status_code == 200, revenue.text
        rows = revenue.json()["items"]
        assert len(rows) == 1
        assert rows[0]["item_id"] == str(facts["item2"])
        assert rows[0]["location_id"] == str(facts["location1"])
        assert rows[0]["period_start"] == "2026-11-01" and rows[0]["period_end"] == "2026-11-30"
        assert rows[0]["currency_code"] == "USD"
        assert Decimal(rows[0]["quantity_sold"]) == Decimal("3")
        assert Decimal(rows[0]["total_revenue"]) == Decimal("45")

        detail = await client.get("/api/v1/reports/revenue-detail")
        assert detail.status_code == 200, detail.text
        lines = detail.json()["items"]
        assert [(row["transaction_number"], row["line_number"]) for row in lines] == [
            ("TYP-RV-1", 1), ("TYP-RV-1", 2),
        ]
        assert [Decimal(row["quantity_sold"]) for row in lines] == [Decimal("2"), Decimal("1")]
        assert all(row["sales_price"] == "15.000000000000" for row in lines)
        assert lines[0]["external_ref"] == "TYP-EXT-1" and lines[1]["external_ref"] is None

        # Profitability has real revenue (no zero placeholder) for the matching item/location/month.
        profitability = await client.get("/api/v1/reports/profitability")
        assert profitability.status_code == 200
        profit_rows = profitability.json()["items"]
        assert len(profit_rows) == 1
        assert profit_rows[0]["revenue_base"] == "45.000000000000"
        assert Decimal(profit_rows[0]["gross_margin"]) == Decimal("35")
