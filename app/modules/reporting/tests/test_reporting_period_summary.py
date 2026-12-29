"""D-13 / P4-2 pure tests: period-summary mapping, date/filter validation, SQL shape and typed DTOs.

No database is needed: the integration evidence lives in
``app/tests/integration/reporting/test_stock_ledger_reporting.py``.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Annotated, Any, get_args, get_origin

import pytest
from pydantic import ValidationError

from app.api.schemas.reporting import (
    DecimalString,
    ReportCatalogue,
    ReportPage,
    StockLedgerPage,
    StockLedgerRow,
    StockLedgerSummaryPage,
    StockLedgerSummaryRow,
)
from app.modules.inventory_ledger.tables import MOVEMENT_TYPES, VALUE_ONLY_MOVEMENT_TYPES
from app.modules.reporting.catalogue import DERIVED_REPORTS, ENDPOINTS_BY_PATH, REPORT_READ
from app.modules.reporting.service import ReportingError
from app.modules.reporting.summary import (
    INVENTORY_VALUE_ONLY_MOVEMENT_TYPES,
    MAX_PAGE,
    RECEIPT_MOVEMENT_TYPES,
    SALES_MOVEMENT_TYPES,
    SUMMARY_FILTERS,
    SUMMARY_ORDER_KEY,
    SUMMARY_REQUIRED_FILTERS,
    bucket_case_sql,
    build_summary_sql,
    movement_bucket,
    normalise_summary_filters,
    parse_summary_dates,
)

V01_COLUMNS = {
    "tenant_id", "transaction_id", "line_id", "transaction_type", "transaction_date", "posting_at",
    "ledger_sequence", "source_doc_type", "source_doc_id", "external_ref", "cost_estimated",
    "item_id", "item_number", "item_name", "location_id", "location_code", "inventory_status_id",
    "status_code", "ownership", "lot_id", "lot_number", "serial_id", "serial_number", "qty_uom",
    "uom_id", "qty_base", "value_base", "value_txn", "unit_cost", "qty_class", "movement_type",
    "movement_direction", "class_ref", "department_ref", "subsidiary_ref", "cost_object_id",
    "effective_date",
}
SUMMARY_COLUMNS = {
    "item_id", "item_number", "item_name", "location_id", "location_code", "class_ref",
    "department_ref", "subsidiary_ref", "beginning_qty_on_hand", "beginning_average_cost",
    "beginning_value", "receipts_qty", "other_inputs_qty", "total_input_qty", "value_of_inputs",
    "last_receipt_date", "sales_qty", "other_outputs_qty", "total_output_qty", "value_of_outputs",
    "last_sales_date", "ending_qty_on_hand", "ending_average_cost", "ending_value",
}


# --------------------------------------------------------------------------- mapping coverage
def test_every_ledger_movement_type_maps_to_exactly_one_bucket() -> None:
    assert RECEIPT_MOVEMENT_TYPES == {"RECEIPT", "ASSEMBLY_BUILD", "WIP_COMPLETION"}
    assert SALES_MOVEMENT_TYPES == {"FULFILLMENT", "KIT_FULFILLMENT"}
    assert RECEIPT_MOVEMENT_TYPES.isdisjoint(SALES_MOVEMENT_TYPES)
    assert RECEIPT_MOVEMENT_TYPES | SALES_MOVEMENT_TYPES <= set(MOVEMENT_TYPES)

    physical = set(MOVEMENT_TYPES) - set(VALUE_ONLY_MOVEMENT_TYPES)
    for movement in physical:
        inbound = movement_bucket(movement_type=movement, movement_direction="IN",
                                  qty_base=Decimal("1"), value_base=Decimal("10"))
        outbound = movement_bucket(movement_type=movement, movement_direction="OUT",
                                   qty_base=Decimal("-1"), value_base=Decimal("-10"))
        assert inbound == ("RECEIPTS" if movement in RECEIPT_MOVEMENT_TYPES else "OTHER_INPUTS"), movement
        assert outbound == ("SALES" if movement in SALES_MOVEMENT_TYPES else "OTHER_OUTPUTS"), movement

    # A physical line never lands in a value-only / excluded bucket, whatever its direction.
    for movement in MOVEMENT_TYPES:
        for direction, qty in (("IN", "1"), ("OUT", "-1")):
            bucket = movement_bucket(movement_type=movement, movement_direction=direction,
                                     qty_base=Decimal(qty), value_base=Decimal("5"))
            assert bucket in {"RECEIPTS", "SALES", "OTHER_INPUTS", "OTHER_OUTPUTS"}, (movement, direction, bucket)


def test_value_only_mapping_is_explicit_and_repo_labelled() -> None:
    # Only inventory-capitalising value-only classes contribute to beginning/ending value.
    assert INVENTORY_VALUE_ONLY_MOVEMENT_TYPES == {
        "REVALUATION", "STANDARD_REVALUATION", "LANDED_COST", "LANDED_COST_EST",
    }
    assert INVENTORY_VALUE_ONLY_MOVEMENT_TYPES <= set(VALUE_ONLY_MOVEMENT_TYPES)
    excluded = set(VALUE_ONLY_MOVEMENT_TYPES) - INVENTORY_VALUE_ONLY_MOVEMENT_TYPES
    assert excluded == {"COST_ONLY", "VARIANCE", "COGS_ADJUST", "DROP_SHIP"}

    for movement in sorted(INVENTORY_VALUE_ONLY_MOVEMENT_TYPES):
        assert movement_bucket(movement_type=movement, movement_direction="VALUE_ONLY",
                               qty_base=Decimal("0"), value_base=Decimal("7")) == "VALUE_IN"
        assert movement_bucket(movement_type=movement, movement_direction="VALUE_ONLY",
                               qty_base=Decimal("0"), value_base=Decimal("-7")) == "VALUE_OUT"
    for movement in sorted(excluded):
        assert movement_bucket(movement_type=movement, movement_direction="VALUE_ONLY",
                               qty_base=Decimal("0"), value_base=Decimal("7")) == "EXCLUDED"
        assert movement_bucket(movement_type=movement, movement_direction="VALUE_ONLY",
                               qty_base=Decimal("0"), value_base=Decimal("-7")) == "EXCLUDED"
    # A capitalising revaluation reversal posts again with the original value-only movement type
    # (LedgerService.reverse keeps T-24/T-26); it is therefore still included, with the opposite sign.
    assert movement_bucket(movement_type="REVALUATION", movement_direction="VALUE_ONLY",
                           qty_base=Decimal("0"), value_base=Decimal("-5")) == "VALUE_OUT"


def test_unknown_or_inconsistent_direction_falls_back_without_dropping_a_physical_line() -> None:
    # Unknown movement types are classified by direction, never dropped.
    assert movement_bucket(movement_type="FUTURE_MOVEMENT", movement_direction="IN",
                           qty_base=Decimal("2"), value_base=Decimal("2")) == "OTHER_INPUTS"
    assert movement_bucket(movement_type="FUTURE_MOVEMENT", movement_direction="OUT",
                           qty_base=Decimal("-2"), value_base=Decimal("-2")) == "OTHER_OUTPUTS"
    # A known "receipt" type that moved OUT is an output, not a receipt.
    assert movement_bucket(movement_type="RECEIPT", movement_direction="OUT",
                           qty_base=Decimal("-1"), value_base=Decimal("-1")) == "OTHER_OUTPUTS"
    # A known "fulfillment" type that moved IN is an input, not a sale.
    assert movement_bucket(movement_type="FULFILLMENT", movement_direction="IN",
                           qty_base=Decimal("1"), value_base=Decimal("1")) == "OTHER_INPUTS"
    # A physical line with a non-IN/OUT direction (legacy) falls back to the quantity sign.
    assert movement_bucket(movement_type="RECEIPT", movement_direction="VALUE_ONLY",
                           qty_base=Decimal("1"), value_base=Decimal("1")) == "OTHER_INPUTS"
    assert movement_bucket(movement_type="FULFILLMENT", movement_direction="VALUE_ONLY",
                           qty_base=Decimal("-1"), value_base=Decimal("-1")) == "OTHER_OUTPUTS"


def test_bucket_case_sql_contains_all_mapping_sets() -> None:
    sql = bucket_case_sql()
    for movement in RECEIPT_MOVEMENT_TYPES | SALES_MOVEMENT_TYPES | INVENTORY_VALUE_ONLY_MOVEMENT_TYPES:
        assert f"'{movement}'" in sql, movement
    assert "qty_base = 0" in sql and "'EXCLUDED'" in sql
    assert "movement_direction = 'IN'" in sql and "movement_direction = 'OUT'" in sql
    assert "WHEN qty_base > 0 THEN 'OTHER_INPUTS'" in sql
    assert "WHEN qty_base < 0 THEN 'OTHER_OUTPUTS'" in sql


# --------------------------------------------------------------------------- dates / filters
def test_summary_dates_are_required_iso_and_ordered() -> None:
    assert parse_summary_dates("2026-11-01", "2026-11-30") == (date(2026, 11, 1), date(2026, 11, 30))
    assert parse_summary_dates(date(2026, 11, 1), date(2026, 11, 1)) == (date(2026, 11, 1), date(2026, 11, 1))

    with pytest.raises(ReportingError) as exc:
        parse_summary_dates("2026-11-31", "2026-12-01")
    assert exc.value.code == "REPORT_DATE_INVALID" and exc.value.status_code == 422
    for bad in ("2026-1-1", "not-a-date", "20261101", "2026-13-01"):
        with pytest.raises(ReportingError) as exc:
            parse_summary_dates(bad, "2026-12-01")
        assert exc.value.code == "REPORT_DATE_INVALID", bad

    with pytest.raises(ReportingError) as exc:
        parse_summary_dates("2026-12-01", "2026-11-01")
    assert exc.value.code == "REPORT_DATE_RANGE_INVALID" and exc.value.status_code == 422

    with pytest.raises(ReportingError) as exc:
        parse_summary_dates("", "2026-11-30")
    assert exc.value.code == "REPORT_DATE_REQUIRED" and exc.value.status_code == 422


def test_summary_filter_validation_and_normalisation() -> None:
    uid = "00000000-0000-0000-0000-000000000001"
    clean = normalise_summary_filters({
        "item_id": uid, "location_id": uid.upper(), "status_id": uid,
        "ownership": "owned", "class_ref": "  CLASS-A  ", "department_ref": "DEPT-1",
        "subsidiary_ref": "SUB-1", "date_from": "2026-11-01", "date_to": None, "unknown": "",
    })
    assert clean == {
        "item_id": uid, "location_id": uid, "status_id": uid, "ownership": "OWNED",
        "class_ref": "CLASS-A", "department_ref": "DEPT-1", "subsidiary_ref": "SUB-1",
    }
    assert normalise_summary_filters(None) == {}
    assert normalise_summary_filters({"item_id": "  ", "ownership": None}) == {}

    with pytest.raises(ReportingError) as exc:
        normalise_summary_filters({"nope": "x"})
    assert exc.value.code == "REPORT_FILTER_NOT_ALLOWED" and exc.value.status_code == 422
    for bad in ({"item_id": "not-a-uuid"}, {"location_id": "x"}, {"status_id": "x"}):
        with pytest.raises(ReportingError) as exc:
            normalise_summary_filters(bad)
        assert exc.value.code == "REPORT_FILTER_INVALID" and exc.value.status_code == 422
    with pytest.raises(ReportingError) as exc:
        normalise_summary_filters({"ownership": "SOMEONE"})
    assert exc.value.code == "REPORT_FILTER_INVALID"
    assert set(SUMMARY_FILTERS) == {
        "item_id", "location_id", "class_ref", "department_ref", "subsidiary_ref", "status_id",
        "ownership", "date_from", "date_to",
    }
    assert SUMMARY_REQUIRED_FILTERS == ("date_from", "date_to")
    assert len(SUMMARY_ORDER_KEY) == 5


def test_filter_and_cursor_values_are_coerced_for_asyncpg_binds() -> None:
    from app.modules.reporting.service import _coerce_cursor_value, _coerce_filter_value

    assert _coerce_filter_value("date_from", "date", "2026-11-01") == date(2026, 11, 1)
    assert _coerce_filter_value("include_estimated", "bool", "true") is True
    assert _coerce_filter_value("include_estimated", "bool", "0") is False
    aware = _coerce_filter_value("occurred_from", "timestamptz", "2026-11-01T10:00:00+00:00")
    assert aware.tzinfo is not None and aware.hour == 10
    naive = _coerce_filter_value("occurred_from", "timestamptz", "2026-11-01T10:00:00")
    assert naive.tzinfo is not None  # naive timestamp is treated as UTC
    assert _coerce_filter_value("item_id", "uuid", "00000000-0000-0000-0000-000000000001") == \
        "00000000-0000-0000-0000-000000000001"
    with pytest.raises(ReportingError) as exc:
        _coerce_filter_value("date_from", "date", "not-a-date")
    assert exc.value.code == "REPORT_FILTER_INVALID" and exc.value.status_code == 422
    with pytest.raises(ReportingError) as exc:
        _coerce_filter_value("occurred_from", "timestamptz", "not-a-timestamp")
    assert exc.value.code == "REPORT_FILTER_INVALID"

    assert _coerce_cursor_value("2026-11-01", "date") == date(2026, 11, 1)
    assert _coerce_cursor_value("2026-11-01T10:00:00+00:00", "timestamptz").hour == 10
    assert _coerce_cursor_value("7", "integer") == 7 and _coerce_cursor_value("7", "bigint") == 7
    assert _coerce_cursor_value("1.5", "numeric") == Decimal("1.5")
    assert _coerce_cursor_value("00000000-0000-0000-0000-000000000001", "uuid") == \
        "00000000-0000-0000-0000-000000000001"
    with pytest.raises(ReportingError) as exc:
        _coerce_cursor_value("not-a-date", "date")
    assert exc.value.code == "REPORT_CURSOR_INVALID"
    with pytest.raises(ReportingError) as exc:
        _coerce_cursor_value("not-an-int", "integer")
    assert exc.value.code == "REPORT_CURSOR_INVALID"


# --------------------------------------------------------------------------- SQL builder
def test_summary_sql_contract_period_filters_scope_and_cursor() -> None:
    sql, params = build_summary_sql(
        tenant_id="00000000-0000-0000-0000-000000000001",
        date_from=date(2026, 11, 1), date_to=date(2026, 11, 30),
        filters={"item_id": "00000000-0000-0000-0000-000000000002", "class_ref": "CLASS-A",
                 "ownership": "OWNED", "department_ref": "DEPT-1", "subsidiary_ref": "SUB-1"},
        scope={"LOCATION": ["00000000-0000-0000-0000-000000000003"], "CLASS": ["CLASS-A"]},
        limit=100,
    )
    assert params["tenant"] == "00000000-0000-0000-0000-000000000001"
    assert params["date_from"] == date(2026, 11, 1) and params["date_to"] == date(2026, 11, 30)
    assert params["f_item_id"] == "00000000-0000-0000-0000-000000000002"
    assert params["f_ownership"] == "OWNED" and params["f_class_ref"] == "CLASS-A"
    assert params["scope_location"] == ["00000000-0000-0000-0000-000000000003"]
    assert params["scope_class"] == ["CLASS-A"]
    assert params["row_limit"] == 101

    assert "FROM reporting.v_stock_ledger" in sql
    assert "tenant_id = CAST(:tenant AS uuid)" in sql
    assert "qty_class = 'ON_HAND'" in sql
    assert "transaction_date <= CAST(:date_to AS date)" in sql
    assert "inventory_status_id = CAST(:f_status_id AS uuid)" not in sql
    assert "class_ref" in sql and "BTRIM(class_ref) = CAST(:f_class_ref AS text)" in sql
    assert "ownership = CAST(:f_ownership AS text)" in sql
    assert "CAST(location_id AS text) = ANY(CAST(:scope_location AS text[]))" in sql
    assert "BTRIM(class_ref) = ANY(CAST(:scope_class AS text[]))" in sql
    # The period boundary is applied to flows and to beginning exactly as documented.
    assert "effective_date < CAST(:date_from AS date)" in sql
    assert "effective_date >= CAST(:date_from AS date)" in sql
    assert "transaction_date <= CAST(:date_to AS date)" in sql
    # Roll-forward expressions are computed from the same ledger facts.
    assert "ROUND(beginning_value / NULLIF(beginning_qty_on_hand, 0), 12) AS beginning_average_cost" in sql
    assert "ending_average_cost" in sql and "ending_value" in sql
    assert "ORDER BY item_id, location_id, COALESCE(class_ref, ''), COALESCE(department_ref, ''), COALESCE(subsidiary_ref, '')" in sql
    assert "LIMIT :row_limit" in sql
    assert "'EXCLUDED'" in sql
    # Deterministic, non-empty grain filter: all-zero historical rows are omitted.
    assert "beginning_qty_on_hand <> 0 OR beginning_value <> 0" in sql

    cursor_sql, cursor_params = build_summary_sql(
        tenant_id="00000000-0000-0000-0000-000000000001",
        date_from=date(2026, 11, 1), date_to=date(2026, 11, 30),
        cursor_values=["00000000-0000-0000-0000-000000000001", "00000000-0000-0000-0000-000000000002",
                       "CLASS-A", "", "SUB-1"],
    )
    assert "(item_id, location_id, COALESCE(class_ref, ''), COALESCE(department_ref, ''), " \
           "COALESCE(subsidiary_ref, '')) > (CAST(:cursor_0 AS uuid), CAST(:cursor_1 AS uuid), " \
           "CAST(:cursor_2 AS text), CAST(:cursor_3 AS text), CAST(:cursor_4 AS text))" in cursor_sql
    assert cursor_params["cursor_0"].endswith("0001") and cursor_params["cursor_4"] == "SUB-1"

    clamped, clamped_params = build_summary_sql(
        tenant_id="00000000-0000-0000-0000-000000000001",
        date_from=date(2026, 11, 1), date_to=date(2026, 11, 30), limit=10_000,
    )
    assert clamped_params["row_limit"] == MAX_PAGE + 1
    assert ":cursor_0" not in clamped and "f_" not in {key for key in clamped_params if key != "date_from"}


# --------------------------------------------------------------------------- typed DTOs
def test_stock_ledger_row_covers_v01_and_serializes_fixed_types() -> None:
    assert set(StockLedgerRow.model_fields) == V01_COLUMNS
    annotations: dict[str, Any] = {name: field.annotation for name, field in StockLedgerRow.model_fields.items()}

    def _core(annotation: Any) -> Any:
        while get_origin(annotation) is not None:
            candidates = [arg for arg in get_args(annotation) if arg is not type(None)]
            if not candidates:
                break
            annotation = candidates[0]
            if get_origin(annotation) is Annotated:  # unwrap the serializer/schema metadata
                annotation = get_args(annotation)[0]
        return annotation

    assert _core(annotations["qty_base"]) is Decimal
    assert _core(annotations["value_base"]) is Decimal
    assert _core(annotations["tenant_id"]).__name__ == "UUID"
    assert _core(annotations["transaction_date"]) is date
    assert _core(annotations["posting_at"]).__name__ == "datetime"
    assert _core(annotations["ledger_sequence"]) is int
    assert _core(annotations["cost_estimated"]) is bool

    row = StockLedgerRow.model_validate({
        "tenant_id": "00000000-0000-0000-0000-000000000001",
        "transaction_id": "00000000-0000-0000-0000-000000000002",
        "line_id": "00000000-0000-0000-0000-000000000003",
        "transaction_type": "T-01", "transaction_date": "2026-11-02",
        "posting_at": "2026-11-02T12:34:56+00:00", "ledger_sequence": 7,
        "cost_estimated": False, "qty_base": "0.000000000000", "value_base": "1.250000000000",
        "unit_cost": None, "qty_class": "ON_HAND", "movement_type": "RECEIPT",
        "movement_direction": "IN", "effective_date": "2026-11-02",
    })
    dumped = row.model_dump(mode="json", exclude_unset=True)
    # Legacy reporting representations preserved: fixed 12dp decimal strings (no 0E-12), +00:00
    # timestamps, plain ISO dates, canonical UUID strings. Only the fields supplied are emitted.
    assert dumped["qty_base"] == "0.000000000000" and dumped["value_base"] == "1.250000000000"
    assert dumped["posting_at"] == "2026-11-02T12:34:56+00:00"
    assert dumped["transaction_date"] == "2026-11-02" and dumped["effective_date"] == "2026-11-02"
    assert dumped["transaction_id"] == "00000000-0000-0000-0000-000000000002"
    assert set(dumped) == {
        "tenant_id", "transaction_id", "line_id", "transaction_type", "transaction_date", "posting_at",
        "ledger_sequence", "cost_estimated", "qty_base", "value_base", "unit_cost", "qty_class",
        "movement_type", "movement_direction", "effective_date",
    }
    assert "lot_id" not in dumped and "item_id" not in dumped

    with pytest.raises(ValidationError):
        StockLedgerRow.model_validate({"unexpected_column": "x"})


def test_stock_ledger_page_and_generic_report_page_coexist() -> None:
    assert StockLedgerPage.model_fields["items"].annotation == list[StockLedgerRow]
    # D-13 follow-up: every view-backed endpoint now uses a typed page; the generic ReportPage
    # envelope is retained only for backward compatibility (no mounted route uses it).
    from typing import Any as AnyType

    assert ReportPage.model_fields["items"].annotation == list[dict[str, AnyType]]


def test_stock_ledger_summary_row_typed_serialization() -> None:
    assert set(StockLedgerSummaryRow.model_fields) == SUMMARY_COLUMNS
    row = StockLedgerSummaryRow.model_validate({
        "item_id": "00000000-0000-0000-0000-000000000001",
        "item_number": "ITEM-1", "item_name": "Item 1",
        "location_id": "00000000-0000-0000-0000-000000000002", "location_code": "WH",
        "class_ref": None, "department_ref": None, "subsidiary_ref": None,
        "beginning_qty_on_hand": "10.000000000000", "beginning_average_cost": "11.000000000000",
        "beginning_value": "110.000000000000",
        "receipts_qty": "8.000000000000", "other_inputs_qty": "8.000000000000",
        "total_input_qty": "16.000000000000", "value_of_inputs": "189.000000000000",
        "last_receipt_date": "2026-11-30",
        "sales_qty": "7.000000000000", "other_outputs_qty": "8.000000000000",
        "total_output_qty": "15.000000000000", "value_of_outputs": "169.000000000000",
        "last_sales_date": None,
        "ending_qty_on_hand": "11.000000000000", "ending_average_cost": None,
        "ending_value": "130.000000000000",
    })
    dumped = row.model_dump(mode="json")
    assert dumped["ending_qty_on_hand"] == "11.000000000000"
    assert dumped["ending_average_cost"] is None and dumped["last_sales_date"] is None
    assert dumped["last_receipt_date"] == "2026-11-30"
    assert dumped["item_id"] == "00000000-0000-0000-0000-000000000001"
    # All summary row columns are required (a row is never a partial projection).
    with pytest.raises(ValidationError):
        StockLedgerSummaryRow.model_validate({key: value for key, value in dumped.items() if key != "ending_value"})

    page = StockLedgerSummaryPage.model_validate({
        "items": [dumped], "next_cursor": None,
        "freshness": {"view_name": "v_stock_ledger", "materialized": False},
        "as_of": "2026-12-25T12:00:00+00:00", "date_from": "2026-11-01", "date_to": "2026-11-30",
        "currency_code": "USD",
    })
    payload = page.model_dump(mode="json")
    assert payload["as_of"].startswith("2026-12-25T12:00:00")
    assert payload["date_from"] == "2026-11-01" and payload["date_to"] == "2026-11-30"
    assert payload["currency_code"] == "USD"
    assert payload["items"][0]["value_of_inputs"] == "189.000000000000"


def test_decimal_string_alias_is_fixed_point() -> None:
    from pydantic import TypeAdapter

    adapter = TypeAdapter(DecimalString)
    assert adapter.dump_json(Decimal("0.000000000000")) == b'"0.000000000000"'
    assert adapter.dump_json(Decimal("1E-12")) == b'"0.000000000001"'
    assert adapter.dump_json(Decimal("-30.000000000000")) == b'"-30.000000000000"'
    schema = adapter.json_schema()
    assert schema["type"] == "string" and "pattern" in schema


def test_catalogue_derived_entry_and_summary_route_scope() -> None:
    assert len(DERIVED_REPORTS) == 1
    entry = DERIVED_REPORTS[0]
    assert entry.path == "/reports/stock-ledger-summary"
    assert entry.slug == "stock-ledger-summary"
    assert entry.scope == "reporting.cost.view"
    assert entry.required_filters == ("date_from", "date_to")
    assert entry.exportable is True
    assert entry.export_path == "/api/v1/reports/stock-ledger-summary/export"
    assert ENDPOINTS_BY_PATH["/reports/stock-ledger-summary"].cost is True
    assert ENDPOINTS_BY_PATH["/reports/stock-ledger-summary"].scope == "reporting.cost.view"
    assert REPORT_READ != entry.scope
    # The catalogue response model keeps the 21-view list and adds the derived endpoint list.
    fields = ReportCatalogue.model_fields
    assert "derived" in fields and "items" in fields and "total" in fields
