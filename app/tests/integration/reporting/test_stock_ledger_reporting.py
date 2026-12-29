"""D-13 / P4-2: typed Stock Ledger rows + NetSuite-shaped Stock Ledger period summary.

Runs on a disposable Postgres upgraded to the repo head. Every test seeds its own tenant through
the real ``LedgerService.post`` writer (no costing adapter: ``value_base`` is supplied explicitly),
so the fixtures are real append-only ledger facts and the summary is checked against independently
computed expectations. Each test's tenant is isolated and rolled back by the shared ``db_session``.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal

import pytest
from sqlalchemy import text

from app.api.schemas.reporting import StockLedgerRow, StockLedgerSummaryRow
from app.modules.inventory_ledger.service import LedgerService
from app.modules.reporting.summary import (
    INVENTORY_VALUE_ONLY_MOVEMENT_TYPES,
    SUMMARY_ORDER_KEY,
)
from app.tests.integration.inventory_ledger.conftest import _insert_location, _insert_status, seed_world

pytestmark = pytest.mark.integration

PERIOD_FROM = "2026-11-01"
PERIOD_TO = "2026-11-30"

STOCK_LEDGER_COLUMNS = {
    "tenant_id", "transaction_id", "line_id", "transaction_type", "transaction_date", "posting_at",
    "ledger_sequence", "source_doc_type", "source_doc_id", "external_ref", "cost_estimated",
    "item_id", "item_number", "item_name", "location_id", "location_code", "inventory_status_id",
    "status_code", "ownership", "lot_id", "lot_number", "serial_id", "serial_number", "qty_uom",
    "uom_id", "qty_base", "value_base", "value_txn", "unit_cost", "qty_class", "movement_type",
    "movement_direction", "class_ref", "department_ref", "subsidiary_ref", "cost_object_id",
    "effective_date",
}
SUMMARY_ROW_COLUMNS = {
    "item_id", "item_number", "item_name", "location_id", "location_code", "class_ref",
    "department_ref", "subsidiary_ref", "beginning_qty_on_hand", "beginning_average_cost",
    "beginning_value", "receipts_qty", "other_inputs_qty", "total_input_qty", "value_of_inputs",
    "last_receipt_date", "sales_qty", "other_outputs_qty", "total_output_qty", "value_of_outputs",
    "last_sales_date", "ending_qty_on_hand", "ending_average_cost", "ending_value",
}


@pytest.fixture()
async def world(db_session):
    return await seed_world(db_session, code_prefix="RPT")


# --------------------------------------------------------------------------- fixtures / helpers
def _mv(world, *, qty, value, item_id=None, location_id=None, movement_type="RECEIPT",
        ownership="OWNED", qty_class="ON_HAND", **extra):
    movement = {
        "item_id": str(item_id or world["item_id"]),
        "location_id": str(location_id or world["location_id"]),
        "inventory_status_id": str(world["status_id"]),
        "qty": str(qty),
        "value_base": str(value),
        "movement_type": movement_type,
        "ownership": ownership,
        "qty_class": qty_class,
    }
    movement.update(extra)
    return movement


async def _post(service, key, posting_type, transaction_date, movements, **extra):
    command = {
        "posting_type": posting_type,
        "transaction_date": transaction_date,
        "idempotency_key": f"rpt-{key}",
        "movements": movements,
    }
    command.update(extra)
    return await service.post(command)


async def _new_item(db_session, world, label):
    from app.modules.item_master.service import ItemMasterService

    service = ItemMasterService(db_session, world["tenant_id"])
    item = await service.create_item({
        "item_number": f"RPT-{label}-{uuid.uuid4().hex[:8]}",
        "display_name": f"Reporting {label}",
        "item_type_code": "INVENTORY",
    })
    return uuid.UUID(str(item["id"])), str(item["item_number"])


def _assert_dec(actual, expected, label=""):
    assert isinstance(actual, str), f"{label}: decimal must serialize as a string, got {type(actual)}"
    assert actual == expected, f"{label}: expected {expected}, got {actual}"
    assert Decimal(actual) == Decimal(expected), label
    # fixed-point view-scale representation: exactly 12 decimals, never scientific notation
    assert "." in actual and len(actual.split(".", 1)[1]) == 12, f"{label}: not fixed 12dp: {actual}"


_UNSET = object()


def _row_by_cell(rows, *, item_id=_UNSET, location_id=_UNSET, class_ref=_UNSET,
                 department_ref=_UNSET, subsidiary_ref=_UNSET):
    def _matches(row, key, expected):
        if expected is _UNSET:
            return True
        actual = row[key]
        if key in {"item_id", "location_id"} and expected is not None:
            return actual == str(expected)
        return actual == expected

    matches = [
        row for row in rows
        if _matches(row, "item_id", item_id)
        and _matches(row, "location_id", location_id)
        and _matches(row, "class_ref", class_ref)
        and _matches(row, "department_ref", department_ref)
        and _matches(row, "subsidiary_ref", subsidiary_ref)
    ]
    assert len(matches) == 1, f"expected one summary row, got {len(matches)}: {rows}"
    return matches[0]


# --------------------------------------------------------------------------- typed posting-line rows
async def test_typed_stock_ledger_rows_projection_paging_filters_and_scope(
    world, db_session, reporting_client_for,
) -> None:
    service = LedgerService(db_session, world["tenant_id"])
    receipt = await _post(
        service, "sl-receipt", "T-01", "2026-11-02",
        [_mv(world, qty="3", value="30", movement_type="RECEIPT", class_ref="CLASS-A",
             department_ref="DEPT-1", subsidiary_ref="SUB-1")],
        source_doc_type="ITEM_RECEIPT", external_ref="EXT-1",
    )
    adjustment = await _post(
        service, "sl-adjust", "T-07", "2026-11-03",
        [_mv(world, qty="-1", value="-10", movement_type="ADJUSTMENT", class_ref="CLASS-A",
             department_ref="DEPT-1", subsidiary_ref="SUB-1")],
    )

    # The typed row model covers every V-01 column (database introspection, not a copied list).
    view_columns = set((await db_session.execute(text(
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_schema = 'reporting' AND table_name = 'v_stock_ledger'"
    ))).scalars().all())
    assert set(StockLedgerRow.model_fields) == view_columns == STOCK_LEDGER_COLUMNS

    async with reporting_client_for(tenant_id=str(world["tenant_id"])) as client:
        response = await client.get("/api/v1/reports/stock-ledger")
        assert response.status_code == 200, response.text
        body = response.json()
        assert set(body) == {"items", "next_cursor", "freshness"}
        assert body["next_cursor"] is None
        assert body["freshness"]["view_name"] == "v_stock_ledger"
        assert set(body["freshness"]) == {
            "view_name", "materialized", "last_refreshed_at", "refresh_status",
            "max_staleness_seconds", "degraded",
        }
        assert len(body["items"]) == 2
        by_type = {row["transaction_type"]: row for row in body["items"]}
        assert set(by_type) == {"T-01", "T-07"}

        row = by_type["T-01"]
        assert set(row) == STOCK_LEDGER_COLUMNS  # full row: every typed column present (nulls explicit)
        assert row["tenant_id"] == str(world["tenant_id"])
        assert row["transaction_id"] == receipt["transaction_id"]
        assert uuid.UUID(row["transaction_id"]) and uuid.UUID(row["line_id"])
        assert row["transaction_type"] == "T-01"
        assert row["transaction_date"] == "2026-11-02" and row["effective_date"] == "2026-11-02"
        assert row["ledger_sequence"] == receipt["ledger_sequence"] and isinstance(row["ledger_sequence"], int)
        assert row["posting_at"].endswith("+00:00") and datetime.fromisoformat(row["posting_at"]).tzinfo
        assert row["source_doc_type"] == "ITEM_RECEIPT" and row["external_ref"] == "EXT-1"
        assert row["source_doc_id"] is None and row["cost_estimated"] is False
        assert row["item_id"] == str(world["item_id"]) and row["item_number"] == world["item_number"]
        assert row["item_name"] == "Ledger Item"
        assert row["location_id"] == str(world["location_id"]) and row["location_code"]
        assert row["inventory_status_id"] == str(world["status_id"]) and row["status_code"] == "AVAILABLE"
        assert row["ownership"] == "OWNED" and row["qty_class"] == "ON_HAND"
        assert row["movement_type"] == "RECEIPT" and row["movement_direction"] == "IN"
        assert row["class_ref"] == "CLASS-A" and row["department_ref"] == "DEPT-1"
        assert row["subsidiary_ref"] == "SUB-1"
        _assert_dec(row["qty_base"], "3.000000000000", "qty_base")
        _assert_dec(row["qty_uom"], "3.000000000000", "qty_uom")
        _assert_dec(row["value_base"], "30.000000000000", "value_base")
        _assert_dec(row["value_txn"], "30.000000000000", "value_txn")
        assert row["unit_cost"] is None and row["lot_id"] is None and row["serial_id"] is None
        assert row["cost_object_id"] is None and row["uom_id"] is None

        adj = by_type["T-07"]
        assert adj["transaction_id"] == adjustment["transaction_id"] and adj["ledger_sequence"] == 2
        assert adj["movement_type"] == "ADJUSTMENT" and adj["movement_direction"] == "OUT"
        _assert_dec(adj["qty_base"], "-1.000000000000", "adj qty_base")
        _assert_dec(adj["value_base"], "-10.000000000000", "adj value_base")

        # ``fields=`` keeps its projection semantics: only selected keys are present, no null padding.
        projected = await client.get("/api/v1/reports/stock-ledger", params={
            "fields": "item_id,location_id,qty_base,value_base,posting_at,transaction_date",
        })
        assert projected.status_code == 200, projected.text
        for item in projected.json()["items"]:
            assert set(item) == {"item_id", "location_id", "qty_base", "value_base", "posting_at",
                                 "transaction_date"}
        assert {item["qty_base"] for item in projected.json()["items"]} == {
            "3.000000000000", "-1.000000000000",
        }
        assert all(isinstance(item["qty_base"], str) for item in projected.json()["items"])

        # Cursor paging over (transaction_id, line_id): deterministic, no duplicates, terminates.
        first = await client.get("/api/v1/reports/stock-ledger", params={"limit": "1"})
        assert first.status_code == 200 and len(first.json()["items"]) == 1
        assert first.json()["next_cursor"]
        second = await client.get("/api/v1/reports/stock-ledger", params={
            "limit": "1", "cursor": first.json()["next_cursor"],
        })
        assert second.status_code == 200 and len(second.json()["items"]) == 1
        assert second.json()["next_cursor"] is None
        paged_ids = {first.json()["items"][0]["transaction_id"], second.json()["items"][0]["transaction_id"]}
        assert paged_ids == {receipt["transaction_id"], adjustment["transaction_id"]}

        # Existing + new dimension filters are honoured (class/department/subsidiary drilled down).
        by_item = await client.get("/api/v1/reports/stock-ledger", params={"item_id": str(world["item_id"])})
        assert len(by_item.json()["items"]) == 2
        other_item = await client.get("/api/v1/reports/stock-ledger", params={"item_id": str(uuid.uuid4())})
        assert other_item.status_code == 200 and other_item.json()["items"] == []
        tx_filter = await client.get("/api/v1/reports/stock-ledger", params={"transaction_type": "T-07"})
        assert [row["transaction_type"] for row in tx_filter.json()["items"]] == ["T-07"]
        source_filter = await client.get("/api/v1/reports/stock-ledger", params={"source_doc_type": "ITEM_RECEIPT"})
        assert [row["transaction_type"] for row in source_filter.json()["items"]] == ["T-01"]
        date_filter = await client.get("/api/v1/reports/stock-ledger", params={"date_from": "2026-11-03"})
        assert [row["transaction_type"] for row in date_filter.json()["items"]] == ["T-07"]
        class_filter = await client.get("/api/v1/reports/stock-ledger", params={"class_ref": "CLASS-A"})
        assert len(class_filter.json()["items"]) == 2
        dept_filter = await client.get("/api/v1/reports/stock-ledger", params={"department_ref": "DEPT-1"})
        assert len(dept_filter.json()["items"]) == 2
        sub_filter = await client.get("/api/v1/reports/stock-ledger", params={"subsidiary_ref": "SUB-1"})
        assert len(sub_filter.json()["items"]) == 2
        no_class = await client.get("/api/v1/reports/stock-ledger", params={"class_ref": "CLASS-B"})
        assert no_class.json()["items"] == []
        ownership_filter = await client.get("/api/v1/reports/stock-ledger", params={"ownership": "OWNED"})
        assert len(ownership_filter.json()["items"]) == 2
        assert (await client.get("/api/v1/reports/stock-ledger", params={"ownership": "CONSIGNED"})).json()["items"] == []

        # Existing error behaviour is unchanged.
        bad_field = await client.get("/api/v1/reports/stock-ledger", params={"fields": "definitely_not_a_column"})
        assert bad_field.status_code == 422 and bad_field.json()["code"] == "REPORT_FIELD_NOT_ALLOWED"
        bad_cursor = await client.get("/api/v1/reports/stock-ledger", params={"cursor": "not-base64!"})
        assert bad_cursor.status_code == 400 and bad_cursor.json()["code"] == "REPORT_CURSOR_INVALID"

        # Tenant scope: another tenant sees nothing (and no leakage through the summary either).
        async with reporting_client_for(tenant_id=str(uuid.uuid4())) as other:
            assert (await other.get("/api/v1/reports/stock-ledger")).json()["items"] == []
            other_summary = await other.get("/api/v1/reports/stock-ledger-summary", params={
                "date_from": PERIOD_FROM, "date_to": PERIOD_TO,
            })
            assert other_summary.status_code == 200 and other_summary.json()["items"] == []

    # Existing cost scope is required (reporting.read alone is not enough for cost-bearing reports).
    async with reporting_client_for(
        tenant_id=str(world["tenant_id"]), scopes=frozenset({"reporting.read"}),
    ) as read_only:
        for path in ("/api/v1/reports/stock-ledger",):
            denied = await read_only.get(path)
            assert denied.status_code == 403, denied.text
            assert denied.json()["code"] == "FORBIDDEN_SCOPE"
        denied_summary = await read_only.get("/api/v1/reports/stock-ledger-summary", params={
            "date_from": PERIOD_FROM, "date_to": PERIOD_TO,
        })
        assert denied_summary.status_code == 403
        assert denied_summary.json()["code"] == "FORBIDDEN_SCOPE"


# --------------------------------------------------------------------------- period summary: positive fixture
async def test_period_summary_positive_fixture_and_date_bounds(world, db_session, reporting_client_for) -> None:
    service = LedgerService(db_session, world["tenant_id"])
    item_a = world["item_id"]
    location_l1 = world["location_id"]
    location_l2 = await _insert_location(db_session, world["tenant_id"], code="RPT-L2")
    item_b, item_b_number = await _new_item(db_session, world, "B")
    item_c, item_c_number = await _new_item(db_session, world, "C")

    # ---- opening position, strictly before date_from: qty 10, value 100 + capitalised landed cost 10
    await _post(service, "open-1", "T-01", "2026-10-31", [
        _mv(world, qty="10", value="100", movement_type="RECEIPT"),
    ])
    await _post(service, "open-2", "T-26", "2026-10-31", [
        _mv(world, qty="0", value="10", movement_type="LANDED_COST"),
    ])
    # ---- period flows on item A @ L1 (each bucket and the receipt/sales dates)
    await _post(service, "p01", "T-01", "2026-11-01", [
        _mv(world, qty="4", value="48", movement_type="RECEIPT"),
    ])  # Receipts (inclusive lower bound)
    await _post(service, "p02", "T-07", "2026-11-02", [
        _mv(world, qty="2", value="22", movement_type="ADJUSTMENT"),
    ])  # Other Inv Inputs
    await _post(service, "p03", "T-13", "2026-11-03", [
        _mv(world, qty="3", value="33", movement_type="RETURN"),
    ])  # Other Inv Inputs
    await _post(service, "p04", "T-09", "2026-11-04", [
        _mv(world, qty="-2", value="-22", movement_type="TRANSFER"),
        _mv(world, location_id=location_l2, qty="2", value="22", movement_type="TRANSFER"),
    ])  # A@L1 Other Inv Outputs, A@L2 Other Inv Inputs
    await _post(service, "p05", "T-12", "2026-11-05", [
        _mv(world, qty="-5", value="-55", movement_type="FULFILLMENT"),
    ])  # Sales
    await _post(service, "p06", "T-03", "2026-11-06", [
        _mv(world, qty="-1", value="-11", movement_type="VENDOR_RETURN"),
    ])  # Other Inv Outputs
    await _post(service, "p07", "T-17", "2026-11-07", [
        _mv(world, qty="-1", value="-11", movement_type="WIP_ISSUE"),
    ])  # Other Inv Outputs
    await _post(service, "p08", "T-24", "2026-11-08", [
        _mv(world, qty="0", value="6", movement_type="REVALUATION"),
    ])  # capitalised value-only -> Value of Inputs
    await _post(service, "p09", "T-24", "2026-11-09", [
        _mv(world, qty="0", value="-4", movement_type="REVALUATION"),
    ])  # capitalised value-only -> Value of Outputs
    await _post(service, "p10", "T-15", "2026-11-10", [
        _mv(world, item_id=item_b, qty="1", value="20", movement_type="ASSEMBLY_BUILD"),
        _mv(world, qty="-2", value="-22", movement_type="ASSEMBLY_BUILD"),
    ])  # B@L1 Receipts; A@L1 Other Inv Outputs (components consumed)
    await _post(service, "p11", "T-16", "2026-11-11", [
        _mv(world, item_id=item_b, qty="-1", value="-20", movement_type="ASSEMBLY_UNBUILD"),
        _mv(world, qty="2", value="22", movement_type="ASSEMBLY_UNBUILD"),
    ])  # B@L1 Other Inv Outputs; A@L1 Other Inv Inputs (component returns)
    await _post(service, "p12", "T-18", "2026-11-12", [
        _mv(world, item_id=item_c, qty="2", value="30", movement_type="WIP_COMPLETION"),
        _mv(world, qty="-1", value="-11", movement_type="WIP_COMPLETION"),
    ])  # C@L1 Receipts; A@L1 Other Inv Outputs (backflush)
    await _post(service, "p13", "T-01", "2026-11-13", [
        _mv(world, qty="2", value="24", movement_type="RECEIPT"),
    ])
    await _post(service, "p14", "T-14", "2026-11-14", [
        _mv(world, qty="-1", value="-11", movement_type="KIT_FULFILLMENT"),
    ])  # Sales
    await _post(service, "p15", "T-08", "2026-11-15", [
        _mv(world, qty="-1", value="-11", movement_type="WORKSHEET"),
    ])  # Other Inv Outputs
    await _post(service, "p16", "T-01", "2026-11-16", [
        _mv(world, qty="1", value="12", movement_type="RECEIPT"),
    ])
    await _post(service, "p17", "T-20", "2026-11-18", [
        _mv(world, qty="1", value="11", movement_type="COUNT_VARIANCE"),
    ])  # Other Inv Inputs (adjustment-like)
    await _post(service, "p18", "T-12", "2026-11-20", [
        _mv(world, qty="-1", value="-11", movement_type="FULFILLMENT"),
    ])  # last sales date
    await _post(service, "p19", "T-01", "2026-11-30", [
        _mv(world, qty="1", value="11", movement_type="RECEIPT"),
    ])  # last receipt date; inclusive upper bound
    # ---- after the period: must not affect ending positions or dates
    await _post(service, "after-1", "T-01", "2026-12-01", [
        _mv(world, qty="5", value="50", movement_type="RECEIPT"),
    ])

    async with reporting_client_for(tenant_id=str(world["tenant_id"])) as client:
        response = await client.get("/api/v1/reports/stock-ledger-summary", params={
            "date_from": PERIOD_FROM, "date_to": PERIOD_TO,
        })
        assert response.status_code == 200, response.text
        body = response.json()
        assert set(body) == {"items", "next_cursor", "freshness", "as_of", "date_from", "date_to",
                             "currency_code"}
        assert body["next_cursor"] is None
        assert body["date_from"] == "2026-11-01" and body["date_to"] == "2026-11-30"
        assert body["currency_code"] == "USD"  # tenant base (primary) currency of value_base
        assert body["freshness"]["view_name"] == "v_stock_ledger"
        assert body["freshness"]["materialized"] is False
        as_of = datetime.fromisoformat(body["as_of"])
        assert as_of.tzinfo is not None
        assert as_of <= datetime.now(as_of.tzinfo)
        assert len(body["items"]) == 4
        assert set(StockLedgerSummaryRow.model_fields) == SUMMARY_ROW_COLUMNS
        for row in body["items"]:
            assert set(row) == SUMMARY_ROW_COLUMNS

        a_l1 = _row_by_cell(body["items"], location_id=location_l1, item_id=item_a)
        assert a_l1["item_id"] == str(item_a) and a_l1["location_id"] == str(location_l1)
        assert a_l1["item_number"] == world["item_number"] and a_l1["item_name"] == "Ledger Item"
        assert a_l1["item_number"] == world["item_number"] and a_l1["location_code"]
        assert (a_l1["class_ref"], a_l1["department_ref"], a_l1["subsidiary_ref"]) == (None, None, None)

        # Beginning: opening receipt (10/100) + capitalised landed cost (10) => qty 10, value 110, avg 11.
        _assert_dec(a_l1["beginning_qty_on_hand"], "10.000000000000", "A@L1 beginning qty")
        _assert_dec(a_l1["beginning_value"], "110.000000000000", "A@L1 beginning value")
        _assert_dec(a_l1["beginning_average_cost"], "11.000000000000", "A@L1 beginning avg")
        # Receipts: RECEIPT 4+2+1+1 = 8 qty, 48+24+12+11 = 95 value; ASSEMBLY_BUILD / WIP_COMPLETION
        # receipts land on their own items (B/C), not on A.
        _assert_dec(a_l1["receipts_qty"], "8.000000000000", "A@L1 receipts")
        _assert_dec(a_l1["other_inputs_qty"], "8.000000000000", "A@L1 other inputs")
        _assert_dec(a_l1["total_input_qty"], "16.000000000000", "A@L1 total input")
        # 95 receipts + 88 other-input value (22+33+22+11) + 6 revaluation = 189.
        _assert_dec(a_l1["value_of_inputs"], "189.000000000000", "A@L1 value of inputs")
        assert a_l1["last_receipt_date"] == "2026-11-30"
        # Sales: FULFILLMENT 5+1 and KIT_FULFILLMENT 1 => 7 qty, 55+11+11 = 77 value.
        _assert_dec(a_l1["sales_qty"], "7.000000000000", "A@L1 sales")
        _assert_dec(a_l1["other_outputs_qty"], "8.000000000000", "A@L1 other outputs")
        _assert_dec(a_l1["total_output_qty"], "15.000000000000", "A@L1 total output")
        # 77 sales + 88 other-output value + 4 revaluation = 169.
        _assert_dec(a_l1["value_of_outputs"], "169.000000000000", "A@L1 value of outputs")
        assert a_l1["last_sales_date"] == "2026-11-20"
        _assert_dec(a_l1["ending_qty_on_hand"], "11.000000000000", "A@L1 ending qty")
        _assert_dec(a_l1["ending_value"], "130.000000000000", "A@L1 ending value")
        _assert_dec(a_l1["ending_average_cost"], "11.818181818182", "A@L1 ending avg")

        # Item A @ L2: only the transfer-in leg (2 qty / 22 value).
        a_l2 = _row_by_cell(body["items"], item_id=item_a, location_id=location_l2)
        _assert_dec(a_l2["beginning_qty_on_hand"], "0.000000000000", "A@L2 beginning qty")
        assert a_l2["beginning_average_cost"] is None
        _assert_dec(a_l2["receipts_qty"], "0.000000000000", "A@L2 receipts")
        _assert_dec(a_l2["other_inputs_qty"], "2.000000000000", "A@L2 other inputs")
        _assert_dec(a_l2["value_of_inputs"], "22.000000000000", "A@L2 value of inputs")
        assert a_l2["last_receipt_date"] is None and a_l2["last_sales_date"] is None
        _assert_dec(a_l2["ending_qty_on_hand"], "2.000000000000", "A@L2 ending qty")
        _assert_dec(a_l2["ending_value"], "22.000000000000", "A@L2 ending value")
        _assert_dec(a_l2["ending_average_cost"], "11.000000000000", "A@L2 ending avg")

        # Item B @ L1: assembly build receipt then unbuild output -> zero ending, null ending average.
        b_l1 = _row_by_cell(body["items"], item_id=item_b, location_id=location_l1)
        assert b_l1["item_number"] == item_b_number and b_l1["item_name"] == "Reporting B"
        _assert_dec(b_l1["receipts_qty"], "1.000000000000", "B@L1 receipts (ASSEMBLY_BUILD)")
        _assert_dec(b_l1["value_of_inputs"], "20.000000000000", "B@L1 value of inputs")
        assert b_l1["last_receipt_date"] == "2026-11-10"
        _assert_dec(b_l1["other_outputs_qty"], "1.000000000000", "B@L1 other outputs (ASSEMBLY_UNBUILD)")
        _assert_dec(b_l1["value_of_outputs"], "20.000000000000", "B@L1 value of outputs")
        assert b_l1["last_sales_date"] is None
        _assert_dec(b_l1["ending_qty_on_hand"], "0.000000000000", "B@L1 ending qty")
        _assert_dec(b_l1["ending_value"], "0.000000000000", "B@L1 ending value")
        assert b_l1["ending_average_cost"] is None  # zero quantity -> average cost is null

        # Item C @ L1: WIP completion receipt (2 qty / 30 value).
        c_l1 = _row_by_cell(body["items"], item_id=item_c, location_id=location_l1)
        assert c_l1["item_number"] == item_c_number
        _assert_dec(c_l1["receipts_qty"], "2.000000000000", "C@L1 receipts (WIP_COMPLETION)")
        _assert_dec(c_l1["value_of_inputs"], "30.000000000000", "C@L1 value of inputs")
        assert c_l1["last_receipt_date"] == "2026-11-12"
        _assert_dec(c_l1["ending_qty_on_hand"], "2.000000000000", "C@L1 ending qty")
        _assert_dec(c_l1["ending_value"], "30.000000000000", "C@L1 ending value")
        _assert_dec(c_l1["ending_average_cost"], "15.000000000000", "C@L1 ending avg")
        assert c_l1["beginning_average_cost"] is None

        # Deterministic ordering: item_id, location_id, class_ref, department_ref, subsidiary_ref.
        ordering = [
            (row["item_id"], row["location_id"], row["class_ref"] or "",
             row["department_ref"] or "", row["subsidiary_ref"] or "")
            for row in body["items"]
        ]
        assert ordering == sorted(ordering)
        again = await client.get("/api/v1/reports/stock-ledger-summary", params={
            "date_from": PERIOD_FROM, "date_to": PERIOD_TO,
        })
        assert again.json()["items"] == body["items"]
        assert len(SUMMARY_ORDER_KEY) == 5

        # Cursor paging: limit=2 -> 2 + 2, same rows as the unpaged report, no duplicates.
        page1 = await client.get("/api/v1/reports/stock-ledger-summary", params={
            "date_from": PERIOD_FROM, "date_to": PERIOD_TO, "limit": "2",
        })
        assert page1.status_code == 200 and len(page1.json()["items"]) == 2
        assert page1.json()["next_cursor"]
        page2 = await client.get("/api/v1/reports/stock-ledger-summary", params={
            "date_from": PERIOD_FROM, "date_to": PERIOD_TO, "limit": "2",
            "cursor": page1.json()["next_cursor"],
        })
        assert page2.status_code == 200 and len(page2.json()["items"]) == 2
        assert page2.json()["next_cursor"] is None
        paged = page1.json()["items"] + page2.json()["items"]
        assert [row["item_id"] + row["location_id"] for row in paged] == [
            row["item_id"] + row["location_id"] for row in body["items"]
        ]
        assert len({(row["item_id"], row["location_id"]) for row in paged}) == 4

        # Narrower inclusive window 2026-11-05..2026-11-10: beginning includes 11-01..11-04 flows,
        # 11-05..11-10 are flows, 11-13..11-30 and the 12-01 receipt are outside the window.
        narrow = await client.get("/api/v1/reports/stock-ledger-summary", params={
            "date_from": "2026-11-05", "date_to": "2026-11-10",
        })
        assert narrow.status_code == 200, narrow.text
        narrow_rows = narrow.json()["items"]
        assert len(narrow_rows) == 3  # A@L1, A@L2 (opening carry), B@L1; C has no line <= 11-10
        n_a_l1 = _row_by_cell(narrow_rows, item_id=item_a, location_id=location_l1)
        _assert_dec(n_a_l1["beginning_qty_on_hand"], "17.000000000000", "narrow A@L1 beginning qty")
        _assert_dec(n_a_l1["beginning_value"], "191.000000000000", "narrow A@L1 beginning value")
        _assert_dec(n_a_l1["beginning_average_cost"], "11.235294117647", "narrow A@L1 beginning avg")
        _assert_dec(n_a_l1["receipts_qty"], "0.000000000000", "narrow A@L1 receipts")
        _assert_dec(n_a_l1["other_inputs_qty"], "0.000000000000", "narrow A@L1 other inputs")
        _assert_dec(n_a_l1["value_of_inputs"], "6.000000000000", "narrow A@L1 value of inputs")
        assert n_a_l1["last_receipt_date"] is None
        _assert_dec(n_a_l1["sales_qty"], "5.000000000000", "narrow A@L1 sales")
        _assert_dec(n_a_l1["other_outputs_qty"], "4.000000000000", "narrow A@L1 other outputs")
        _assert_dec(n_a_l1["value_of_outputs"], "103.000000000000", "narrow A@L1 value of outputs")
        assert n_a_l1["last_sales_date"] == "2026-11-05"
        _assert_dec(n_a_l1["ending_qty_on_hand"], "8.000000000000", "narrow A@L1 ending qty")
        _assert_dec(n_a_l1["ending_value"], "94.000000000000", "narrow A@L1 ending value")
        _assert_dec(n_a_l1["ending_average_cost"], "11.750000000000", "narrow A@L1 ending avg")
        n_a_l2 = _row_by_cell(narrow_rows, item_id=item_a, location_id=location_l2)
        _assert_dec(n_a_l2["beginning_qty_on_hand"], "2.000000000000", "narrow A@L2 beginning qty")
        _assert_dec(n_a_l2["beginning_value"], "22.000000000000", "narrow A@L2 beginning value")
        _assert_dec(n_a_l2["beginning_average_cost"], "11.000000000000", "narrow A@L2 beginning avg")
        n_b_l1 = _row_by_cell(narrow_rows, item_id=item_b, location_id=location_l1)
        _assert_dec(n_b_l1["receipts_qty"], "1.000000000000", "narrow B@L1 receipts")
        assert n_b_l1["last_receipt_date"] == "2026-11-10"
        _assert_dec(n_b_l1["ending_qty_on_hand"], "1.000000000000", "narrow B@L1 ending qty")
        _assert_dec(n_b_l1["ending_average_cost"], "20.000000000000", "narrow B@L1 ending avg")
        assert all(row["item_id"] != str(item_c) for row in narrow_rows)

    # Cross-check the roll-forward against the authoritative on-hand balance projection:
    # ending at 2026-11-30 (11 qty) + the 2026-12-01 receipt (5) = current balance 16 for A@L1.
    balance_qty = await db_session.scalar(text(
        "SELECT COALESCE(SUM(qty_on_hand), 0) FROM inventory_ledger.inventory_balance "
        "WHERE tenant_id = :tenant AND item_id = :item AND location_id = :location AND qty_class = 'ON_HAND'"
    ), {"tenant": world["tenant_id"], "item": item_a, "location": location_l1})
    assert Decimal(str(balance_qty)) == Decimal("16"), balance_qty


# --------------------------------------------------------------------------- transfer-order / in-transit / reversal
async def test_period_summary_transfer_order_intransit_and_reversal_mapping(
    world, db_session, reporting_client_for,
) -> None:
    service = LedgerService(db_session, world["tenant_id"])
    item_a = world["item_id"]
    location_l2 = await _insert_location(db_session, world["tenant_id"], code="RPT-L2")
    await _post(service, "open", "T-01", "2026-10-31", [
        _mv(world, qty="10", value="100", movement_type="RECEIPT"),
    ])
    # T-10: on-hand leaves L1, in-transit lands at the D-02 holder (L2 here).
    await _post(service, "to-fulfil", "T-10", "2026-11-05", [
        _mv(world, qty="-2", value="-20", movement_type="TO_FULFILLMENT"),
        _mv(world, location_id=location_l2, qty="2", value="20", movement_type="TO_FULFILLMENT",
             qty_class="IN_TRANSIT"),
    ])
    # T-11: in-transit leaves L2, on-hand arrives at L2.
    await _post(service, "to-receive", "T-11", "2026-11-08", [
        _mv(world, location_id=location_l2, qty="-2", value="-20", movement_type="TO_RECEIPT",
             qty_class="IN_TRANSIT"),
        _mv(world, location_id=location_l2, qty="2", value="20", movement_type="TO_RECEIPT"),
    ])
    # An in-period adjustment followed by its real reversal: +3 input then -3 output at the same date.
    adjusted = await _post(service, "adjust", "T-07", "2026-11-10", [
        _mv(world, qty="3", value="30", movement_type="ADJUSTMENT"),
    ])
    reversed_result = await service.reverse(adjusted["transaction_id"], reason="reporting test",
                                            idempotency_key="rpt-rev-1")
    assert reversed_result["reversal_of_transaction_id"] == adjusted["transaction_id"]

    async with reporting_client_for(tenant_id=str(world["tenant_id"])) as client:
        response = await client.get("/api/v1/reports/stock-ledger-summary", params={
            "date_from": PERIOD_FROM, "date_to": PERIOD_TO,
        })
        assert response.status_code == 200, response.text
        rows = response.json()["items"]
        assert len(rows) == 2  # A@L1 and A@L2; the IN_TRANSIT legs never create an on-hand row

        a_l1 = _row_by_cell(rows, item_id=item_a, location_id=world["location_id"])
        _assert_dec(a_l1["beginning_qty_on_hand"], "10.000000000000", "A@L1 beginning qty")
        _assert_dec(a_l1["other_inputs_qty"], "3.000000000000", "A@L1 other inputs (adjustment)")
        _assert_dec(a_l1["other_outputs_qty"], "5.000000000000", "A@L1 other outputs (TO fulfil 2 + reversal 3)")
        _assert_dec(a_l1["value_of_inputs"], "30.000000000000", "A@L1 value of inputs")
        _assert_dec(a_l1["value_of_outputs"], "50.000000000000", "A@L1 value of outputs")
        _assert_dec(a_l1["ending_qty_on_hand"], "8.000000000000", "A@L1 ending qty")
        _assert_dec(a_l1["ending_value"], "80.000000000000", "A@L1 ending value")
        _assert_dec(a_l1["ending_average_cost"], "10.000000000000", "A@L1 ending avg")
        assert a_l1["last_receipt_date"] is None and a_l1["last_sales_date"] is None

        a_l2 = _row_by_cell(rows, item_id=item_a, location_id=location_l2)
        # Only the ON_HAND TO_RECEIPT leg counts: 2 qty / 20 value. The IN_TRANSIT +2/-2 legs
        # (which would otherwise add 2 more inputs and 2 more outputs) are excluded.
        _assert_dec(a_l2["receipts_qty"], "0.000000000000", "A@L2 receipts (TO receipt is transfer activity)")
        _assert_dec(a_l2["other_inputs_qty"], "2.000000000000", "A@L2 other inputs")
        _assert_dec(a_l2["other_outputs_qty"], "0.000000000000", "A@L2 other outputs (IN_TRANSIT excluded)")
        _assert_dec(a_l2["total_input_qty"], "2.000000000000", "A@L2 total input")
        _assert_dec(a_l2["total_output_qty"], "0.000000000000", "A@L2 total output")
        _assert_dec(a_l2["value_of_inputs"], "20.000000000000", "A@L2 value of inputs")
        _assert_dec(a_l2["value_of_outputs"], "0.000000000000", "A@L2 value of outputs")
        _assert_dec(a_l2["ending_qty_on_hand"], "2.000000000000", "A@L2 ending qty")
        _assert_dec(a_l2["ending_value"], "20.000000000000", "A@L2 ending value")
        assert a_l2["last_receipt_date"] is None  # TO_RECEIPT is Other Inv Inputs, not Receipts

        # The posting-line ledger still exposes the IN_TRANSIT rows and the REVERSAL row (unchanged).
        raw = await client.get("/api/v1/reports/stock-ledger", params={"item_id": str(item_a)})
        assert raw.status_code == 200
        raw_types = [row["movement_type"] for row in raw.json()["items"]]
        assert raw_types.count("TO_FULFILLMENT") == 2 and raw_types.count("TO_RECEIPT") == 2
        in_transit = [row for row in raw.json()["items"] if row["qty_class"] == "IN_TRANSIT"]
        assert len(in_transit) == 2
        assert [row for row in raw.json()["items"] if row["movement_type"] == "REVERSAL"]


# --------------------------------------------------------------------------- value-only mapping
async def test_period_summary_value_only_classes(world, db_session, reporting_client_for) -> None:
    service = LedgerService(db_session, world["tenant_id"])
    await _post(service, "open-receipt", "T-01", "2026-10-31", [
        _mv(world, qty="10", value="100", movement_type="RECEIPT"),
    ])
    await _post(service, "open-reval", "T-24", "2026-10-31", [
        _mv(world, qty="0", value="5", movement_type="REVALUATION"),
    ])  # capitalised revaluation before the period -> beginning value 105
    # capitalising value-only classes: T-24 revaluation, T-26 landed cost
    await _post(service, "reval-up", "T-24", "2026-11-02", [
        _mv(world, qty="0", value="6", movement_type="REVALUATION"),
    ])
    await _post(service, "reval-down", "T-24", "2026-11-03", [
        _mv(world, qty="0", value="-4", movement_type="REVALUATION"),
    ])
    await _post(service, "landed", "T-26", "2026-11-04", [
        _mv(world, qty="0", value="3", movement_type="LANDED_COST"),
    ])
    # non-inventory value-only classes: must NOT move beginning/ending inventory value or value columns
    await _post(service, "cogs-adj-up", "T-25", "2026-11-05", [
        _mv(world, qty="0", value="7", movement_type="COGS_ADJUST"),
    ])
    await _post(service, "cogs-adj-down", "T-25", "2026-11-06", [
        _mv(world, qty="0", value="-2", movement_type="COGS_ADJUST"),
    ])
    await _post(service, "cost-only", "T-04", "2026-11-07", [
        _mv(world, qty="0", value="9", movement_type="COST_ONLY"),
    ])
    await _post(service, "variance", "T-06", "2026-11-08", [
        _mv(world, qty="0", value="-5", movement_type="VARIANCE"),
    ])
    await _post(service, "dropship", "T-28", "2026-11-09", [
        _mv(world, qty="0", value="8", movement_type="DROP_SHIP"),
    ])
    await _post(service, "wip-close", "T-19", "2026-11-10", [
        _mv(world, qty="0", value="4", movement_type="COST_ONLY"),
    ])
    await _post(service, "receipt", "T-01", "2026-11-11", [
        _mv(world, qty="2", value="20", movement_type="RECEIPT"),
    ])

    # The non-capitalising postings are real ledger facts (visible in the posting-line report) ...
    excluded_counts = dict((await db_session.execute(text(
        "SELECT movement_type, count(*) FROM reporting.v_stock_ledger "
        "WHERE tenant_id = :tenant AND movement_type IN ('COGS_ADJUST','COST_ONLY','VARIANCE','DROP_SHIP') "
        "GROUP BY movement_type"
    ), {"tenant": world["tenant_id"]})).all())
    assert excluded_counts == {"COGS_ADJUST": 2, "COST_ONLY": 2, "VARIANCE": 1, "DROP_SHIP": 1}

    async with reporting_client_for(tenant_id=str(world["tenant_id"])) as client:
        response = await client.get("/api/v1/reports/stock-ledger-summary", params={
            "date_from": PERIOD_FROM, "date_to": PERIOD_TO,
        })
        assert response.status_code == 200, response.text
        rows = response.json()["items"]
        assert len(rows) == 1
        row = rows[0]
        _assert_dec(row["beginning_qty_on_hand"], "10.000000000000", "beginning qty")
        _assert_dec(row["beginning_value"], "105.000000000000", "beginning value (includes opening reval)")
        _assert_dec(row["beginning_average_cost"], "10.500000000000", "beginning avg")
        _assert_dec(row["receipts_qty"], "2.000000000000", "receipts")
        # 20 receipt + 6 reval-up + 3 landed = 29; COGS_ADJUST/COST_ONLY/VARIANCE/DROP_SHIP excluded.
        _assert_dec(row["value_of_inputs"], "29.000000000000", "value of inputs")
        _assert_dec(row["value_of_outputs"], "4.000000000000", "value of outputs (reval-down only)")
        _assert_dec(row["sales_qty"], "0.000000000000", "sales")
        _assert_dec(row["other_outputs_qty"], "0.000000000000", "other outputs")
        _assert_dec(row["ending_qty_on_hand"], "12.000000000000", "ending qty")
        _assert_dec(row["ending_value"], "130.000000000000", "ending value")
        _assert_dec(row["ending_average_cost"], "10.833333333333", "ending avg")
        assert row["last_receipt_date"] == "2026-11-11"
        assert row["last_sales_date"] is None
    assert {"REVALUATION", "LANDED_COST"} <= INVENTORY_VALUE_ONLY_MOVEMENT_TYPES


# --------------------------------------------------------------------------- zero / negative values
async def test_period_summary_zero_and_negative_values(world, db_session, reporting_client_for) -> None:
    service = LedgerService(db_session, world["tenant_id"])
    item_z, _ = await _new_item(db_session, world, "Z")  # fully sold out -> zero ending, null average
    item_n, _ = await _new_item(db_session, world, "N")  # negative ending value / negative average cost
    item_q, _ = await _new_item(db_session, world, "Q")  # negative ending quantity (policy ALLOW)

    await _post(service, "z-open", "T-01", "2026-10-31", [
        _mv(world, item_id=item_z, qty="2", value="20", movement_type="RECEIPT"),
    ])
    await _post(service, "z-sale", "T-12", "2026-11-05", [
        _mv(world, item_id=item_z, qty="-2", value="-20", movement_type="FULFILLMENT"),
    ])
    await _post(service, "n-open", "T-01", "2026-10-31", [
        _mv(world, item_id=item_n, qty="5", value="50", movement_type="RECEIPT"),
    ])
    await _post(service, "n-reval-down", "T-24", "2026-11-06", [
        _mv(world, item_id=item_n, qty="0", value="-80", movement_type="REVALUATION"),
    ])
    await _post(service, "n-zero-adjust", "T-07", "2026-11-07", [
        _mv(world, item_id=item_n, qty="1", value="0", movement_type="ADJUSTMENT"),
    ])  # zero-value input still counts 1 qty
    # Allow negative on-hand for this tenant only (the report must handle negative ending quantity).
    await db_session.execute(text(
        "INSERT INTO platform.tenant_setting (id, tenant_id, namespace, key, value, value_type) "
        "VALUES (:id, :tenant, 'inventory', 'negative_inventory_policy', CAST('\"ALLOW\"' AS jsonb), 'STRING')"
    ), {"id": uuid.uuid4(), "tenant": world["tenant_id"]})
    await _post(service, "q-open", "T-01", "2026-10-31", [
        _mv(world, item_id=item_q, qty="1", value="10", movement_type="RECEIPT"),
    ])
    await _post(service, "q-oversell", "T-12", "2026-11-08", [
        _mv(world, item_id=item_q, qty="-3", value="-20", movement_type="FULFILLMENT"),
    ])

    async with reporting_client_for(tenant_id=str(world["tenant_id"])) as client:
        response = await client.get("/api/v1/reports/stock-ledger-summary", params={
            "date_from": PERIOD_FROM, "date_to": PERIOD_TO,
        })
        assert response.status_code == 200, response.text
        rows = response.json()["items"]
        assert len(rows) == 3

        z = _row_by_cell(rows, item_id=item_z)
        _assert_dec(z["beginning_qty_on_hand"], "2.000000000000", "Z beginning qty")
        _assert_dec(z["beginning_average_cost"], "10.000000000000", "Z beginning avg")
        _assert_dec(z["sales_qty"], "2.000000000000", "Z sales")
        _assert_dec(z["value_of_outputs"], "20.000000000000", "Z value of outputs")
        _assert_dec(z["ending_qty_on_hand"], "0.000000000000", "Z ending qty zero")
        _assert_dec(z["ending_value"], "0.000000000000", "Z ending value zero")
        assert z["ending_average_cost"] is None  # zero quantity -> null, never divide by zero
        assert z["last_sales_date"] == "2026-11-05"

        n = _row_by_cell(rows, item_id=item_n)
        _assert_dec(n["beginning_qty_on_hand"], "5.000000000000", "N beginning qty")
        _assert_dec(n["beginning_value"], "50.000000000000", "N beginning value")
        _assert_dec(n["other_inputs_qty"], "1.000000000000", "N other inputs (zero-value adjustment)")
        _assert_dec(n["value_of_inputs"], "0.000000000000", "N value of inputs (zero value)")
        _assert_dec(n["value_of_outputs"], "80.000000000000", "N value of outputs (negative revaluation)")
        _assert_dec(n["ending_qty_on_hand"], "6.000000000000", "N ending qty")
        _assert_dec(n["ending_value"], "-30.000000000000", "N ending value negative")
        _assert_dec(n["ending_average_cost"], "-5.000000000000", "N ending avg negative")
        assert n["last_receipt_date"] is None and n["last_sales_date"] is None
        # Roll-forward identity holds with negative value: 50 + 0 - 80 = -30.
        assert Decimal(n["ending_value"]) == Decimal(n["beginning_value"]) + Decimal(n["value_of_inputs"]) - Decimal(n["value_of_outputs"])

        q = _row_by_cell(rows, item_id=item_q)
        _assert_dec(q["beginning_qty_on_hand"], "1.000000000000", "Q beginning qty")
        _assert_dec(q["beginning_value"], "10.000000000000", "Q beginning value")
        _assert_dec(q["sales_qty"], "3.000000000000", "Q sales")
        _assert_dec(q["value_of_outputs"], "20.000000000000", "Q value of outputs")
        _assert_dec(q["ending_qty_on_hand"], "-2.000000000000", "Q ending qty negative")
        _assert_dec(q["ending_value"], "-10.000000000000", "Q ending value negative")
        _assert_dec(q["ending_average_cost"], "5.000000000000", "Q ending avg = value / qty")
        assert q["last_sales_date"] == "2026-11-08"
        assert Decimal(q["ending_qty_on_hand"]) == Decimal(q["beginning_qty_on_hand"]) + Decimal(q["total_input_qty"]) - Decimal(q["total_output_qty"])


# --------------------------------------------------------------------------- grain + filters + cursor
async def test_period_summary_dimension_grain_filters_and_cursor(world, db_session, reporting_client_for) -> None:
    service = LedgerService(db_session, world["tenant_id"])
    item_d, item_d_number = await _new_item(db_session, world, "D")
    location_l1 = world["location_id"]
    location_l2 = await _insert_location(db_session, world["tenant_id"], code="RPT-L2")
    hold_status = await _insert_status(db_session, world["tenant_id"], code="HOLD")

    def _d(**extra):
        return _mv(world, item_id=item_d, **extra)

    await _post(service, "g1", "T-01", "2026-10-31", [
        _d(qty="5", value="50", class_ref="CLASS-A", department_ref="DEPT-1", subsidiary_ref="SUB-1"),
    ])  # opening
    await _post(service, "g2", "T-01", "2026-11-02", [
        _d(qty="1", value="12", class_ref="CLASS-A", department_ref="DEPT-1", subsidiary_ref="SUB-1"),
    ])
    await _post(service, "g3", "T-01", "2026-11-03", [
        _d(qty="2", value="20", class_ref="CLASS-B", department_ref="DEPT-1", subsidiary_ref="SUB-1"),
    ])
    await _post(service, "g4", "T-01", "2026-11-04", [
        _d(qty="3", value="30"),
    ])  # no class/department/subsidiary
    await _post(service, "g5", "T-07", "2026-11-05", [
        _d(qty="1", value="10", movement_type="ADJUSTMENT", class_ref="CLASS-B",
           department_ref="DEPT-2", subsidiary_ref="SUB-2"),
    ])
    await _post(service, "g6", "T-01", "2026-11-06", [
        _d(location_id=location_l2, qty="4", value="40", class_ref="CLASS-A",
           department_ref="DEPT-1", subsidiary_ref="SUB-1"),
    ])
    await _post(service, "g7", "T-12", "2026-11-07", [
        _d(qty="-1", value="-12", movement_type="FULFILLMENT", class_ref="CLASS-A",
           department_ref="DEPT-1", subsidiary_ref="SUB-1"),
    ])
    await _post(service, "g8", "T-01", "2026-11-08", [
        _d(qty="1", value="10", inventory_status_id=str(hold_status)),
    ])  # HOLD status, no class/dimension

    async with reporting_client_for(tenant_id=str(world["tenant_id"])) as client:
        base = {"date_from": PERIOD_FROM, "date_to": PERIOD_TO}

        async def _get(**params):
            response = await client.get("/api/v1/reports/stock-ledger-summary", params=base | params)
            assert response.status_code == 200, response.text
            return response.json()["items"]

        rows = await _get()
        assert len(rows) == 5
        cells = {
            (row["location_id"], row["class_ref"], row["department_ref"], row["subsidiary_ref"])
            for row in rows
        }
        assert cells == {
            (str(location_l1), "CLASS-A", "DEPT-1", "SUB-1"),
            (str(location_l1), "CLASS-B", "DEPT-1", "SUB-1"),
            (str(location_l1), None, None, None),
            (str(location_l1), "CLASS-B", "DEPT-2", "SUB-2"),
            (str(location_l2), "CLASS-A", "DEPT-1", "SUB-1"),
        }
        r1 = _row_by_cell(rows, location_id=location_l1, class_ref="CLASS-A")
        assert r1["item_id"] == str(item_d) and r1["item_number"] == item_d_number
        _assert_dec(r1["beginning_qty_on_hand"], "5.000000000000", "R1 beginning qty")
        _assert_dec(r1["beginning_average_cost"], "10.000000000000", "R1 beginning avg")
        _assert_dec(r1["receipts_qty"], "1.000000000000", "R1 receipts")
        _assert_dec(r1["sales_qty"], "1.000000000000", "R1 sales")
        _assert_dec(r1["ending_qty_on_hand"], "5.000000000000", "R1 ending qty")
        _assert_dec(r1["ending_value"], "50.000000000000", "R1 ending value")
        r3 = _row_by_cell(rows, location_id=location_l1, class_ref=None)
        _assert_dec(r3["receipts_qty"], "4.000000000000", "R3 receipts (AVAILABLE 3 + HOLD 1)")
        _assert_dec(r3["value_of_inputs"], "40.000000000000", "R3 value of inputs")
        _assert_dec(r3["ending_average_cost"], "10.000000000000", "R3 ending avg")
        r4 = _row_by_cell(rows, location_id=location_l1, class_ref="CLASS-B", department_ref="DEPT-2")
        _assert_dec(r4["other_inputs_qty"], "1.000000000000", "R4 other inputs")
        _assert_dec(r4["ending_qty_on_hand"], "1.000000000000", "R4 ending qty")
        r5 = _row_by_cell(rows, location_id=location_l2, class_ref="CLASS-A")
        _assert_dec(r5["receipts_qty"], "4.000000000000", "R5 receipts")
        _assert_dec(r5["ending_value"], "40.000000000000", "R5 ending value")

        # Optional filters: item / location / class / department / subsidiary / status / ownership.
        assert len(await _get(item_id=str(item_d))) == 5
        assert len(await _get(item_id=str(uuid.uuid4()))) == 0
        assert len(await _get(location_id=str(location_l1))) == 4
        l2_rows = await _get(location_id=str(location_l2))
        assert len(l2_rows) == 1 and l2_rows[0]["item_id"] == str(item_d)
        class_a = await _get(class_ref="CLASS-A")
        assert len(class_a) == 2 and all(row["class_ref"] == "CLASS-A" for row in class_a)
        class_b = await _get(class_ref="CLASS-B")
        assert len(class_b) == 2 and all(row["class_ref"] == "CLASS-B" for row in class_b)
        assert len(await _get(department_ref="DEPT-2")) == 1
        assert len(await _get(subsidiary_ref="SUB-2")) == 1
        assert len(await _get(class_ref="CLASS-B", department_ref="DEPT-2")) == 1
        assert len(await _get(class_ref="CLASS-B", subsidiary_ref="SUB-1")) == 1
        # Status filter: default status AVAILABLE row has receipts 3/30; HOLD row only 1/10.
        avail_rows = await _get(status_id=str(world["status_id"]))
        assert len(avail_rows) == 5
        avail_r3 = _row_by_cell(avail_rows, location_id=location_l1, class_ref=None)
        _assert_dec(avail_r3["receipts_qty"], "3.000000000000", "AVAILABLE-only receipts")
        hold_rows = await _get(status_id=str(hold_status))
        assert len(hold_rows) == 1
        hold_r3 = hold_rows[0]
        assert (hold_r3["class_ref"], hold_r3["department_ref"], hold_r3["subsidiary_ref"]) == (None, None, None)
        _assert_dec(hold_r3["receipts_qty"], "1.000000000000", "HOLD-only receipts")
        _assert_dec(hold_r3["value_of_inputs"], "10.000000000000", "HOLD-only value")
        assert await _get(status_id=str(uuid.uuid4())) == []
        # Ownership filter (all rows are OWNED; CONSIGNED is empty).
        assert len(await _get(ownership="OWNED")) == 5
        assert await _get(ownership="CONSIGNED") == []

        # Cursor paging (limit=2 -> 2+2+1) reproduces the full deterministic ordering.
        first = await client.get("/api/v1/reports/stock-ledger-summary", params=base | {"limit": "2"})
        assert first.status_code == 200 and len(first.json()["items"]) == 2
        assert first.json()["next_cursor"]
        second = await client.get("/api/v1/reports/stock-ledger-summary", params=base | {
            "limit": "2", "cursor": first.json()["next_cursor"],
        })
        assert len(second.json()["items"]) == 2 and second.json()["next_cursor"]
        third = await client.get("/api/v1/reports/stock-ledger-summary", params=base | {
            "limit": "2", "cursor": second.json()["next_cursor"],
        })
        assert len(third.json()["items"]) == 1 and third.json()["next_cursor"] is None
        paged_rows = first.json()["items"] + second.json()["items"] + third.json()["items"]
        assert paged_rows == rows
        assert len({(row["item_id"], row["location_id"], row["class_ref"], row["department_ref"],
                     row["subsidiary_ref"]) for row in paged_rows}) == 5
        # Repeating the query returns byte-identical rows (deterministic order + values).
        assert await _get() == rows


# --------------------------------------------------------------------------- ownership / consigned mapping
async def test_period_summary_ownership_filter_and_consigned_mapping(
    world, db_session, reporting_client_for,
) -> None:
    service = LedgerService(db_session, world["tenant_id"])
    await _post(service, "owned-receipt", "T-01", "2026-11-02", [
        _mv(world, qty="10", value="100", movement_type="RECEIPT", ownership="OWNED"),
    ])
    await _post(service, "consigned-receipt", "T-21", "2026-11-03", [
        _mv(world, qty="5", value="50", movement_type="CONSIGNED_RECEIPT", ownership="CONSIGNED"),
    ])
    await _post(service, "consigned-adjust", "T-23", "2026-11-04", [
        _mv(world, qty="-1", value="-10", movement_type="CONSIGNED_ADJUST", ownership="CONSIGNED"),
    ])
    await _post(service, "consigned-ownership", "T-22", "2026-11-05", [
        _mv(world, qty="-2", value="-20", movement_type="CONSIGNED_OWNERSHIP", ownership="CONSIGNED"),
        _mv(world, qty="2", value="20", movement_type="CONSIGNED_OWNERSHIP", ownership="OWNED"),
    ])

    async with reporting_client_for(tenant_id=str(world["tenant_id"])) as client:
        base = {"date_from": PERIOD_FROM, "date_to": PERIOD_TO}

        async def _row(**params):
            response = await client.get("/api/v1/reports/stock-ledger-summary", params=base | params)
            assert response.status_code == 200, response.text
            assert len(response.json()["items"]) == 1, response.text
            return response.json()["items"][0]

        # Default: all ownerships at the item/location grain; the two ownership-transfer legs net.
        all_row = await _row()
        _assert_dec(all_row["receipts_qty"], "10.000000000000", "all receipts (T-01 only)")
        _assert_dec(all_row["other_inputs_qty"], "7.000000000000", "all other inputs (5 consigned receipt + 2 ownership-in)")
        _assert_dec(all_row["value_of_inputs"], "170.000000000000", "all value of inputs (100 receipt + 50 + 20)")
        _assert_dec(all_row["other_outputs_qty"], "3.000000000000", "all other outputs (1 consigned adj + 2 ownership-out)")
        _assert_dec(all_row["value_of_outputs"], "30.000000000000", "all value of outputs")
        _assert_dec(all_row["ending_qty_on_hand"], "14.000000000000", "all ending qty")
        _assert_dec(all_row["ending_value"], "140.000000000000", "all ending value")
        _assert_dec(all_row["ending_average_cost"], "10.000000000000", "all ending avg")
        assert all_row["last_receipt_date"] == "2026-11-02"  # CONSIGNED_RECEIPT is Other Inv Inputs

        owned = await _row(ownership="OWNED")
        _assert_dec(owned["receipts_qty"], "10.000000000000", "OWNED receipts")
        _assert_dec(owned["other_inputs_qty"], "2.000000000000", "OWNED other inputs")
        _assert_dec(owned["other_outputs_qty"], "0.000000000000", "OWNED other outputs")
        _assert_dec(owned["value_of_inputs"], "120.000000000000", "OWNED value of inputs")
        _assert_dec(owned["ending_qty_on_hand"], "12.000000000000", "OWNED ending qty")
        _assert_dec(owned["ending_value"], "120.000000000000", "OWNED ending value")

        consigned = await _row(ownership="CONSIGNED")
        _assert_dec(consigned["receipts_qty"], "0.000000000000", "CONSIGNED receipts")
        _assert_dec(consigned["other_inputs_qty"], "5.000000000000", "CONSIGNED other inputs")
        _assert_dec(consigned["other_outputs_qty"], "3.000000000000", "CONSIGNED other outputs")
        _assert_dec(consigned["value_of_inputs"], "50.000000000000", "CONSIGNED value of inputs")
        _assert_dec(consigned["value_of_outputs"], "30.000000000000", "CONSIGNED value of outputs")
        _assert_dec(consigned["ending_qty_on_hand"], "2.000000000000", "CONSIGNED ending qty")
        _assert_dec(consigned["ending_value"], "20.000000000000", "CONSIGNED ending value")
        assert consigned["last_receipt_date"] is None

        empty = await client.get("/api/v1/reports/stock-ledger-summary", params=base | {"ownership": "IN_TRANSIT"})
        assert empty.status_code == 200 and empty.json()["items"] == []


# --------------------------------------------------------------------------- data scope / tenant scope
async def test_period_summary_data_scope_and_tenant_isolation(world, db_session, reporting_client_for) -> None:
    service = LedgerService(db_session, world["tenant_id"])
    location_l1 = world["location_id"]
    location_l2 = await _insert_location(db_session, world["tenant_id"], code="RPT-L2")
    await _post(service, "s1", "T-01", "2026-11-02", [
        _mv(world, qty="10", value="100", movement_type="RECEIPT", class_ref="CLASS-A"),
    ])
    await _post(service, "s2", "T-01", "2026-11-03", [
        _mv(world, location_id=location_l2, qty="5", value="50", movement_type="RECEIPT", class_ref="CLASS-B"),
    ])

    async def _add_scope(scope_type: str, scope_value: str) -> None:
        await db_session.execute(text(
            "INSERT INTO platform.user_data_scope "
            "(id, tenant_id, user_id, scope_type, scope_value, include_descendants) "
            "VALUES (:id, :tenant, :user, :kind, :value, false)"
        ), {"id": uuid.uuid4(), "tenant": world["tenant_id"], "user": world["app_user_id"],
            "kind": scope_type, "value": scope_value})

    async def _clear_scope() -> None:
        await db_session.execute(text(
            "DELETE FROM platform.user_data_scope WHERE tenant_id = :tenant AND user_id = :user"
        ), {"tenant": world["tenant_id"], "user": world["app_user_id"]})

    base = {"date_from": PERIOD_FROM, "date_to": PERIOD_TO}
    user = str(world["app_user_id"])
    # With no data scope rows the user sees both locations.
    async with reporting_client_for(tenant_id=str(world["tenant_id"]), app_user_id=user) as client:
        both = await client.get("/api/v1/reports/stock-ledger-summary", params=base)
        assert both.status_code == 200 and len(both.json()["items"]) == 2
        assert len((await client.get("/api/v1/reports/stock-ledger")).json()["items"]) == 2

    # LOCATION data scope L1: both reports only see the L1 row (uuid scope column cast to text).
    await _add_scope("LOCATION", str(location_l1))
    async with reporting_client_for(tenant_id=str(world["tenant_id"]), app_user_id=user) as client:
        scoped_summary = await client.get("/api/v1/reports/stock-ledger-summary", params=base)
        assert scoped_summary.status_code == 200, scoped_summary.text
        items = scoped_summary.json()["items"]
        assert len(items) == 1 and items[0]["location_id"] == str(location_l1)
        scoped_ledger = await client.get("/api/v1/reports/stock-ledger")
        assert scoped_ledger.status_code == 200, scoped_ledger.text
        ledger_items = scoped_ledger.json()["items"]
        assert len(ledger_items) == 1 and ledger_items[0]["location_id"] == str(location_l1)
    await _clear_scope()

    # CLASS data scope CLASS-B: only the L2 receipt with class CLASS-B is visible.
    await _add_scope("CLASS", "CLASS-B")
    async with reporting_client_for(tenant_id=str(world["tenant_id"]), app_user_id=user) as client:
        scoped_summary = await client.get("/api/v1/reports/stock-ledger-summary", params=base)
        items = scoped_summary.json()["items"]
        assert len(items) == 1
        assert items[0]["location_id"] == str(location_l2) and items[0]["class_ref"] == "CLASS-B"
        _assert_dec(items[0]["receipts_qty"], "5.000000000000", "scoped receipts")
        scoped_ledger = await client.get("/api/v1/reports/stock-ledger")
        ledger_items = scoped_ledger.json()["items"]
        assert len(ledger_items) == 1 and ledger_items[0]["class_ref"] == "CLASS-B"
    await _clear_scope()

    # Tenant isolation: a different tenant's principal cannot see this tenant's rows.
    async with reporting_client_for(tenant_id=str(uuid.uuid4())) as other:
        assert (await other.get("/api/v1/reports/stock-ledger-summary", params=base)).json()["items"] == []
        assert (await other.get("/api/v1/reports/stock-ledger")).json()["items"] == []


# --------------------------------------------------------------------------- validation / unknown report
async def test_period_summary_request_validation_and_unknown_report(world, reporting_client_for) -> None:
    async with reporting_client_for(tenant_id=str(world["tenant_id"])) as client:
        base = {"date_from": PERIOD_FROM, "date_to": PERIOD_TO}

        # Both period bounds are required: a missing bound is a framework 422 VALIDATION_ERROR.
        missing = await client.get("/api/v1/reports/stock-ledger-summary", params={"date_from": PERIOD_FROM})
        assert missing.status_code == 422, missing.text
        assert missing.json()["code"] == "VALIDATION_ERROR"
        missing_both = await client.get("/api/v1/reports/stock-ledger-summary")
        assert missing_both.status_code == 422 and missing_both.json()["code"] == "VALIDATION_ERROR"

        # Malformed calendar dates are rejected (framework-typed date query parameters).
        bad = await client.get("/api/v1/reports/stock-ledger-summary", params={
            "date_from": "2026-13-01", "date_to": PERIOD_TO,
        })
        assert bad.status_code == 422, bad.text
        assert bad.json()["code"] == "VALIDATION_ERROR"
        bad_calendar = await client.get("/api/v1/reports/stock-ledger-summary", params={
            "date_from": "2026-11-31", "date_to": PERIOD_TO,
        })
        assert bad_calendar.status_code == 422 and bad_calendar.json()["code"] == "VALIDATION_ERROR"

        # Reversed range is an explicit reporting error.
        reversed_range = await client.get("/api/v1/reports/stock-ledger-summary", params={
            "date_from": "2026-12-01", "date_to": "2026-11-01",
        })
        assert reversed_range.status_code == 422, reversed_range.text
        assert reversed_range.json()["code"] == "REPORT_DATE_RANGE_INVALID"
        assert reversed_range.json()["details"][0]["date_from"] == "2026-12-01"

        # Equal bounds are a valid one-day inclusive period.
        same_day = await client.get("/api/v1/reports/stock-ledger-summary", params={
            "date_from": PERIOD_FROM, "date_to": PERIOD_FROM,
        })
        assert same_day.status_code == 200 and same_day.json()["items"] == []

        # Invalid optional filters are explicitly rejected, not silently ignored / not a 500.
        bad_item = await client.get("/api/v1/reports/stock-ledger-summary", params=base | {"item_id": "not-a-uuid"})
        assert bad_item.status_code == 422 and bad_item.json()["code"] == "REPORT_FILTER_INVALID"
        bad_location = await client.get("/api/v1/reports/stock-ledger-summary", params=base | {"location_id": "nope"})
        assert bad_location.status_code == 422 and bad_location.json()["code"] == "REPORT_FILTER_INVALID"
        bad_status = await client.get("/api/v1/reports/stock-ledger-summary", params=base | {"status_id": "nope"})
        assert bad_status.status_code == 422 and bad_status.json()["code"] == "REPORT_FILTER_INVALID"
        bad_ownership = await client.get("/api/v1/reports/stock-ledger-summary", params=base | {"ownership": "SOMEONE"})
        assert bad_ownership.status_code == 422 and bad_ownership.json()["code"] == "REPORT_FILTER_INVALID"
        bad_cursor = await client.get("/api/v1/reports/stock-ledger-summary", params=base | {"cursor": "bad!"})
        assert bad_cursor.status_code == 400 and bad_cursor.json()["code"] == "REPORT_CURSOR_INVALID"

        # Unknown report (existing export route) keeps returning 404 REPORT_NOT_FOUND.
        unknown = await client.get("/api/v1/reports/does-not-exist/export")
        assert unknown.status_code == 404, unknown.text
        assert unknown.json()["code"] == "REPORT_NOT_FOUND"
        unknown_slug = await client.get("/api/v1/reports/does-not-exist")
        assert unknown_slug.status_code == 404
