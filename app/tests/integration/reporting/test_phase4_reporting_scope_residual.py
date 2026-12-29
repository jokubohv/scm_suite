"""D-13 reporting completeness: scoped dimensions on V-11/V-12/V-15/V-16/V-18, precedence, export, Revenue.

Runs on a disposable Postgres at repo head (``0044_reporting_completeness``). Seeds a four-location
hierarchy through the real ``LedgerService`` writer plus real base-table rows for V-11/V-12 (cost
entries linked to the receipt lines so location + line class/department/subsidiary are populated),
V-15 (PO ship-to location), V-16 (WO WIP location) and V-18 (serial history linked to the receipt
lines, rows at L1 and L4), then exercises the reporting router:

* LOCATION data scope is enforceable on all five views: user/role scopes return 200 with scoped rows
  (L1 subtree / exact L1), never cross-scope rows; expired/future role assignments are ignored;
* the previously dead ``location_id`` filters on turnover/profitability/purchase-history/
  manufacturing-workbench/serial-history are accepted and filter rows;
* role/user precedence: union within a dimension (no user override), AND across dimensions;
  CLASS/DEPARTMENT/SUBSIDIARY are enforced on V-01/summary and on V-11/V-12/V-18 (line dims) and
  stay fail-closed (403 ``REPORT_SCOPE_UNENFORCEABLE``) on V-05/V-15/V-16;
* summary and generic export single-page + ``X-Next-Page-Token`` continuation; generic export
  ``fields=`` kept and cursors survive projection;
* Revenue / Revenue Detail are registered read models (V-22/V-23); the full feed/route/scope/export
  coverage lives in ``test_reporting_revenue_d13.py``.
"""

from __future__ import annotations

import csv
import io
import uuid
from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import text

from app.modules.inventory_ledger.service import LedgerService
from app.modules.reporting.refresh import refresh_materialized_views
from app.tests.integration.inventory_ledger.conftest import _insert_location, seed_world

pytestmark = pytest.mark.integration

PERIOD_FROM = "2026-11-01"
PERIOD_TO = "2026-11-30"
BASE_PERIOD = {"date_from": PERIOD_FROM, "date_to": PERIOD_TO}

#: The five views that used to lack a location dimension; D-13/0044 adds it to all of them.
LOCATION_LESS = {
    "/api/v1/reports/turnover": "v_inventory_turnover_inputs",
    "/api/v1/reports/profitability": "v_inventory_profitability_inputs",
    "/api/v1/reports/purchase-history": "v_purchase_history",
    "/api/v1/reports/manufacturing-workbench": "v_manufacturing_workbench",
    "/api/v1/reports/serial-history": "v_serial_history",
}
LOCATION_LESS_EXPORTS = {
    "/api/v1/reports/turnover/export": "v_inventory_turnover_inputs",
    "/api/v1/reports/profitability/export": "v_inventory_profitability_inputs",
    "/api/v1/reports/purchase-history/export": "v_purchase_history",
    "/api/v1/reports/manufacturing-workbench/export": "v_manufacturing_workbench",
    "/api/v1/reports/serial-history/export": "v_serial_history",
}


@pytest.fixture()
async def world(db_session):
    return await seed_world(db_session, code_prefix="RSC")


async def _sql(db_session, statement: str, **params) -> None:
    await db_session.execute(text(statement), params)


async def _insert_location_child(db_session, tenant_id, *, code: str, parent_id) -> uuid.UUID:
    location_id = uuid.uuid4()
    await _sql(
        db_session,
        "INSERT INTO traceability.location "
        "(id, tenant_id, code, name, parent_id, location_type, is_bins_enabled, is_statuses_enabled, "
        " is_consignment_allowed, allow_commit_from_non_available, timezone, is_unallocated, is_inactive) "
        "VALUES (:id, :tenant, :code, :code, :parent, 'WAREHOUSE', false, false, false, false, 'UTC', false, false)",
        id=location_id, tenant=tenant_id, code=code, parent=parent_id,
    )
    return location_id


async def _seed_hierarchy(db_session, world) -> dict:
    """Root l1 -> l2 -> l3 plus unrelated l4; every location gets a receipt with distinct flat dims."""
    tenant = world["tenant_id"]
    l1 = world["location_id"]
    l2 = await _insert_location_child(db_session, tenant, code=f"RSC-L2-{uuid.uuid4().hex[:5]}", parent_id=l1)
    l3 = await _insert_location_child(db_session, tenant, code=f"RSC-L3-{uuid.uuid4().hex[:5]}", parent_id=l2)
    l4 = await _insert_location(db_session, tenant, code=f"RSC-L4-{uuid.uuid4().hex[:5]}")
    ledger = LedgerService(db_session, tenant)
    # dims: l1 CLASS-A/DEPT-1/SUB-1, l2 CLASS-B/DEPT-1/SUB-2, l3 CLASS-A/DEPT-2/SUB-1, l4 CLASS-B/DEPT-2/SUB-2
    specs = [
        ("l1", l1, "10", "100", "CLASS-A", "DEPT-1", "SUB-1"),
        ("l2", l2, "4", "40", "CLASS-B", "DEPT-1", "SUB-2"),
        ("l3", l3, "3", "30", "CLASS-A", "DEPT-2", "SUB-1"),
        ("l4", l4, "2", "20", "CLASS-B", "DEPT-2", "SUB-2"),
    ]
    for key, location_id, qty, value, class_ref, dept_ref, sub_ref in specs:
        await ledger.post({
            "posting_type": "T-01", "transaction_date": "2026-11-02",
            "idempotency_key": f"rsc-{key}",
            "movements": [{
                "item_id": str(world["item_id"]), "location_id": str(location_id),
                "inventory_status_id": str(world["status_id"]), "qty": qty, "value_base": value,
                "movement_type": "RECEIPT", "ownership": "OWNED", "qty_class": "ON_HAND",
                "class_ref": class_ref, "department_ref": dept_ref, "subsidiary_ref": sub_ref,
            }],
        })
    return {"tenant": tenant, "user": world["app_user_id"], "l1": l1, "l2": l2, "l3": l3, "l4": l4}


async def _seed_location_less_view_rows(db_session, world, ctx) -> None:
    """Seed real rows for V-11/V-12 (linked cost entries), V-15, V-16 and V-18 with location dims."""
    tenant, item = world["tenant_id"], world["item_id"]
    l1, status = ctx["l1"], world["status_id"]

    # Receipt lines created by the real LedgerService postings, one per location (L1..L4).
    line_rows = await db_session.execute(
        text(
            "SELECT l.id, l.location_id FROM inventory_ledger.inventory_transaction_line l "
            "WHERE l.tenant_id = :tenant AND l.item_id = :item AND l.transaction_date = '2026-11-02'"
        ),
        {"tenant": tenant, "item": item},
    )
    line_by_location = {row[1]: row[0] for row in line_rows.all()}
    assert set(line_by_location) == {ctx[key] for key in ("l1", "l2", "l3", "l4")}

    # --- costing rows consumed by V-11 turnover + V-12 profitability (/reports/... materialised) ----
    # One item_cost + IN/OUT cost entries per location, linked to the location's receipt line so the
    # view exposes location_id and the line class_ref/department_ref/subsidiary_ref.
    entry_sql = (
        "INSERT INTO costing.cost_ledger_entry "
        "(id, tenant_id, entry_seq, item_cost_id, inventory_transaction_line_id, movement_type, "
        " qty_delta, unit_cost, value_delta, costing_method, estimated, rounding_residual, effective_date) "
        "VALUES (:id, :tenant, :seq, :ic, :line, :mt, :qty, :unit, :value, 'AVERAGE', false, false, :eff)"
    )
    for seq_base, location_key in enumerate(("l1", "l2", "l3", "l4")):
        location_id = ctx[location_key]
        item_cost_id = uuid.uuid4()
        await _sql(
            db_session,
            "INSERT INTO costing.item_cost "
            "(id, tenant_id, item_id, location_id, costing_method, qty_on_hand, value_base, avg_cost, "
            " status, cost_provisional) "
            "VALUES (:id, :tenant, :item, :loc, 'AVERAGE', 9, 90, 10, 'CURRENT', false)",
            id=item_cost_id, tenant=tenant, item=item, loc=location_id,
        )
        await _sql(
            db_session, entry_sql, id=uuid.uuid4(), tenant=tenant, seq=seq_base * 2 + 1,
            ic=item_cost_id, line=line_by_location[location_id], mt="IN", qty=10, unit=10, value=100,
            eff=date(2026, 11, 5),
        )
        await _sql(
            db_session, entry_sql, id=uuid.uuid4(), tenant=tenant, seq=seq_base * 2 + 2,
            ic=item_cost_id, line=line_by_location[location_id], mt="OUT", qty=-1, unit=10, value=-10,
            eff=date(2026, 11, 6),
        )

    # --- procurement rows consumed by V-15 purchase history ---------------------------------------
    vendor_id, po_id, po_line_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    receipt_id, receipt_line_id = uuid.uuid4(), uuid.uuid4()
    bill_id, bill_line_id = uuid.uuid4(), uuid.uuid4()
    await _sql(
        db_session,
        "INSERT INTO procurement.vendor (id, tenant_id, vendor_number, name, currency_code) "
        "VALUES (:id, :tenant, :number, 'Residual Vendor', 'USD')",
        id=vendor_id, tenant=tenant, number=f"RSC-V-{uuid.uuid4().hex[:6]}",
    )
    await _sql(
        db_session,
        "INSERT INTO procurement.purchase_order "
        "(id, tenant_id, document_number, transaction_date, vendor_id, po_type, status, currency_code, "
        " exchange_rate, subtotal, total, ship_to_location_id) "
        "VALUES (:id, :tenant, :doc, '2026-11-04', :vendor, 'STANDARD', 'APPROVED', 'USD', 1, 50, 50, :loc)",
        id=po_id, tenant=tenant, doc=f"RSC-PO-{uuid.uuid4().hex[:6]}", vendor=vendor_id, loc=l1,
    )
    await _sql(
        db_session,
        "INSERT INTO procurement.purchase_order_line "
        "(id, tenant_id, purchase_order_id, line_number, item_id, qty_ordered, qty_received, "
        " qty_billed, qty_returned, qty_cancelled, unit_price, currency_code) "
        "VALUES (:id, :tenant, :po, 1, :item, 5, 2, 1, 0, 0, 10, 'USD')",
        id=po_line_id, tenant=tenant, po=po_id, item=item,
    )
    await _sql(
        db_session,
        "INSERT INTO procurement.item_receipt "
        "(id, tenant_id, document_number, purchase_order_id, vendor_id, receipt_type, status, "
        " currency_code, exchange_rate, deferred_posting) "
        "VALUES (:id, :tenant, :doc, :po, :vendor, 'PO', 'POSTED', 'USD', 1, false)",
        id=receipt_id, tenant=tenant, doc=f"RSC-IR-{uuid.uuid4().hex[:6]}", po=po_id, vendor=vendor_id,
    )
    await _sql(
        db_session,
        "INSERT INTO procurement.item_receipt_line "
        "(id, tenant_id, item_receipt_id, line_number, purchase_order_line_id, item_id, qty_expected, "
        " qty_received, unit_cost, currency_code, exchange_rate) "
        "VALUES (:id, :tenant, :receipt, 1, :po_line, :item, 5, 2, 10, 'USD', 1)",
        id=receipt_line_id, tenant=tenant, receipt=receipt_id, po_line=po_line_id, item=item,
    )
    await _sql(
        db_session,
        "INSERT INTO procurement.vendor_bill "
        "(id, tenant_id, document_number, vendor_id, vendor_bill_number, transaction_date, status, "
        " currency_code, exchange_rate, subtotal, total, amount_paid) "
        "VALUES (:id, :tenant, :doc, :vendor, :bill_number, '2026-11-05', 'OPEN', 'USD', 1, 10, 10, 0)",
        id=bill_id, tenant=tenant, doc=f"RSC-VB-{uuid.uuid4().hex[:6]}", vendor=vendor_id,
        bill_number=f"RSC-BN-{uuid.uuid4().hex[:6]}",
    )
    await _sql(
        db_session,
        "INSERT INTO procurement.vendor_bill_line "
        "(id, tenant_id, vendor_bill_id, line_number, item_id, qty, unit_price, amount, "
        " purchase_order_line_id, is_landed_cost) "
        "VALUES (:id, :tenant, :bill, 1, :item, 1, 10, 10, :po_line, false)",
        id=bill_line_id, tenant=tenant, bill=bill_id, item=item, po_line=po_line_id,
    )

    # --- manufacturing rows consumed by V-16 manufacturing workbench (/reports/... materialised) --
    uom_type_id, uom_id, assembly_item_id, work_order_id = (
        uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4(),
    )
    work_order_line_id, component_id, wip_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    await _sql(
        db_session,
        "INSERT INTO item_master.uom_type (id, tenant_id, name, code) VALUES (:id, :tenant, 'Unit', :code)",
        id=uom_type_id, tenant=tenant, code=f"RSC-UT-{uuid.uuid4().hex[:6]}",
    )
    await _sql(
        db_session,
        "INSERT INTO item_master.uom "
        "(id, tenant_id, uom_type_id, code, name, conversion_factor, is_base, rounding_precision, is_active) "
        "VALUES (:id, :tenant, :type, :code, 'Each', 1, true, 0, true)",
        id=uom_id, tenant=tenant, type=uom_type_id, code=f"RSC-EA-{uuid.uuid4().hex[:6]}",
    )
    await _sql(
        db_session,
        "INSERT INTO manufacturing.assembly_item "
        "(id, tenant_id, item_id, assembly_type, revision_control, build_cost) "
        "VALUES (:id, :tenant, :item, 'STANDARD', 'NONE', 0)",
        id=assembly_item_id, tenant=tenant, item=item,
    )
    await _sql(
        db_session,
        "INSERT INTO manufacturing.work_order "
        "(id, tenant_id, document_number, transaction_date, status, assembly_item_id, wo_type, "
        " qty_ordered, qty_built, qty_scrapped, uom_id, start_date, end_date, wip_location_id) "
        "VALUES (:id, :tenant, :doc, '2026-11-05', 'RELEASED', :assembly, 'STANDARD', 5, 0, 0, "
        " :uom, '2026-11-05', '2026-11-10', :loc)",
        id=work_order_id, tenant=tenant, doc=f"RSC-WO-{uuid.uuid4().hex[:6]}",
        assembly=assembly_item_id, uom=uom_id, loc=l1,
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
        id=component_id, tenant=tenant, line=work_order_line_id, component=item, uom=uom_id,
    )
    await _sql(
        db_session,
        "INSERT INTO manufacturing.work_order_wip_balance "
        "(id, tenant_id, work_order_id, qty_issued, value_issued, qty_completed, value_completed, "
        " wip_value, status) "
        "VALUES (:id, :tenant, :wo, 2, 20, 0, 0, 20, 'OPEN')",
        id=wip_id, tenant=tenant, wo=work_order_id,
    )

    # --- serial history rows consumed by V-18 serial history -------------------------------------
    serial_id = uuid.uuid4()
    await _sql(
        db_session,
        "INSERT INTO traceability.serial_number "
        "(id, tenant_id, item_id, serial_number, state, ownership, current_location_id, current_status_id) "
        "VALUES (:id, :tenant, :item, :sn, 'AVAILABLE', 'OWNED', :loc, :status)",
        id=serial_id, tenant=tenant, item=item, sn=f"RSC-SN-{uuid.uuid4().hex[:8]}", loc=l1, status=status,
    )
    occurred_at = datetime.now(UTC) - timedelta(hours=1)
    await _sql(
        db_session,
        "INSERT INTO traceability.serial_number_history "
        "(id, tenant_id, serial_id, event, from_location_id, to_location_id, to_status_id, ownership, "
        " occurred_at, inventory_transaction_line_id) "
        "VALUES (:id, :tenant, :serial, 'RECEIVED', NULL, :loc, :status, 'OWNED', :occurred_at, :line)",
        id=uuid.uuid4(), tenant=tenant, serial=serial_id, loc=l1, status=status, occurred_at=occurred_at,
        line=line_by_location[l1],
    )
    # A second serial history row for a different location, so a location leak would be observable.
    serial2_id = uuid.uuid4()
    await _sql(
        db_session,
        "INSERT INTO traceability.serial_number "
        "(id, tenant_id, item_id, serial_number, state, ownership, current_location_id, current_status_id) "
        "VALUES (:id, :tenant, :item, :sn, 'AVAILABLE', 'OWNED', :loc, :status)",
        id=serial2_id, tenant=tenant, item=item, sn=f"RSC-SN-{uuid.uuid4().hex[:8]}", loc=ctx["l4"], status=status,
    )
    await _sql(
        db_session,
        "INSERT INTO traceability.serial_number_history "
        "(id, tenant_id, serial_id, event, from_location_id, to_location_id, to_status_id, ownership, "
        " occurred_at, inventory_transaction_line_id) "
        "VALUES (:id, :tenant, :serial, 'RECEIVED', NULL, :loc, :status, 'OWNED', :occurred_at, :line)",
        id=uuid.uuid4(), tenant=tenant, serial=serial2_id, loc=ctx["l4"], status=status,
        occurred_at=occurred_at, line=line_by_location[ctx["l4"]],
    )

    refreshed = await refresh_materialized_views(db_session, concurrent=False)
    assert {row["view_name"] for row in refreshed if row["refreshed"]} >= {
        "v_inventory_turnover_inputs", "v_inventory_profitability_inputs", "v_manufacturing_workbench",
    }


async def _clear_scope_rows(db_session, ctx) -> None:
    await _sql(db_session, "DELETE FROM platform.user_data_scope WHERE tenant_id = :tenant", tenant=ctx["tenant"])


async def _clear_scopes(db_session, ctx) -> None:
    await _clear_scope_rows(db_session, ctx)
    await _sql(db_session, "DELETE FROM platform.user_role WHERE tenant_id = :tenant", tenant=ctx["tenant"])


async def _create_role(db_session, ctx, code: str) -> uuid.UUID:
    role_id = uuid.uuid4()
    await _sql(
        db_session,
        "INSERT INTO platform.role (id, tenant_id, code, name) VALUES (:id, :tenant, :code, :code)",
        id=role_id, tenant=ctx["tenant"], code=code,
    )
    return role_id


async def _assign_role(db_session, ctx, role_id, *, effective_from: datetime, effective_to: datetime | None = None) -> None:
    await _sql(
        db_session,
        "DELETE FROM platform.user_role WHERE tenant_id = :tenant AND user_id = :user AND role_id = :role",
        tenant=ctx["tenant"], user=ctx["user"], role=role_id,
    )
    await _sql(
        db_session,
        "INSERT INTO platform.user_role (tenant_id, user_id, role_id, effective_from, effective_to) "
        "VALUES (:tenant, :user, :role, :effective_from, :effective_to)",
        tenant=ctx["tenant"], user=ctx["user"], role=role_id,
        effective_from=effective_from, effective_to=effective_to,
    )


async def _add_scope(
    db_session, ctx, scope_type: str, scope_value: str, *, include_descendants: bool = False,
    role_id: uuid.UUID | None = None,
) -> None:
    await _sql(
        db_session,
        "INSERT INTO platform.user_data_scope "
        "(id, tenant_id, user_id, role_id, scope_type, scope_value, include_descendants) "
        "VALUES (:id, :tenant, :user, :role, :kind, :value, :expand)",
        id=uuid.uuid4(), tenant=ctx["tenant"], user=None if role_id else ctx["user"], role=role_id,
        kind=scope_type, value=scope_value, expand=include_descendants,
    )


def _assert_scope_denied(response, *, manifest: dict[str, str], path: str, scope_types: list[str]) -> None:
    assert response.status_code == 403, (path, response.text)
    body = response.json()
    assert body["code"] == "REPORT_SCOPE_UNENFORCEABLE", (path, body)
    assert body["status"] == 403
    detail = body["details"][0]
    assert detail["view"] == manifest[path], (path, detail)
    assert detail["scope_types"] == scope_types, (path, detail)
    assert detail["reason"] == "view_lacks_scope_dimension", (path, detail)


async def _location_ids(client, path: str) -> set[str]:
    response = await client.get(path)
    assert response.status_code == 200, (path, response.text)
    return {row["location_id"] for row in response.json()["items"]}


# --------------------------------------------------------------------------- LOCATION scope (all 5 views)
async def test_location_scope_is_enforced_on_all_five_previously_location_less_views(
    db_session, world, reporting_client_for,
) -> None:
    ctx = await _seed_hierarchy(db_session, world)
    await _seed_location_less_view_rows(db_session, world, ctx)
    tenant_id, user = str(ctx["tenant"]), str(ctx["user"])
    l1, l2, l3, l4 = (str(ctx[key]) for key in ("l1", "l2", "l3", "l4"))
    all_locations = {l1, l2, l3, l4}
    l1_subtree = {l1, l2, l3}

    # Unscoped principal: all five views return their real seeded rows; generic JSON/CSV exports work.
    async with reporting_client_for(tenant_id=tenant_id, app_user_id=user) as client:
        assert await _location_ids(client, "/api/v1/reports/turnover") == all_locations
        assert await _location_ids(client, "/api/v1/reports/profitability") == all_locations
        assert await _location_ids(client, "/api/v1/reports/purchase-history") == {l1}
        assert await _location_ids(client, "/api/v1/reports/manufacturing-workbench") == {l1}
        assert await _location_ids(client, "/api/v1/reports/serial-history") == {l1, l4}
        for path in LOCATION_LESS_EXPORTS:
            as_json = await client.get(path, params={"format": "json"})
            assert as_json.status_code == 200, (path, as_json.text)
            assert as_json.json()["items"], path
            as_csv = await client.get(path, params={"format": "csv"})
            assert as_csv.status_code == 200 and as_csv.text, path

        # Previously dead location_id filters now work (200 + filtered, no 422).
        assert await _location_ids(client, f"/api/v1/reports/turnover?location_id={l4}") == {l4}
        assert await _location_ids(client, f"/api/v1/reports/profitability?location_id={l4}") == {l4}
        assert await _location_ids(client, f"/api/v1/reports/serial-history?location_id={l4}") == {l4}
        purchase_l4 = await client.get("/api/v1/reports/purchase-history", params={"location_id": l4})
        assert purchase_l4.status_code == 200 and purchase_l4.json()["items"] == []
        purchase_l1 = await client.get("/api/v1/reports/purchase-history", params={"location_id": l1})
        assert purchase_l1.status_code == 200 and len(purchase_l1.json()["items"]) == 1
        mfg_l1 = await client.get("/api/v1/reports/manufacturing-workbench", params={"location_id": l1})
        assert mfg_l1.status_code == 200 and len(mfg_l1.json()["items"]) == 1
        mfg_l4 = await client.get("/api/v1/reports/manufacturing-workbench", params={"location_id": l4})
        assert mfg_l4.status_code == 200 and mfg_l4.json()["items"] == []
        # Flat line-dimension filters work on V-11/V-12/V-18 (class comes from the posting line).
        class_b = await client.get("/api/v1/reports/turnover", params={"class_ref": "CLASS-B"})
        assert class_b.status_code == 200
        assert {row["location_id"] for row in class_b.json()["items"]} == {l2, l4}
        class_b_profit = await client.get("/api/v1/reports/profitability", params={"department_ref": "DEPT-1"})
        assert class_b_profit.status_code == 200
        assert {row["location_id"] for row in class_b_profit.json()["items"]} == {l1, l2}
        serial_class_b = await client.get("/api/v1/reports/serial-history", params={"subsidiary_ref": "SUB-2"})
        assert serial_class_b.status_code == 200
        assert {row["location_id"] for row in serial_class_b.json()["items"]} == {l4}

    # User-level LOCATION scope (include_descendants=true): all five views 200, filtered to L1 subtree.
    await _add_scope(db_session, ctx, "LOCATION", l1, include_descendants=True)
    async with reporting_client_for(tenant_id=tenant_id, app_user_id=user) as client:
        assert await _location_ids(client, "/api/v1/reports/turnover") == l1_subtree
        assert await _location_ids(client, "/api/v1/reports/profitability") == l1_subtree
        assert await _location_ids(client, "/api/v1/reports/purchase-history") == {l1}
        assert await _location_ids(client, "/api/v1/reports/manufacturing-workbench") == {l1}
        assert await _location_ids(client, "/api/v1/reports/serial-history") == {l1}
        for path in LOCATION_LESS_EXPORTS:
            as_json = await client.get(path, params={"format": "json"})
            assert as_json.status_code == 200, (path, as_json.text)
            ids = {row["location_id"] for row in as_json.json()["items"]}
            assert ids and ids <= l1_subtree, (path, ids)
            as_csv = await client.get(path, params={"format": "csv"})
            assert as_csv.status_code == 200 and as_csv.text, path
        # Explicit filters intersect with the scope (L4 excluded, L2 allowed).
        assert await _location_ids(client, f"/api/v1/reports/turnover?location_id={l4}") == set()
        assert await _location_ids(client, f"/api/v1/reports/turnover?location_id={l2}") == {l2}
        assert await _location_ids(client, "/api/v1/reports/serial-history?location_id=" + l4) == set()
        # Flat validations still reject non-allow-listed columns rather than silently ignoring them.
        bad = await client.get("/api/v1/reports/turnover", params={"class_ref": "CLASS-A"})
        assert bad.status_code == 200 and {row["location_id"] for row in bad.json()["items"]} == {l1, l3}

    # Role-level LOCATION scope (include_descendants=false): exact L1 on all five views.
    await _clear_scopes(db_session, ctx)
    role_id = await _create_role(db_session, ctx, f"RSC_LOC_{uuid.uuid4().hex[:6]}")
    now = datetime.now(UTC)
    await _assign_role(db_session, ctx, role_id, effective_from=now - timedelta(hours=1))
    await _add_scope(db_session, ctx, "LOCATION", l1, include_descendants=False, role_id=role_id)
    async with reporting_client_for(tenant_id=tenant_id, app_user_id=user) as client:
        for path in LOCATION_LESS:
            assert await _location_ids(client, path) == {l1}, path

    # include_descendants=true on the role row widens to the L1 subtree on all five views.
    await _sql(
        db_session,
        "UPDATE platform.user_data_scope SET include_descendants = true WHERE tenant_id = :tenant AND role_id = :role",
        tenant=ctx["tenant"], role=role_id,
    )
    async with reporting_client_for(tenant_id=tenant_id, app_user_id=user) as client:
        assert await _location_ids(client, "/api/v1/reports/turnover") == l1_subtree
        assert await _location_ids(client, "/api/v1/reports/profitability") == l1_subtree
        assert await _location_ids(client, "/api/v1/reports/serial-history") == {l1}

    # Expired / future-dated role assignments grant no scope: the principal is unrestricted again.
    await _sql(
        db_session,
        "UPDATE platform.user_role SET effective_to = :expired "
        "WHERE tenant_id = :tenant AND user_id = :user AND role_id = :role",
        expired=now - timedelta(hours=1), tenant=ctx["tenant"], user=ctx["user"], role=role_id,
    )
    async with reporting_client_for(tenant_id=tenant_id, app_user_id=user) as client:
        assert await _location_ids(client, "/api/v1/reports/turnover") == all_locations
        assert await _location_ids(client, "/api/v1/reports/serial-history") == {l1, l4}
        assert await _location_ids(client, "/api/v1/reports/purchase-history") == {l1}
    await _assign_role(db_session, ctx, role_id, effective_from=now + timedelta(days=1))
    async with reporting_client_for(tenant_id=tenant_id, app_user_id=user) as client:
        assert await _location_ids(client, "/api/v1/reports/turnover") == all_locations


# --------------------------------------------------------------------------- role/user precedence
async def test_role_user_precedence_union_within_type_and_and_across_types(
    db_session, world, reporting_client_for,
) -> None:
    ctx = await _seed_hierarchy(db_session, world)
    await _seed_location_less_view_rows(db_session, world, ctx)
    tenant_id, user = str(ctx["tenant"]), str(ctx["user"])
    l1, l2, l3, l4 = (str(ctx[key]) for key in ("l1", "l2", "l3", "l4"))
    role_id = await _create_role(db_session, ctx, f"RSC_PREC_{uuid.uuid4().hex[:6]}")
    await _assign_role(db_session, ctx, role_id, effective_from=datetime.now(UTC) - timedelta(hours=1))

    # Role LOCATION L1 + user LOCATION L4: rows are UNIONed within the dimension (no user override,
    # no intersection); the second scope is not dropped when deciding enforceability.
    await _add_scope(db_session, ctx, "LOCATION", l1, include_descendants=False, role_id=role_id)
    await _add_scope(db_session, ctx, "LOCATION", l4, include_descendants=False)
    async with reporting_client_for(tenant_id=tenant_id, app_user_id=user) as client:
        assert await _location_ids(client, "/api/v1/reports/stock-ledger") == {l1, l4}
        assert await _location_ids(client, "/api/v1/reports/inventory-snapshot") == {l1, l4}
        assert await _location_ids(client, "/api/v1/reports/turnover") == {l1, l4}
        assert await _location_ids(client, "/api/v1/reports/profitability") == {l1, l4}
        assert await _location_ids(client, "/api/v1/reports/serial-history") == {l1, l4}
        summary = await client.get("/api/v1/reports/stock-ledger-summary", params=BASE_PERIOD)
        assert summary.status_code == 200, summary.text
        assert {row["location_id"] for row in summary.json()["items"]} == {l1, l4}

    # Role LOCATION L1 with include_descendants=true + user LOCATION L4: union of the L1 subtree and L4.
    await _clear_scope_rows(db_session, ctx)
    await _add_scope(db_session, ctx, "LOCATION", l1, include_descendants=True, role_id=role_id)
    await _add_scope(db_session, ctx, "LOCATION", l4, include_descendants=False)
    async with reporting_client_for(tenant_id=tenant_id, app_user_id=user) as client:
        assert await _location_ids(client, "/api/v1/reports/inventory-snapshot") == {l1, l2, l3, l4}
        assert await _location_ids(client, "/api/v1/reports/turnover") == {l1, l2, l3, l4}

    # Role LOCATION L1 + user CLASS-B: AND across scope types. L1 is CLASS-A so stock-ledger/summary
    # and the line-dimension views are empty; snapshot has no CLASS column -> fail closed.
    await _clear_scope_rows(db_session, ctx)
    await _add_scope(db_session, ctx, "LOCATION", l1, include_descendants=False, role_id=role_id)
    await _add_scope(db_session, ctx, "CLASS", "CLASS-B", include_descendants=False)
    async with reporting_client_for(tenant_id=tenant_id, app_user_id=user) as client:
        assert await _location_ids(client, "/api/v1/reports/stock-ledger") == set()
        summary = await client.get("/api/v1/reports/stock-ledger-summary", params=BASE_PERIOD)
        assert summary.status_code == 200 and summary.json()["items"] == []
        assert await _location_ids(client, "/api/v1/reports/turnover") == set()
        assert await _location_ids(client, "/api/v1/reports/profitability") == set()
        assert await _location_ids(client, "/api/v1/reports/serial-history") == set()
        snapshot = await client.get("/api/v1/reports/inventory-snapshot")
        _assert_scope_denied(
            snapshot, manifest={"/api/v1/reports/inventory-snapshot": "v_inventory_snapshot"},
            path="/api/v1/reports/inventory-snapshot", scope_types=["CLASS"],
        )
        for path, view in (("/api/v1/reports/purchase-history", "v_purchase_history"),
                           ("/api/v1/reports/manufacturing-workbench", "v_manufacturing_workbench")):
            denied = await client.get(path)
            _assert_scope_denied(
                denied, manifest={path: view}, path=path, scope_types=["CLASS"],
            )

    # Role LOCATION L2 + user CLASS-B: L2 is CLASS-B, so the AND intersection is the L2 row.
    await _clear_scope_rows(db_session, ctx)
    await _add_scope(db_session, ctx, "LOCATION", l2, include_descendants=False, role_id=role_id)
    await _add_scope(db_session, ctx, "CLASS", "CLASS-B", include_descendants=False)
    async with reporting_client_for(tenant_id=tenant_id, app_user_id=user) as client:
        ledger = await client.get("/api/v1/reports/stock-ledger")
        assert ledger.status_code == 200, ledger.text
        rows = ledger.json()["items"]
        assert len(rows) == 1 and rows[0]["location_id"] == l2 and rows[0]["class_ref"] == "CLASS-B"
        summary = await client.get("/api/v1/reports/stock-ledger-summary", params=BASE_PERIOD)
        items = summary.json()["items"]
        assert len(items) == 1 and items[0]["location_id"] == l2 and items[0]["class_ref"] == "CLASS-B"
        turnover = await client.get("/api/v1/reports/turnover")
        assert {row["location_id"] for row in turnover.json()["items"]} == {l2}
        assert {row["class_ref"] for row in turnover.json()["items"]} == {"CLASS-B"}
        profit = await client.get("/api/v1/reports/profitability")
        assert {row["location_id"] for row in profit.json()["items"]} == {l2}
        snapshot = await client.get("/api/v1/reports/inventory-snapshot")
        _assert_scope_denied(
            snapshot, manifest={"/api/v1/reports/inventory-snapshot": "v_inventory_snapshot"},
            path="/api/v1/reports/inventory-snapshot", scope_types=["CLASS"],
        )
        for path, view in (("/api/v1/reports/purchase-history", "v_purchase_history"),
                           ("/api/v1/reports/manufacturing-workbench", "v_manufacturing_workbench")):
            denied = await client.get(path)
            _assert_scope_denied(denied, manifest={path: view}, path=path, scope_types=["CLASS"])

    # Removing the user CLASS row leaves the role LOCATION scope alone: V-05 is now enforceable.
    await _sql(
        db_session,
        "DELETE FROM platform.user_data_scope WHERE tenant_id = :tenant AND user_id = :user AND role_id IS NULL",
        tenant=ctx["tenant"], user=ctx["user"],
    )
    async with reporting_client_for(tenant_id=tenant_id, app_user_id=user) as client:
        assert await _location_ids(client, "/api/v1/reports/inventory-snapshot") == {l2}


async def test_flat_dimension_scopes_are_enforced_only_where_views_expose_them(
    db_session, world, reporting_client_for,
) -> None:
    ctx = await _seed_hierarchy(db_session, world)
    await _seed_location_less_view_rows(db_session, world, ctx)
    tenant_id, user = str(ctx["tenant"]), str(ctx["user"])
    l1, l2, l3, l4 = (str(ctx[key]) for key in ("l1", "l2", "l3", "l4"))
    role_id = await _create_role(db_session, ctx, f"RSC_FLAT_{uuid.uuid4().hex[:6]}")
    await _assign_role(db_session, ctx, role_id, effective_from=datetime.now(UTC) - timedelta(hours=1))

    # CLASS: exact flat text on V-01/summary + the line-dimension views V-11/V-12/V-18; denied where
    # the view has no class_ref column (V-05 snapshot, V-15 purchase history, V-16 workbench).
    await _add_scope(db_session, ctx, "CLASS", "CLASS-B", include_descendants=True, role_id=role_id)
    async with reporting_client_for(tenant_id=tenant_id, app_user_id=user) as client:
        assert await _location_ids(client, "/api/v1/reports/stock-ledger") == {l2, l4}
        summary = await client.get("/api/v1/reports/stock-ledger-summary", params=BASE_PERIOD)
        assert {row["location_id"] for row in summary.json()["items"]} == {l2, l4}
        assert await _location_ids(client, "/api/v1/reports/turnover") == {l2, l4}
        assert await _location_ids(client, "/api/v1/reports/profitability") == {l2, l4}
        assert await _location_ids(client, "/api/v1/reports/serial-history") == {l4}
        snapshot = await client.get("/api/v1/reports/inventory-snapshot")
        _assert_scope_denied(
            snapshot, manifest={"/api/v1/reports/inventory-snapshot": "v_inventory_snapshot"},
            path="/api/v1/reports/inventory-snapshot", scope_types=["CLASS"],
        )
        for path, view in (("/api/v1/reports/purchase-history", "v_purchase_history"),
                           ("/api/v1/reports/manufacturing-workbench", "v_manufacturing_workbench")):
            denied = await client.get(path)
            _assert_scope_denied(denied, manifest={path: view}, path=path, scope_types=["CLASS"])

    # DEPARTMENT: V-01/summary and V-11/V-12 rows at DEPT-1 (L1, L2); V-18 at L1; no-column views fail closed.
    await _clear_scope_rows(db_session, ctx)
    await _add_scope(db_session, ctx, "DEPARTMENT", "DEPT-1", role_id=role_id)
    async with reporting_client_for(tenant_id=tenant_id, app_user_id=user) as client:
        assert await _location_ids(client, "/api/v1/reports/stock-ledger") == {l1, l2}
        assert await _location_ids(client, "/api/v1/reports/turnover") == {l1, l2}
        assert await _location_ids(client, "/api/v1/reports/profitability") == {l1, l2}
        assert await _location_ids(client, "/api/v1/reports/serial-history") == {l1}
        snapshot = await client.get("/api/v1/reports/inventory-snapshot")
        _assert_scope_denied(
            snapshot, manifest={"/api/v1/reports/inventory-snapshot": "v_inventory_snapshot"},
            path="/api/v1/reports/inventory-snapshot", scope_types=["DEPARTMENT"],
        )
        for path, view in (("/api/v1/reports/purchase-history", "v_purchase_history"),
                           ("/api/v1/reports/manufacturing-workbench", "v_manufacturing_workbench")):
            denied = await client.get(path)
            _assert_scope_denied(denied, manifest={path: view}, path=path, scope_types=["DEPARTMENT"])

    # SUBSIDIARY: V-01/summary + V-11/V-12 rows at SUB-1 (L1, L3); V-18 at L1; no-column views fail closed.
    await _clear_scope_rows(db_session, ctx)
    await _add_scope(db_session, ctx, "SUBSIDIARY", "SUB-1", role_id=role_id)
    async with reporting_client_for(tenant_id=tenant_id, app_user_id=user) as client:
        assert await _location_ids(client, "/api/v1/reports/stock-ledger") == {l1, l3}
        assert await _location_ids(client, "/api/v1/reports/turnover") == {l1, l3}
        assert await _location_ids(client, "/api/v1/reports/profitability") == {l1, l3}
        assert await _location_ids(client, "/api/v1/reports/serial-history") == {l1}
        snapshot = await client.get("/api/v1/reports/inventory-snapshot")
        _assert_scope_denied(
            snapshot, manifest={"/api/v1/reports/inventory-snapshot": "v_inventory_snapshot"},
            path="/api/v1/reports/inventory-snapshot", scope_types=["SUBSIDIARY"],
        )

    # CLASS + LOCATION on V-01/V-11/V-12: both dimensions narrow (AND); V-15/V-16 name only CLASS missing.
    await _clear_scope_rows(db_session, ctx)
    await _add_scope(db_session, ctx, "LOCATION", l2, include_descendants=False, role_id=role_id)
    await _add_scope(db_session, ctx, "CLASS", "CLASS-B", include_descendants=False, role_id=role_id)
    async with reporting_client_for(tenant_id=tenant_id, app_user_id=user) as client:
        assert await _location_ids(client, "/api/v1/reports/stock-ledger") == {l2}
        assert await _location_ids(client, "/api/v1/reports/turnover") == {l2}
        assert await _location_ids(client, "/api/v1/reports/profitability") == {l2}
        for path, view in (("/api/v1/reports/purchase-history", "v_purchase_history"),
                           ("/api/v1/reports/manufacturing-workbench", "v_manufacturing_workbench")):
            denied = await client.get(path)
            _assert_scope_denied(denied, manifest={path: view}, path=path, scope_types=["CLASS"])


# --------------------------------------------------------------------------- summary export continuation
async def test_summary_export_single_page_with_continuation_token_header(
    db_session, world, reporting_client_for,
) -> None:
    ctx = await _seed_hierarchy(db_session, world)
    tenant_id = str(ctx["tenant"])

    async with reporting_client_for(tenant_id=tenant_id) as client:
        full = await client.get("/api/v1/reports/stock-ledger-summary", params=BASE_PERIOD)
        assert full.status_code == 200, full.text
        full_rows = full.json()["items"]
        assert len(full_rows) == 4
        expected_locations = [row["location_id"] for row in full_rows]

        # Default export (limit 500): one complete page, no continuation token header.
        default_csv = await client.get(
            "/api/v1/reports/stock-ledger-summary/export", params=BASE_PERIOD | {"format": "csv"},
        )
        assert default_csv.status_code == 200, default_csv.text
        assert "x-next-page-token" not in default_csv.headers
        default_rows = list(csv.DictReader(io.StringIO(default_csv.text)))
        assert [row["location_id"] for row in default_rows] == expected_locations
        assert len(default_rows[0]) == 24

        # limit=2 CSV: one page of 2 rows + X-Next-Page-Token; follow the cursor for the remaining rows.
        first_csv = await client.get(
            "/api/v1/reports/stock-ledger-summary/export",
            params=BASE_PERIOD | {"format": "csv", "limit": "2"},
        )
        assert first_csv.status_code == 200, first_csv.text
        token = first_csv.headers.get("x-next-page-token")
        assert token, first_csv.headers
        first_rows = list(csv.DictReader(io.StringIO(first_csv.text)))
        assert [row["location_id"] for row in first_rows] == expected_locations[:2]

        # The same cursor is exposed in the JSON export envelope (body next_cursor + header).
        first_json = await client.get(
            "/api/v1/reports/stock-ledger-summary/export",
            params=BASE_PERIOD | {"format": "json", "limit": "2"},
        )
        assert first_json.status_code == 200, first_json.text
        assert first_json.json()["next_cursor"] == token
        assert first_json.headers.get("x-next-page-token") == token
        assert [row["location_id"] for row in first_json.json()["items"]] == expected_locations[:2]

        second_csv = await client.get(
            "/api/v1/reports/stock-ledger-summary/export",
            params=BASE_PERIOD | {"format": "csv", "limit": "2", "cursor": token},
        )
        assert second_csv.status_code == 200, second_csv.text
        assert "x-next-page-token" not in second_csv.headers
        second_rows = list(csv.DictReader(io.StringIO(second_csv.text)))
        assert [row["location_id"] for row in second_rows] == expected_locations[2:]
        # The two CSV pages reconstruct exactly the full typed export page.
        assert [row["location_id"] for row in first_rows + second_rows] == expected_locations

        # Final JSON page has no cursor in body or header.
        last_json = await client.get(
            "/api/v1/reports/stock-ledger-summary/export",
            params=BASE_PERIOD | {"format": "json", "limit": "2", "cursor": token},
        )
        assert last_json.status_code == 200, last_json.text
        assert last_json.json()["next_cursor"] is None
        assert "x-next-page-token" not in last_json.headers

        # limit=1 CSV stays a single row per request (existing single-page expectation) with a token.
        one_csv = await client.get(
            "/api/v1/reports/stock-ledger-summary/export",
            params=BASE_PERIOD | {"format": "csv", "limit": "1"},
        )
        assert len(list(csv.DictReader(io.StringIO(one_csv.text)))) == 1
        assert one_csv.headers.get("x-next-page-token")

        # Empty period: empty CSV body, JSON empty envelope, no continuation token.
        empty_csv = await client.get(
            "/api/v1/reports/stock-ledger-summary/export",
            params={"date_from": "2026-10-01", "date_to": "2026-10-31", "format": "csv"},
        )
        assert empty_csv.status_code == 200 and empty_csv.text == ""
        assert "x-next-page-token" not in empty_csv.headers
        empty_json = await client.get(
            "/api/v1/reports/stock-ledger-summary/export",
            params={"date_from": "2026-10-01", "date_to": "2026-10-31", "format": "json"},
        )
        assert empty_json.status_code == 200
        body = empty_json.json()
        assert body["items"] == [] and body["next_cursor"] is None
        assert "x-next-page-token" not in empty_json.headers

        # Validation still mirrors the summary endpoint.
        bad_cursor = await client.get(
            "/api/v1/reports/stock-ledger-summary/export",
            params=BASE_PERIOD | {"format": "csv", "cursor": "not-base64!"},
        )
        assert bad_cursor.status_code == 400 and bad_cursor.json()["code"] == "REPORT_CURSOR_INVALID"
        bad_format = await client.get(
            "/api/v1/reports/stock-ledger-summary/export", params=BASE_PERIOD | {"format": "xml"},
        )
        assert bad_format.status_code == 422 and bad_format.json()["code"] == "VALIDATION_ERROR"
        bad_range = await client.get(
            "/api/v1/reports/stock-ledger-summary/export",
            params={"date_from": PERIOD_TO, "date_to": PERIOD_FROM},
        )
        assert bad_range.status_code == 422 and bad_range.json()["code"] == "REPORT_DATE_RANGE_INVALID"

        # Generic view export still serves JSON/CSV + fields= projection; its continuation header is
        # covered by test_generic_export_continuation_header_and_fields_projection below.
        generic_csv = await client.get(
            "/api/v1/reports/stock-ledger/export",
            params={"format": "csv", "limit": "2", "fields": "item_id,location_id"},
        )
        assert generic_csv.status_code == 200, generic_csv.text
        generic_reader = csv.DictReader(io.StringIO(generic_csv.text))
        assert generic_reader.fieldnames == ["item_id", "location_id"]
        assert len(list(generic_reader)) == 2
        generic_json = await client.get(
            "/api/v1/reports/stock-ledger/export",
            params={"format": "json", "limit": "2", "fields": "item_id,location_id"},
        )
        assert generic_json.status_code == 200, generic_json.text
        generic_body = generic_json.json()
        assert set(generic_body) == {"items", "next_cursor", "freshness"}
        assert generic_body["next_cursor"] and len(generic_body["items"]) == 2
        assert all(set(row) == {"item_id", "location_id"} for row in generic_body["items"])


async def test_generic_export_continuation_header_and_fields_projection(
    db_session, world, reporting_client_for,
) -> None:
    ctx = await _seed_hierarchy(db_session, world)
    tenant_id = str(ctx["tenant"])

    async with reporting_client_for(tenant_id=tenant_id) as client:
        # Default full page (limit 500): all 4 seeded rows, no continuation header.
        full_json = await client.get("/api/v1/reports/stock-ledger/export", params={"format": "json"})
        assert full_json.status_code == 200, full_json.text
        assert "x-next-page-token" not in full_json.headers
        full_items = full_json.json()["items"]
        assert len(full_items) == 4 and full_json.json()["next_cursor"] is None
        ordered_locations = [row["location_id"] for row in full_items]
        assert len(set(ordered_locations)) == 4

        full_csv = await client.get("/api/v1/reports/stock-ledger/export", params={"format": "csv"})
        assert full_csv.status_code == 200, full_csv.text
        assert "x-next-page-token" not in full_csv.headers
        full_csv_rows = list(csv.DictReader(io.StringIO(full_csv.text)))
        assert [row["location_id"] for row in full_csv_rows] == ordered_locations

        # limit=2 CSV: 2 rows + X-Next-Page-Token; follow the cursor for the remaining 2 rows.
        first_csv = await client.get(
            "/api/v1/reports/stock-ledger/export",
            params={"format": "csv", "limit": "2"},
        )
        assert first_csv.status_code == 200, first_csv.text
        token = first_csv.headers.get("x-next-page-token")
        assert token, first_csv.headers
        first_rows = list(csv.DictReader(io.StringIO(first_csv.text)))
        assert [row["location_id"] for row in first_rows] == ordered_locations[:2]
        assert list(first_rows[0]) == list(full_csv_rows[0])

        # JSON export carries the same cursor in the envelope body and the header.
        first_json = await client.get(
            "/api/v1/reports/stock-ledger/export",
            params={"format": "json", "limit": "2"},
        )
        assert first_json.status_code == 200, first_json.text
        assert first_json.json()["next_cursor"] == token
        assert first_json.headers.get("x-next-page-token") == token
        assert [row["location_id"] for row in first_json.json()["items"]] == ordered_locations[:2]

        second_csv = await client.get(
            "/api/v1/reports/stock-ledger/export",
            params={"format": "csv", "limit": "2", "cursor": token},
        )
        assert second_csv.status_code == 200, second_csv.text
        assert "x-next-page-token" not in second_csv.headers
        second_rows = list(csv.DictReader(io.StringIO(second_csv.text)))
        assert [row["location_id"] for row in second_rows] == ordered_locations[2:]
        assert [row["location_id"] for row in first_rows + second_rows] == ordered_locations

        last_json = await client.get(
            "/api/v1/reports/stock-ledger/export",
            params={"format": "json", "limit": "2", "cursor": token},
        )
        assert last_json.status_code == 200, last_json.text
        assert last_json.json()["next_cursor"] is None
        assert "x-next-page-token" not in last_json.headers

        # fields= projection: only requested columns are returned, but the continuation cursor is
        # still complete (order-key columns are selected internally), so paging reconstructs all rows.
        fields = "item_id,location_id"
        projected_first = await client.get(
            "/api/v1/reports/stock-ledger/export",
            params={"format": "csv", "limit": "2", "fields": fields},
        )
        assert projected_first.status_code == 200, projected_first.text
        projected_token = projected_first.headers.get("x-next-page-token")
        assert projected_token
        projected_reader = csv.DictReader(io.StringIO(projected_first.text))
        assert projected_reader.fieldnames == ["item_id", "location_id"]
        projected_first_rows = list(projected_reader)
        assert [row["location_id"] for row in projected_first_rows] == ordered_locations[:2]

        projected_second = await client.get(
            "/api/v1/reports/stock-ledger/export",
            params={"format": "csv", "limit": "2", "fields": fields, "cursor": projected_token},
        )
        assert projected_second.status_code == 200, projected_second.text
        assert "x-next-page-token" not in projected_second.headers
        projected_second_rows = list(csv.DictReader(io.StringIO(projected_second.text)))
        assert [row["location_id"] for row in projected_first_rows + projected_second_rows] == ordered_locations

        projected_json = await client.get(
            "/api/v1/reports/stock-ledger/export",
            params={"format": "json", "limit": "2", "fields": fields},
        )
        assert projected_json.status_code == 200, projected_json.text
        assert projected_json.headers.get("x-next-page-token") == projected_token
        assert projected_json.json()["next_cursor"] == projected_token
        assert all(set(row) == {"item_id", "location_id"} for row in projected_json.json()["items"])

        # Bad continuation token on the generic export is the same 400 as the summary export.
        bad_cursor = await client.get(
            "/api/v1/reports/stock-ledger/export",
            params={"format": "csv", "cursor": "not-base64!"},
        )
        assert bad_cursor.status_code == 400 and bad_cursor.json()["code"] == "REPORT_CURSOR_INVALID"

    # Empty result: empty CSV body / empty JSON envelope, no continuation header on either format.
    async with reporting_client_for(tenant_id=str(uuid.uuid4())) as empty_client:
        empty_json = await empty_client.get(
            "/api/v1/reports/stock-ledger/export", params={"format": "json", "limit": "2"},
        )
        assert empty_json.status_code == 200, empty_json.text
        assert empty_json.json()["items"] == [] and empty_json.json()["next_cursor"] is None
        assert "x-next-page-token" not in empty_json.headers
        empty_csv = await empty_client.get(
            "/api/v1/reports/stock-ledger/export", params={"format": "csv", "limit": "2"},
        )
        assert empty_csv.status_code == 200 and empty_csv.text == ""
        assert "x-next-page-token" not in empty_csv.headers


# --------------------------------------------------------------------------- Revenue read models
async def test_revenue_reports_are_registered_read_models(
    db_session, world, reporting_client_for,
) -> None:
    tenant_id = str(world["tenant_id"])
    async with reporting_client_for(tenant_id=tenant_id) as client:
        catalogue = await client.get("/api/v1/reports")
        assert catalogue.status_code == 200, catalogue.text
        body = catalogue.json()
        assert body["total"] == 23
        assert [entry["slug"] for entry in body["derived"]] == ["stock-ledger-summary"]
        slugs = {item["slug"] for item in body["items"]}
        assert {"revenue", "revenue-detail"} <= slugs
        for path in ("/api/v1/reports/revenue", "/api/v1/reports/revenue-detail"):
            response = await client.get(path)
            assert response.status_code == 200, (path, response.text)
            assert response.json()["items"] == []
        for path in ("/api/v1/reports/revenue/export", "/api/v1/reports/revenue-detail/export"):
            response = await client.get(path, params={"format": "json"})
            assert response.status_code == 200 and response.json()["items"] == [], (path, response.text)
            csv_response = await client.get(path, params={"format": "csv"})
            assert csv_response.status_code == 200 and csv_response.text == "", (path, csv_response.text)
        profitability = await client.get("/api/v1/reports/profitability")
        assert profitability.status_code == 200, profitability.text
