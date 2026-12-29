"""D-13 remaining pure tests: typed row/page models for the 20 remaining views, summary export, scopes.

No database is needed: the live-view column comparison, real-row serialization, role/descendant data
scope and summary-export HTTP evidence lives in ``app/tests/integration/reporting/``.
"""

from __future__ import annotations

import csv
import io
import json
import types
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Any, Union, get_args, get_origin
from uuid import UUID

import pytest
from pydantic import TypeAdapter, ValidationError

from app.api.routers.reporting.router import ROUTE_SCOPES, _summary_export_body, router
from app.api.schemas import reporting as rpt
from app.modules.reporting.catalogue import (
    DERIVED_REPORTS,
    ENDPOINTS,
    ENDPOINTS_BY_PATH,
    REPORT_ALIASES,
    VIEWS,
)
from app.modules.reporting.summary import SummaryPage

#: view name -> (typed row model, typed page model), shared with the schema module.
TYPED_MODELS = rpt.TYPED_VIEW_MODELS

VIEW_COLUMN_KINDS: dict[str, list[tuple[str, str]]] = {
    "v_inventory_balance": [
        ("tenant_id", "uuid"), ("item_id", "uuid"), ("item_number", "text"),
        ("item_name", "text"), ("location_id", "uuid"), ("location_code", "text"),
        ("inventory_status_id", "uuid"), ("status_code", "text"), ("ownership", "text"),
        ("lot_id", "uuid"), ("serial_id", "uuid"), ("qty_on_hand", "decimal12"),
        ("qty_committed", "decimal12"), ("qty_available", "decimal12"), ("qty_on_order", "decimal12"),
        ("qty_backordered", "decimal12"), ("in_transit", "numeric"), ("value_base", "decimal12"),
        ("last_ledger_sequence", "int"), ("last_posting_at", "timestamptz"),
    ],
    "v_inventory_valuation": [
        ("tenant_id", "uuid"), ("item_id", "uuid"), ("item_number", "text"),
        ("item_name", "text"), ("location_id", "uuid"), ("location_code", "text"),
        ("location_costing_group_id", "uuid"), ("cost_group_code", "text"), ("lot_id", "uuid"),
        ("serial_id", "uuid"), ("costing_method", "text"), ("qty_on_hand", "decimal12"),
        ("avg_cost", "decimal12"), ("standard_cost", "decimal12"), ("value_base", "decimal12"),
        ("last_purchase_price", "decimal12"), ("status", "text"), ("cost_provisional", "bool"),
    ],
    "v_inventory_valuation_detail": [
        ("tenant_id", "uuid"), ("layer_id", "uuid"), ("layer_date", "date"),
        ("layer_seq", "int"), ("item_id", "uuid"), ("item_number", "text"),
        ("item_name", "text"), ("location_id", "uuid"), ("location_code", "text"),
        ("qty_original", "decimal12"), ("qty_remaining", "decimal12"), ("unit_cost", "decimal12"),
        ("value_remaining", "decimal12"), ("status", "text"), ("costing_method", "text"),
        ("estimated", "bool"),
    ],
    "v_inventory_snapshot": [
        ("tenant_id", "uuid"), ("item_id", "uuid"), ("item_number", "text"),
        ("item_name", "text"), ("location_id", "uuid"), ("location_code", "text"),
        ("inventory_status_id", "uuid"), ("status_code", "text"), ("qty_on_hand", "decimal12"),
        ("value_base", "decimal12"), ("avg_cost", "decimal12"), ("last_movement_date", "date"),
    ],
    "v_negative_inventory": [
        ("tenant_id", "uuid"), ("item_id", "uuid"), ("item_number", "text"),
        ("item_name", "text"), ("location_id", "uuid"), ("location_code", "text"),
        ("inventory_status_id", "uuid"), ("qty_on_hand", "decimal12"), ("last_cost", "decimal12"),
        ("value_base", "decimal12"), ("estimated_negative", "bool"),
    ],
    "v_open_commitments": [
        ("tenant_id", "uuid"), ("commitment_id", "uuid"), ("source_type", "text"),
        ("source_line_ref", "text"), ("external_ref", "text"), ("item_id", "uuid"),
        ("item_number", "text"), ("item_name", "text"), ("location_id", "uuid"),
        ("location_code", "text"), ("inventory_status_id", "uuid"), ("ownership", "text"),
        ("qty_committed", "decimal12"), ("qty_fulfilled", "decimal12"), ("qty_backordered", "decimal12"),
        ("status", "text"), ("priority", "int"), ("required_by_date", "date"),
        ("committed_at", "timestamptz"), ("qty_open", "numeric"),
    ],
    "v_backorders": [
        ("tenant_id", "uuid"), ("commitment_id", "uuid"), ("item_id", "uuid"),
        ("item_number", "text"), ("item_name", "text"), ("location_id", "uuid"),
        ("location_code", "text"), ("qty_committed", "decimal12"), ("qty_fulfilled", "decimal12"),
        ("qty_backordered", "decimal12"), ("external_ref", "text"), ("required_by_date", "date"),
        ("status", "text"), ("days_overdue", "int"),
    ],
    "v_pending_fulfillment": [
        ("tenant_id", "uuid"), ("commitment_id", "uuid"), ("external_ref", "text"),
        ("item_id", "uuid"), ("item_number", "text"), ("item_name", "text"),
        ("location_id", "uuid"), ("location_code", "text"), ("qty_pending", "numeric"),
        ("required_by_date", "date"), ("days_pending", "int"),
    ],
    "v_inventory_activity_detail": [
        ("tenant_id", "uuid"), ("detail_id", "uuid"), ("transaction_id", "uuid"),
        ("line_id", "uuid"), ("transaction_type", "text"), ("transaction_date", "date"),
        ("item_id", "uuid"), ("item_number", "text"), ("item_name", "text"),
        ("location_id", "uuid"), ("location_code", "text"), ("bin_id", "uuid"),
        ("bin_code", "text"), ("lot_id", "uuid"), ("lot_number", "text"),
        ("serial_id", "uuid"), ("serial_number", "text"), ("inventory_status_id", "uuid"),
        ("status_code", "text"), ("ownership", "text"), ("qty_delta", "decimal12"),
        ("value_delta", "decimal12"), ("qty_positive", "numeric"), ("qty_negative", "numeric"),
        ("movement_type", "text"),
    ],
    "v_inventory_turnover_inputs": [
        ("tenant_id", "uuid"), ("item_id", "uuid"), ("item_number", "text"),
        ("item_name", "text"), ("period_start", "date"), ("period_end", "date"),
        ("cogs", "numeric"), ("qty_delta", "numeric"), ("entry_count", "int"),
        ("location_id", "uuid"), ("location_code", "text"), ("class_ref", "text"),
        ("department_ref", "text"), ("subsidiary_ref", "text"),
    ],
    "v_inventory_profitability_inputs": [
        ("tenant_id", "uuid"), ("item_id", "uuid"), ("item_number", "text"),
        ("item_name", "text"), ("period_start", "date"), ("revenue_base", "decimal12"),
        ("cogs_base", "numeric"), ("qty_delta", "numeric"),
        ("period_end", "date"), ("gross_margin", "numeric"),
        ("location_id", "uuid"), ("location_code", "text"), ("class_ref", "text"),
        ("department_ref", "text"), ("subsidiary_ref", "text"), ("category_id", "uuid"),
    ],
    "v_revenue": [
        ("tenant_id", "uuid"), ("item_id", "uuid"), ("item_number", "text"),
        ("item_name", "text"), ("location_id", "uuid"), ("location_code", "text"),
        ("period_start", "date"), ("period_end", "date"), ("currency_code", "text"),
        ("quantity_sold", "numeric"), ("total_revenue", "numeric"),
    ],
    "v_revenue_detail": [
        ("tenant_id", "uuid"), ("transaction_number", "text"), ("line_number", "int"),
        ("transaction_date", "date"), ("item_id", "uuid"), ("item_number", "text"),
        ("item_name", "text"), ("location_id", "uuid"), ("location_code", "text"),
        ("quantity_sold", "decimal12"), ("sales_price", "decimal12"),
        ("total_revenue", "decimal12"), ("currency_code", "text"), ("external_ref", "text"),
    ],
    "v_atp_current": [
        ("tenant_id", "uuid"), ("item_id", "uuid"), ("item_number", "text"),
        ("item_name", "text"), ("location_id", "uuid"), ("location_code", "text"),
        ("method", "text"), ("bucket_date", "date"), ("projected_available", "decimal12"),
        ("earliest_full_date", "date"), ("shortage_qty", "decimal12"), ("shortage_date", "date"),
        ("policy_version", "text"), ("begin_qty", "decimal12"), ("supply_qty", "decimal12"),
        ("demand_qty", "decimal12"), ("last_rebuilt_at", "timestamptz"),
    ],
    "v_planning_workbench": [
        ("tenant_id", "uuid"), ("supply_plan_id", "uuid"), ("suggestion_id", "uuid"),
        ("item_id", "uuid"), ("item_number", "text"), ("item_name", "text"),
        ("location_id", "uuid"), ("location_code", "text"), ("action_type", "text"),
        ("qty", "decimal12"), ("due_date", "date"), ("status", "text"),
        ("priority", "int"), ("source_rule_id", "uuid"), ("created_doc_type", "text"),
        ("created_doc_id", "uuid"), ("action_message_id", "uuid"), ("message_type", "text"),
        ("severity", "text"), ("action_message", "text"),
    ],
    "v_purchase_history": [
        ("tenant_id", "uuid"), ("vendor_id", "uuid"), ("vendor_name", "text"),
        ("item_id", "uuid"), ("item_number", "text"), ("item_name", "text"),
        ("purchase_order_id", "uuid"), ("document_number", "text"), ("transaction_date", "date"),
        ("qty_ordered", "decimal12"), ("qty_received", "numeric"), ("qty_billed", "numeric"),
        ("amount_received_base", "numeric"), ("amount_billed_base", "numeric"), ("unit_price", "decimal12"),
        ("currency_code", "text"),
        ("location_id", "uuid"), ("location_code", "text"),
    ],
    "v_manufacturing_workbench": [
        ("tenant_id", "uuid"), ("work_order_id", "uuid"), ("document_number", "text"),
        ("assembly_item_id", "uuid"), ("assembly_item_number", "text"), ("assembly_item_name", "text"),
        ("wo_type", "text"), ("status", "text"), ("qty_ordered", "decimal12"),
        ("qty_built", "decimal12"), ("qty_scrapped", "decimal12"), ("uom_id", "uuid"),
        ("start_date", "date"), ("end_date", "date"), ("shortage_qty", "numeric"),
        ("wip_value", "decimal12"), ("qty_issued", "decimal12"), ("qty_completed", "decimal12"),
        ("location_id", "uuid"), ("location_code", "text"),
    ],
    "v_lot_expiry": [
        ("tenant_id", "uuid"), ("lot_id", "uuid"), ("item_id", "uuid"),
        ("item_number", "text"), ("item_name", "text"), ("lot_number", "text"),
        ("expiry_date", "date"), ("is_active", "bool"), ("location_id", "uuid"),
        ("location_code", "text"), ("inventory_status_id", "uuid"), ("status_code", "text"),
        ("qty_on_hand", "decimal12"),
    ],
    "v_serial_history": [
        ("tenant_id", "uuid"), ("history_id", "uuid"), ("serial_id", "uuid"),
        ("serial_number", "text"), ("item_id", "uuid"), ("item_number", "text"),
        ("item_name", "text"), ("transaction_id", "uuid"), ("line_id", "uuid"),
        ("event", "text"), ("from_location_id", "uuid"), ("from_location_code", "text"),
        ("from_bin_id", "uuid"), ("from_status_id", "uuid"), ("to_location_id", "uuid"),
        ("to_location_code", "text"), ("to_bin_id", "uuid"), ("to_status_id", "uuid"),
        ("ownership", "text"), ("occurred_at", "timestamptz"),
        ("location_id", "uuid"), ("location_code", "text"), ("class_ref", "text"),
        ("department_ref", "text"), ("subsidiary_ref", "text"),
    ],
    "v_consigned_balance": [
        ("tenant_id", "uuid"), ("agreement_id", "uuid"), ("agreement_number", "text"),
        ("vendor_id", "uuid"), ("vendor_name", "text"), ("item_id", "uuid"),
        ("item_number", "text"), ("item_name", "text"), ("location_id", "uuid"),
        ("location_code", "text"), ("qty_consigned", "decimal12"), ("value_consigned", "decimal12"),
        ("inventory_status_id", "uuid"), ("status_code", "text"),
    ],
    "v_quality_inspection_status": [
        ("tenant_id", "uuid"), ("inspection_id", "uuid"), ("inspection_number", "text"),
        ("item_id", "uuid"), ("item_number", "text"), ("item_name", "text"),
        ("location_id", "uuid"), ("location_code", "text"), ("source_entity_type", "text"),
        ("source_entity_id", "uuid"), ("status", "text"), ("disposition", "text"),
        ("inspector_id", "uuid"), ("started_at", "timestamptz"), ("completed_at", "timestamptz"),
        ("result_summary", "jsonb_dict"), ("result_count", "int"),
    ],
    "v_available_to_build": [
        ("tenant_id", "uuid"), ("assembly_item", "uuid"), ("location_id", "uuid"),
        ("level_mode", "text"), ("basis", "text"), ("as_of", "timestamptz"),
        ("buildable_qty", "numeric"), ("limiting_component", "uuid"), ("per_level", "jsonb_list"),
        ("policy_version", "text"), ("input_hash", "text"), ("qty_per_component", "numeric"),
        ("available_component_qty", "numeric"), ("degraded", "bool"),
    ],
}


# --------------------------------------------------------------------------- helpers
def _unwrap(annotation: Any) -> Any:
    """Strip Optional / Annotated wrappers to the typed core (for annotation classification)."""
    while True:
        origin = get_origin(annotation)
        if origin is Annotated:
            annotation = get_args(annotation)[0]
            continue
        if origin in (Union, types.UnionType):
            args = [arg for arg in get_args(annotation) if arg is not type(None)]
            if not args:
                return annotation
            annotation = args[0]
            continue
        return annotation


def _kind(annotation: Any) -> str:
    core = _unwrap(annotation)
    if core is UUID:
        return "uuid"
    if core is str:
        return "text"
    if core is date:
        return "date"
    if core is datetime:
        return "timestamptz"
    if core is bool:
        return "bool"
    if core is int:
        return "int"
    if core is Decimal:
        return "decimal"
    if get_origin(core) is list:
        return "jsonb_list"
    if get_origin(core) is dict:
        return "jsonb_dict"
    return str(core)


# --------------------------------------------------------------------------- schema coverage
def test_every_remaining_view_has_a_typed_row_and_page_model() -> None:
    remaining = [view.name for view in VIEWS if view.name != "v_stock_ledger"]
    assert len(remaining) == 22
    assert set(TYPED_MODELS) == set(remaining) | {"v_stock_ledger"}
    assert TYPED_MODELS["v_stock_ledger"] == (rpt.StockLedgerRow, rpt.StockLedgerPage)
    for view in remaining:
        row_cls, page_cls = TYPED_MODELS[view]
        assert issubclass(row_cls, rpt.TypedReportRow), view
        assert row_cls.model_config["extra"] == "forbid", view
        items_annotation = page_cls.model_fields["items"].annotation
        assert get_origin(items_annotation) is list and get_args(items_annotation) == (row_cls,), view
        for name in ("next_cursor", "freshness"):
            assert name in page_cls.model_fields, (view, name)


def test_typed_row_fields_and_types_match_the_view_columns() -> None:
    for view, expected in VIEW_COLUMN_KINDS.items():
        row_cls, _ = TYPED_MODELS[view]
        assert list(row_cls.model_fields) == [column for column, _ in expected], view
        for column, expected_kind in expected:
            actual = _kind(row_cls.model_fields[column].annotation)
            if expected_kind in {"decimal12", "numeric"}:
                assert actual == "decimal", (view, column, actual)
                # numeric(38,12) uses the fixed 12-dp alias; unconstrained numeric uses the
                # variable-scale fixed-point alias (never scientific notation).
                annotation = row_cls.model_fields[column].annotation
                alias = _decimal_alias(annotation)
                assert alias == ("DecimalString" if expected_kind == "decimal12" else "NumericString"), (
                    view, column, alias,
                )
            else:
                assert actual == expected_kind, (view, column, actual, expected_kind)


def _decimal_alias(annotation: Any) -> str | None:
    """Identify which decimal alias (DecimalString/NumericString) an annotation uses."""
    core = annotation
    while True:
        origin = get_origin(core)
        if origin in (Union, types.UnionType):
            args = [arg for arg in get_args(core) if arg is not type(None)]
            if not args:
                return None
            core = args[0]
            continue
        if origin is Annotated:
            for meta in get_args(core)[1:]:
                schema = getattr(meta, "json_schema", None)
                if isinstance(schema, dict):
                    pattern = schema.get("pattern")
                    if pattern == r"^-?[0-9]+\.[0-9]{12}$":
                        return "DecimalString"
                    if pattern == r"^-?[0-9]+(\.[0-9]+)?$":
                        return "NumericString"
            return None
        return None


def test_every_view_backed_endpoint_returns_its_typed_page_and_keeps_projection_opt_in() -> None:
    route_by_path = {
        getattr(route, "path", ""): route for route in router.routes
        if str(getattr(route, "path", "")).startswith("/api/v1")
    }
    view_endpoints = {path for path, spec in ENDPOINTS_BY_PATH.items() if spec.view_name}
    assert len(view_endpoints) == 25  # 22 remaining views (+ V-01 summary) + 2 search endpoints
    assert len([spec for spec in ENDPOINTS if not spec.export]) == 25
    for path in view_endpoints:
        spec = ENDPOINTS_BY_PATH[path]
        route = route_by_path["/api/v1" + path]
        expected: Any
        if spec.view_name == "v_stock_ledger":
            expected = rpt.StockLedgerPage if path == "/reports/stock-ledger" else rpt.StockLedgerSummaryPage
        else:
            expected = TYPED_MODELS[spec.view_name][1]
        assert getattr(route, "response_model", None) is expected, (path, getattr(route, "response_model", None))
        if expected is not rpt.StockLedgerSummaryPage:
            # Every fields=-projectable view endpoint emits only the selected row keys; the
            # period-summary endpoint has no fields= projection and returns full typed rows.
            assert getattr(route, "response_model_exclude_unset", False) is True, path


def test_no_route_uses_the_generic_report_page_and_it_stays_importable() -> None:
    used = {
        getattr(route, "response_model", None)
        for route in router.routes
        if getattr(route, "response_model", None) is not None
    }
    assert rpt.ReportPage not in used
    from typing import Any as AnyType

    assert rpt.ReportPage.model_fields["items"].annotation == list[dict[str, AnyType]]
    assert hasattr(rpt, "ReportPage")


def test_fields_projection_validation_for_every_typed_model() -> None:
    # Every column is optional, so an empty projected row validates; full rows/unknown columns are
    # rejected by extra=forbid (a drift guard) and only supplied keys are emitted.
    for view, (row_cls, page_cls) in TYPED_MODELS.items():
        page = page_cls.model_validate({
            "items": [{}], "next_cursor": "c", "freshness": {"view_name": view},
        })
        assert page.model_dump(mode="json", exclude_unset=True)["items"] == [{}]
        with pytest.raises(ValidationError):
            row_cls.model_validate({"not_a_view_column": "x"})


def test_numeric_and_decimal_aliases_are_fixed_point_strings() -> None:
    decimal_adapter = TypeAdapter(rpt.DecimalString)
    numeric_adapter = TypeAdapter(rpt.NumericString)
    assert decimal_adapter.dump_json(Decimal("0E-12")) == b'"0.000000000000"'
    assert numeric_adapter.dump_json(Decimal("0")) == b'"0"'
    assert numeric_adapter.dump_json(Decimal("3.000000000000")) == b'"3.000000000000"'
    assert numeric_adapter.dump_json(Decimal("1E-12")) == b'"0.000000000001"'
    assert numeric_adapter.dump_json(Decimal("-12.5")) == b'"-12.5"'
    assert decimal_adapter.json_schema()["pattern"] == r"^-?[0-9]+\.[0-9]{12}$"
    assert numeric_adapter.json_schema()["pattern"] == r"^-?[0-9]+(\.[0-9]+)?$"


def test_typed_row_serialization_covers_all_wire_categories() -> None:
    balance = rpt.InventoryBalanceRow.model_validate({
        "tenant_id": "00000000-0000-0000-0000-000000000001",
        "item_id": "00000000-0000-0000-0000-000000000002",
        "location_id": "00000000-0000-0000-0000-000000000003",
        "qty_on_hand": "0E-12", "qty_committed": "0.000000000000",
        "qty_available": "5.000000000000", "qty_on_order": None,
        "qty_backordered": "0.000000000000", "in_transit": "0",
        "value_base": "50.000000000000", "last_ledger_sequence": 4,
        "last_posting_at": "2026-11-02T12:34:56+00:00",
    })
    dumped = balance.model_dump(mode="json", exclude_unset=True)
    assert dumped["qty_on_hand"] == "0.000000000000"  # 0E-12 normalized to fixed 12dp
    assert dumped["in_transit"] == "0"  # unconstrained numeric: fixed point, scale preserved
    assert dumped["last_posting_at"] == "2026-11-02T12:34:56+00:00"
    assert dumped["last_ledger_sequence"] == 4 and isinstance(dumped["last_ledger_sequence"], int)
    assert dumped["tenant_id"] == "00000000-0000-0000-0000-000000000001"
    assert dumped["qty_on_order"] is None  # explicitly supplied null is emitted

    activity = rpt.InventoryActivityDetailRow.model_validate({
        "detail_id": "00000000-0000-0000-0000-000000000004",
        "transaction_date": "2026-11-02", "qty_delta": "3.000000000000",
        "value_delta": "30.000000000000", "qty_positive": "3", "qty_negative": "0",
    })
    dumped = activity.model_dump(mode="json", exclude_unset=True)
    assert dumped["transaction_date"] == "2026-11-02"
    assert dumped["qty_positive"] == "3" and dumped["qty_negative"] == "0"

    lot = rpt.LotExpiryRow.model_validate({
        "lot_id": "00000000-0000-0000-0000-000000000005", "expiry_date": "2026-12-31",
        "is_active": True, "qty_on_hand": "2.500000000000",
    })
    assert lot.model_dump(mode="json", exclude_unset=True)["is_active"] is True

    turnover = rpt.TurnoverInputsRow.model_validate({
        "item_id": "00000000-0000-0000-0000-000000000006", "period_start": "2026-11-01",
        "period_end": "2026-11-30", "cogs": "20", "qty_delta": "-2.000000000000", "entry_count": 3,
    })
    turnover_dump = turnover.model_dump(mode="json", exclude_unset=True)
    assert turnover_dump["entry_count"] == 3 and isinstance(turnover_dump["entry_count"], int)
    assert turnover_dump["cogs"] == "20" and turnover_dump["qty_delta"] == "-2.000000000000"

    atb = rpt.AvailableToBuildRow.model_validate({
        "assembly_item": "00000000-0000-0000-0000-000000000007", "as_of": "2026-11-02T00:00:00+00:00",
        "buildable_qty": "9", "per_level": [{"level": 1, "components": []}],
        "qty_per_component": "2.000000000000", "available_component_qty": "12.000000000000",
        "degraded": True,
    })
    atb_dump = atb.model_dump(mode="json", exclude_unset=True)
    assert atb_dump["per_level"] == [{"level": 1, "components": []}]
    assert atb_dump["degraded"] is True and atb_dump["as_of"] == "2026-11-02T00:00:00+00:00"

    inspection = rpt.QualityInspectionStatusRow.model_validate({
        "inspection_id": "00000000-0000-0000-0000-000000000008",
        "started_at": "2026-11-02T09:00:00+00:00", "completed_at": None,
        "result_summary": {"rows": 2, "passed": 2, "failed": 0}, "result_count": 2,
    })
    inspection_dump = inspection.model_dump(mode="json", exclude_unset=True)
    assert inspection_dump["result_summary"] == {"rows": 2, "passed": 2, "failed": 0}
    assert inspection_dump["completed_at"] is None and inspection_dump["result_count"] == 2

    with pytest.raises(ValidationError):
        rpt.InventoryBalanceRow.model_validate({"qty_on_hand": "not-a-number"})
    with pytest.raises(ValidationError):
        rpt.AvailableToBuildRow.model_validate({"per_level": {"not": "a-list"}})
    with pytest.raises(ValidationError):
        rpt.QualityInspectionStatusRow.model_validate({"result_summary": ["not-a-dict"]})


# --------------------------------------------------------------------------- summary export
def _summary_page(*, items: list[dict[str, Any]] | None = None) -> SummaryPage:
    if items is None:
        items = [{
            "item_id": "00000000-0000-0000-0000-000000000001",
            "item_number": "ITEM-1", "item_name": "Item 1",
            "location_id": "00000000-0000-0000-0000-000000000002", "location_code": "WH",
            "class_ref": None, "department_ref": None, "subsidiary_ref": None,
            "beginning_qty_on_hand": "10.000000000000", "beginning_average_cost": "10.000000000000",
            "beginning_value": "100.000000000000",
            "receipts_qty": "8.000000000000", "other_inputs_qty": "0E-12", "total_input_qty": "8.000000000000",
            "value_of_inputs": "80.000000000000", "last_receipt_date": "2026-11-30",
            "sales_qty": "4.000000000000", "other_outputs_qty": "0.000000000000",
            "total_output_qty": "4.000000000000", "value_of_outputs": "40.000000000000",
            "last_sales_date": "2026-11-15", "ending_qty_on_hand": "14.000000000000",
            "ending_average_cost": "10.000000000000", "ending_value": "140.000000000000",
        }]
    return SummaryPage(
        items=items, next_cursor=None,
        freshness={"view_name": "v_stock_ledger", "materialized": False, "last_refreshed_at": None,
                   "refresh_status": "UNKNOWN", "max_staleness_seconds": 0, "degraded": False},
        as_of="2026-12-25T12:00:00.123456+00:00", date_from="2026-11-01", date_to="2026-11-30",
        currency_code="USD",
    )


def test_summary_export_json_matches_the_typed_endpoint_representation() -> None:
    page = _summary_page()
    body, media_type = _summary_export_body(page, "json")
    assert media_type == "application/json"
    payload = json.loads(body)
    assert set(payload) == {
        "items", "next_cursor", "freshness", "as_of", "date_from", "date_to", "currency_code",
    }
    assert payload["as_of"] == "2026-12-25T12:00:00.123456Z"
    assert payload["date_from"] == "2026-11-01" and payload["date_to"] == "2026-11-30"
    assert payload["currency_code"] == "USD"
    row = payload["items"][0]
    assert set(row) == set(rpt.StockLedgerSummaryRow.model_fields)
    assert row["other_inputs_qty"] == "0.000000000000"  # 0E-12 fixed-point normalized
    assert row["ending_qty_on_hand"] == "14.000000000000"
    assert row["last_receipt_date"] == "2026-11-30" and row["last_sales_date"] == "2026-11-15"
    assert row["item_id"] == "00000000-0000-0000-0000-000000000001"
    # The JSON body is exactly the typed page's own serialization (same as GET .../summary).
    typed = rpt.StockLedgerSummaryPage.model_validate(payload)
    assert body == typed.model_dump_json()


def test_summary_export_csv_columns_values_and_empty_behaviour() -> None:
    body, media_type = _summary_export_body(_summary_page(), "csv")
    assert media_type == "text/csv"
    rows = list(csv.DictReader(io.StringIO(body)))
    assert len(rows) == 1
    assert list(rows[0]) == list(rpt.StockLedgerSummaryRow.model_fields)
    assert rows[0]["item_id"] == "00000000-0000-0000-0000-000000000001"
    assert rows[0]["other_inputs_qty"] == "0.000000000000"
    assert rows[0]["class_ref"] == ""  # null cells are empty in CSV
    assert rows[0]["last_receipt_date"] == "2026-11-30"
    assert rows[0]["last_sales_date"] == "2026-11-15"
    assert rows[0]["ending_value"] == "140.000000000000"

    empty_body, empty_media = _summary_export_body(_summary_page(items=[]), "csv")
    assert empty_media == "text/csv" and empty_body == ""
    empty_json, _ = _summary_export_body(_summary_page(items=[]), "json")
    assert json.loads(empty_json)["items"] == []


def test_summary_export_route_is_registered_with_export_scope_before_the_generic_export() -> None:
    paths = [str(getattr(route, "path", "")) for route in router.routes]
    summary_export = "/api/v1/reports/stock-ledger-summary/export"
    assert summary_export in paths
    assert paths.index(summary_export) < paths.index("/api/v1/reports/{report}/export")
    assert ROUTE_SCOPES[("GET", summary_export)] == "reporting.export"
    assert ROUTE_SCOPES[("GET", "/api/v1/reports/{report}/export")] == "reporting.export"
    assert ROUTE_SCOPES[("GET", "/api/v1/reports/stock-ledger-summary")] == "reporting.cost.view"
    # Not a view alias: the generic export still 404s summary; the dedicated route owns it.
    assert "stock-ledger-summary" not in REPORT_ALIASES
    assert DERIVED_REPORTS[0].exportable is True
    assert DERIVED_REPORTS[0].export_path == summary_export
    assert "export_path" in rpt.ReportCatalogueDerivedEntry.model_fields


# --------------------------------------------------------------------------- revenue (D-13/0044)
def test_revenue_reports_are_implemented_from_the_external_feed() -> None:
    # D-13/0044: Revenue (V-22) and Revenue Detail (V-23) are real read models over the external
    # order-boundary revenue feed table ``reporting.revenue_transaction``; profitability's
    # revenue_base is no longer a zero placeholder.
    assert REPORT_ALIASES["revenue"] == "v_revenue"
    assert REPORT_ALIASES["revenue-detail"] == "v_revenue_detail"
    assert any(spec.path == "/reports/revenue" and spec.cost for spec in ENDPOINTS)
    assert any(spec.path == "/reports/revenue-detail" and spec.cost for spec in ENDPOINTS)
    paths = {str(getattr(route, "path", "")) for route in router.routes}
    assert "/api/v1/reports/revenue" in paths and "/api/v1/reports/revenue-detail" in paths
    assert ROUTE_SCOPES[("GET", "/api/v1/reports/revenue")] == "reporting.cost.view"
    assert ROUTE_SCOPES[("GET", "/api/v1/reports/revenue-detail")] == "reporting.cost.view"
    profitability = next(view for view in VIEWS if view.name == "v_inventory_profitability_inputs")
    assert "reporting.revenue_transaction" in profitability.sql
    assert "0::numeric(38,12) AS revenue_base" not in profitability.sql
    assert "gross_margin" in profitability.sql
    revenue = next(view for view in VIEWS if view.name == "v_revenue")
    detail = next(view for view in VIEWS if view.name == "v_revenue_detail")
    assert "reporting.revenue_transaction" in revenue.sql and "reporting.revenue_transaction" in detail.sql
