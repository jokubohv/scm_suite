"""Reporting boundary DTOs: typed page envelopes with freshness metadata.

Every view-backed reporting endpoint now returns a **typed** page whose rows are per-view Pydantic
models covering all columns of the underlying ``reporting.v_*`` view (D-13):

* ``StockLedgerRow`` / ``StockLedgerPage`` — the posting-line Stock Ledger (V-01,
  ``GET /reports/stock-ledger``).
* ``StockLedgerSummaryRow`` / ``StockLedgerSummaryPage`` — the NetSuite-shaped period summary
  (``GET /reports/stock-ledger-summary``) computed from the same ledger facts.
* ``<Report>Row`` / ``<Report>Page`` for the other 22 views (V-02..V-23; V-10 is shared by
  ``/reports/inventory-activity`` and ``/inventory/details/search``; V-22 ``RevenueRow`` and V-23
  ``RevenueDetailRow`` cover the external revenue feed, D-13/0044).

Row columns stay optional so the existing ``fields=`` projection (and
``response_model_exclude_unset=True``) keeps emitting only the selected keys; a full query emits
every column with explicit ``null`` values. ``ReportPage`` is retained for backward compatibility
but no mounted route uses it anymore.

Decimal columns are serialized as fixed-point strings: ``DecimalString`` for the fixed 12-decimal
scale of the database ``numeric(38,12)`` columns and ``NumericString`` for the unconstrained
``numeric`` aggregate/expression columns (e.g. ``SUM``/``COALESCE`` results whose scale is not
fixed); UUIDs as canonical UUID strings, dates as ``YYYY-MM-DD`` and timestamps as ISO-8601 with
the pre-typed ``+00:00`` representation (``TimestampString``).
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Any
from uuid import UUID

from pydantic import ConfigDict, Field, PlainSerializer, WithJsonSchema

from app.api.schemas.common import APIModel

_DECIMAL_12_PATTERN = r"^-?[0-9]+\.[0-9]{12}$"
_NUMERIC_PATTERN = r"^-?[0-9]+(\.[0-9]+)?$"


def _fixed_point(value: Decimal) -> str:
    """Render a numeric(38,12) value as a fixed-point string (never scientific notation)."""
    return format(value, "f")


def _iso_timestamp(value: datetime) -> str:
    return value.isoformat()


#: Decimal rendered as a fixed-point string holding the ledger/view 12-decimal scale (``"0.000000000000"``).
DecimalString = Annotated[
    Decimal,
    PlainSerializer(_fixed_point, return_type=str, when_used="json"),
    WithJsonSchema({"type": "string", "pattern": _DECIMAL_12_PATTERN}),
]
#: Unconstrained ``numeric`` aggregate/expression value rendered as a fixed-point string (never
#: scientific notation; scale follows the database value, e.g. ``"0"`` or ``"3.000000000000"``).
NumericString = Annotated[
    Decimal,
    PlainSerializer(_fixed_point, return_type=str, when_used="json"),
    WithJsonSchema({"type": "string", "pattern": _NUMERIC_PATTERN}),
]
#: Timestamp rendered exactly like the pre-typed reporting service (``isoformat()`` -> ``+00:00`` suffix).
TimestampString = Annotated[
    datetime,
    PlainSerializer(_iso_timestamp, return_type=str, when_used="json"),
    WithJsonSchema({"type": "string", "format": "date-time"}),
]


class ReportingDTO(APIModel):
    """Forward-compatible reporting boundary base (declared fields stay typed)."""

    model_config = ConfigDict(extra="allow", from_attributes=True, populate_by_name=True)


class FreshnessOut(ReportingDTO):
    view_name: str | None = None
    materialized: bool | None = None
    last_refreshed_at: str | None = None
    refresh_status: str | None = None
    max_staleness_seconds: int | None = None
    degraded: bool | None = None


class ReportPage(ReportingDTO):
    """Generic paginated report envelope: dynamic rows + cursor + mandatory freshness metadata.

    Retained for backward compatibility (imports/facade callers) after every mounted view report
    moved to its typed page model; no reporting route returns this envelope anymore.
    """

    items: list[dict[str, Any]]
    next_cursor: str | None = None
    freshness: FreshnessOut


class TypedReportRow(ReportingDTO):
    """Base for per-view typed report rows.

    Every column of the view is declared optional (``fields=`` projection omits unselected keys);
    unexpected columns are rejected so schema drift is caught by validation/tests.
    """

    model_config = ConfigDict(extra="forbid", from_attributes=True, populate_by_name=True)


class StockLedgerRow(TypedReportRow):
    """One typed posting line of ``reporting.v_stock_ledger`` (V-01).

    All 37 V-01 columns are declared. They stay optional so a ``fields=item_id,location_id``
    projection (which omits unselected keys before serialization) still validates; a full row carries
    every column. Decimal columns are 12-dp fixed-point strings, ids canonical UUID strings.
    """

    tenant_id: UUID | None = None
    transaction_id: UUID | None = None
    line_id: UUID | None = None
    transaction_type: str | None = None
    transaction_date: date | None = None
    posting_at: TimestampString | None = None
    ledger_sequence: int | None = None
    source_doc_type: str | None = None
    source_doc_id: UUID | None = None
    external_ref: str | None = None
    cost_estimated: bool | None = None
    item_id: UUID | None = None
    item_number: str | None = None
    item_name: str | None = None
    location_id: UUID | None = None
    location_code: str | None = None
    inventory_status_id: UUID | None = None
    status_code: str | None = None
    ownership: str | None = None
    lot_id: UUID | None = None
    lot_number: str | None = None
    serial_id: UUID | None = None
    serial_number: str | None = None
    qty_uom: DecimalString | None = None
    uom_id: UUID | None = None
    qty_base: DecimalString | None = None
    value_base: DecimalString | None = None
    value_txn: DecimalString | None = None
    unit_cost: DecimalString | None = None
    qty_class: str | None = None
    movement_type: str | None = None
    movement_direction: str | None = None
    class_ref: str | None = None
    department_ref: str | None = None
    subsidiary_ref: str | None = None
    cost_object_id: UUID | None = None
    effective_date: date | None = None


class StockLedgerPage(ReportingDTO):
    """Typed page of posting-line Stock Ledger rows (``GET /api/v1/reports/stock-ledger``)."""

    items: list[StockLedgerRow]
    next_cursor: str | None = None
    freshness: FreshnessOut


class StockLedgerSummaryRow(ReportingDTO):
    """One NetSuite-shaped Stock Ledger period-summary row.

    Grain: one row per item/location plus class/department/subsidiary when the ledger lines carry
    them. Quantities are stock units (``qty_base`` over ON_HAND lines); values are primary currency
    (tenant base currency, ledger ``value_base``). ``beginning_average_cost`` and
    ``ending_average_cost`` are ``value / quantity`` (``null`` when the quantity is zero).
    """

    model_config = ConfigDict(extra="forbid", from_attributes=True, populate_by_name=True)

    item_id: UUID
    item_number: str | None = None
    item_name: str | None = None
    location_id: UUID
    location_code: str | None = None
    class_ref: str | None = None
    department_ref: str | None = None
    subsidiary_ref: str | None = None
    beginning_qty_on_hand: DecimalString
    beginning_average_cost: DecimalString | None = None
    beginning_value: DecimalString
    receipts_qty: DecimalString
    other_inputs_qty: DecimalString
    total_input_qty: DecimalString
    value_of_inputs: DecimalString
    last_receipt_date: date | None = None
    sales_qty: DecimalString
    other_outputs_qty: DecimalString
    total_output_qty: DecimalString
    value_of_outputs: DecimalString
    last_sales_date: date | None = None
    ending_qty_on_hand: DecimalString
    ending_average_cost: DecimalString | None = None
    ending_value: DecimalString


class StockLedgerSummaryPage(ReportingDTO):
    """Typed page of period-summary rows plus the period, currency and freshness metadata."""

    items: list[StockLedgerSummaryRow]
    next_cursor: str | None = None
    freshness: FreshnessOut
    as_of: datetime
    date_from: date
    date_to: date
    currency_code: str | None = None


class InventoryBalanceRow(TypedReportRow):
    """One typed row of ``reporting.v_inventory_balance`` (V-02; /api/v1/inventory/balances/search).

    All 20 view columns are declared; they stay optional so ``fields=`` projection
    (unselected keys omitted before serialization) still validates.
    """

    tenant_id: UUID | None = None
    item_id: UUID | None = None
    item_number: str | None = None
    item_name: str | None = None
    location_id: UUID | None = None
    location_code: str | None = None
    inventory_status_id: UUID | None = None
    status_code: str | None = None
    ownership: str | None = None
    lot_id: UUID | None = None
    serial_id: UUID | None = None
    qty_on_hand: DecimalString | None = None
    qty_committed: DecimalString | None = None
    qty_available: DecimalString | None = None
    qty_on_order: DecimalString | None = None
    qty_backordered: DecimalString | None = None
    in_transit: NumericString | None = None
    value_base: DecimalString | None = None
    last_ledger_sequence: int | None = None
    last_posting_at: TimestampString | None = None


class InventoryValuationRow(TypedReportRow):
    """One typed row of ``reporting.v_inventory_valuation`` (V-03; GET /api/v1/reports/inventory-valuation).

    All 18 view columns are declared; they stay optional so ``fields=`` projection
    (unselected keys omitted before serialization) still validates.
    """

    tenant_id: UUID | None = None
    item_id: UUID | None = None
    item_number: str | None = None
    item_name: str | None = None
    location_id: UUID | None = None
    location_code: str | None = None
    location_costing_group_id: UUID | None = None
    cost_group_code: str | None = None
    lot_id: UUID | None = None
    serial_id: UUID | None = None
    costing_method: str | None = None
    qty_on_hand: DecimalString | None = None
    avg_cost: DecimalString | None = None
    standard_cost: DecimalString | None = None
    value_base: DecimalString | None = None
    last_purchase_price: DecimalString | None = None
    status: str | None = None
    cost_provisional: bool | None = None


class InventoryValuationDetailRow(TypedReportRow):
    """One typed row of ``reporting.v_inventory_valuation_detail`` (V-04; GET /api/v1/reports/inventory-valuation-detail).

    All 16 view columns are declared; they stay optional so ``fields=`` projection
    (unselected keys omitted before serialization) still validates.
    """

    tenant_id: UUID | None = None
    layer_id: UUID | None = None
    layer_date: date | None = None
    layer_seq: int | None = None
    item_id: UUID | None = None
    item_number: str | None = None
    item_name: str | None = None
    location_id: UUID | None = None
    location_code: str | None = None
    qty_original: DecimalString | None = None
    qty_remaining: DecimalString | None = None
    unit_cost: DecimalString | None = None
    value_remaining: DecimalString | None = None
    status: str | None = None
    costing_method: str | None = None
    estimated: bool | None = None


class InventorySnapshotRow(TypedReportRow):
    """One typed row of ``reporting.v_inventory_snapshot`` (V-05; GET /api/v1/reports/inventory-snapshot).

    All 12 view columns are declared; they stay optional so ``fields=`` projection
    (unselected keys omitted before serialization) still validates.
    """

    tenant_id: UUID | None = None
    item_id: UUID | None = None
    item_number: str | None = None
    item_name: str | None = None
    location_id: UUID | None = None
    location_code: str | None = None
    inventory_status_id: UUID | None = None
    status_code: str | None = None
    qty_on_hand: DecimalString | None = None
    value_base: DecimalString | None = None
    avg_cost: DecimalString | None = None
    last_movement_date: date | None = None


class NegativeInventoryRow(TypedReportRow):
    """One typed row of ``reporting.v_negative_inventory`` (V-06; GET /api/v1/reports/negative-inventory).

    All 11 view columns are declared; they stay optional so ``fields=`` projection
    (unselected keys omitted before serialization) still validates.
    """

    tenant_id: UUID | None = None
    item_id: UUID | None = None
    item_number: str | None = None
    item_name: str | None = None
    location_id: UUID | None = None
    location_code: str | None = None
    inventory_status_id: UUID | None = None
    qty_on_hand: DecimalString | None = None
    last_cost: DecimalString | None = None
    value_base: DecimalString | None = None
    estimated_negative: bool | None = None


class OpenCommitmentsRow(TypedReportRow):
    """One typed row of ``reporting.v_open_commitments`` (V-07; GET /api/v1/reports/open-commitments).

    All 20 view columns are declared; they stay optional so ``fields=`` projection
    (unselected keys omitted before serialization) still validates.
    """

    tenant_id: UUID | None = None
    commitment_id: UUID | None = None
    source_type: str | None = None
    source_line_ref: str | None = None
    external_ref: str | None = None
    item_id: UUID | None = None
    item_number: str | None = None
    item_name: str | None = None
    location_id: UUID | None = None
    location_code: str | None = None
    inventory_status_id: UUID | None = None
    ownership: str | None = None
    qty_committed: DecimalString | None = None
    qty_fulfilled: DecimalString | None = None
    qty_backordered: DecimalString | None = None
    status: str | None = None
    priority: int | None = None
    required_by_date: date | None = None
    committed_at: TimestampString | None = None
    qty_open: NumericString | None = None


class BackordersRow(TypedReportRow):
    """One typed row of ``reporting.v_backorders`` (V-08; GET /api/v1/reports/backorders).

    All 14 view columns are declared; they stay optional so ``fields=`` projection
    (unselected keys omitted before serialization) still validates.
    """

    tenant_id: UUID | None = None
    commitment_id: UUID | None = None
    item_id: UUID | None = None
    item_number: str | None = None
    item_name: str | None = None
    location_id: UUID | None = None
    location_code: str | None = None
    qty_committed: DecimalString | None = None
    qty_fulfilled: DecimalString | None = None
    qty_backordered: DecimalString | None = None
    external_ref: str | None = None
    required_by_date: date | None = None
    status: str | None = None
    days_overdue: int | None = None


class PendingFulfillmentRow(TypedReportRow):
    """One typed row of ``reporting.v_pending_fulfillment`` (V-09; GET /api/v1/reports/pending-fulfillment).

    All 11 view columns are declared; they stay optional so ``fields=`` projection
    (unselected keys omitted before serialization) still validates.
    """

    tenant_id: UUID | None = None
    commitment_id: UUID | None = None
    external_ref: str | None = None
    item_id: UUID | None = None
    item_number: str | None = None
    item_name: str | None = None
    location_id: UUID | None = None
    location_code: str | None = None
    qty_pending: NumericString | None = None
    required_by_date: date | None = None
    days_pending: int | None = None


class InventoryActivityDetailRow(TypedReportRow):
    """One typed row of ``reporting.v_inventory_activity_detail`` (V-10; GET /api/v1/reports/inventory-activity and /api/v1/inventory/details/search).

    All 25 view columns are declared; they stay optional so ``fields=`` projection
    (unselected keys omitted before serialization) still validates.
    """

    tenant_id: UUID | None = None
    detail_id: UUID | None = None
    transaction_id: UUID | None = None
    line_id: UUID | None = None
    transaction_type: str | None = None
    transaction_date: date | None = None
    item_id: UUID | None = None
    item_number: str | None = None
    item_name: str | None = None
    location_id: UUID | None = None
    location_code: str | None = None
    bin_id: UUID | None = None
    bin_code: str | None = None
    lot_id: UUID | None = None
    lot_number: str | None = None
    serial_id: UUID | None = None
    serial_number: str | None = None
    inventory_status_id: UUID | None = None
    status_code: str | None = None
    ownership: str | None = None
    qty_delta: DecimalString | None = None
    value_delta: DecimalString | None = None
    qty_positive: NumericString | None = None
    qty_negative: NumericString | None = None
    movement_type: str | None = None


class TurnoverInputsRow(TypedReportRow):
    """One typed row of ``reporting.v_inventory_turnover_inputs`` (V-11; GET /api/v1/reports/turnover).

    All 14 view columns are declared; they stay optional so ``fields=`` projection
    (unselected keys omitted before serialization) still validates.
    """

    tenant_id: UUID | None = None
    item_id: UUID | None = None
    item_number: str | None = None
    item_name: str | None = None
    period_start: date | None = None
    period_end: date | None = None
    cogs: NumericString | None = None
    qty_delta: NumericString | None = None
    entry_count: int | None = None
    location_id: UUID | None = None
    location_code: str | None = None
    class_ref: str | None = None
    department_ref: str | None = None
    subsidiary_ref: str | None = None


class ProfitabilityInputsRow(TypedReportRow):
    """One typed row of ``reporting.v_inventory_profitability_inputs`` (V-12; GET /api/v1/reports/profitability).

    All 16 view columns are declared; they stay optional so ``fields=`` projection
    (unselected keys omitted before serialization) still validates. ``revenue_base`` is real revenue
    from ``reporting.revenue_transaction`` (tenant base currency; no FX conversion in reporting),
    ``gross_margin = revenue_base - cogs_base``. V-12 has no per-row currency column: the revenue
    feed is expected in the tenant base currency, while V-22/V-23 expose ``currency_code``.
    """

    tenant_id: UUID | None = None
    item_id: UUID | None = None
    item_number: str | None = None
    item_name: str | None = None
    period_start: date | None = None
    revenue_base: DecimalString | None = None
    cogs_base: NumericString | None = None
    qty_delta: NumericString | None = None
    period_end: date | None = None
    gross_margin: NumericString | None = None
    location_id: UUID | None = None
    location_code: str | None = None
    class_ref: str | None = None
    department_ref: str | None = None
    subsidiary_ref: str | None = None
    category_id: UUID | None = None


class RevenueRow(TypedReportRow):
    """One typed row of ``reporting.v_revenue`` (V-22; GET /api/v1/reports/revenue).

    External revenue aggregate per item/location/month/currency from ``reporting.revenue_transaction``.
    All 11 view columns are declared; they stay optional so ``fields=`` projection still validates.
    """

    tenant_id: UUID | None = None
    item_id: UUID | None = None
    item_number: str | None = None
    item_name: str | None = None
    location_id: UUID | None = None
    location_code: str | None = None
    period_start: date | None = None
    period_end: date | None = None
    currency_code: str | None = None
    quantity_sold: NumericString | None = None
    total_revenue: NumericString | None = None


class RevenueDetailRow(TypedReportRow):
    """One typed row of ``reporting.v_revenue_detail`` (V-23; GET /api/v1/reports/revenue-detail).

    One row per revenue transaction line (NetSuite-shaped Inventory Revenue Detail). All 14 view
    columns are declared; they stay optional so ``fields=`` projection still validates.
    """

    tenant_id: UUID | None = None
    transaction_number: str | None = None
    line_number: int | None = None
    transaction_date: date | None = None
    item_id: UUID | None = None
    item_number: str | None = None
    item_name: str | None = None
    location_id: UUID | None = None
    location_code: str | None = None
    quantity_sold: DecimalString | None = None
    sales_price: DecimalString | None = None
    total_revenue: DecimalString | None = None
    currency_code: str | None = None
    external_ref: str | None = None


class AtpWorkbenchRow(TypedReportRow):
    """One typed row of ``reporting.v_atp_current`` (V-13; GET /api/v1/reports/atp-workbench).

    All 17 view columns are declared; they stay optional so ``fields=`` projection
    (unselected keys omitted before serialization) still validates.
    """

    tenant_id: UUID | None = None
    item_id: UUID | None = None
    item_number: str | None = None
    item_name: str | None = None
    location_id: UUID | None = None
    location_code: str | None = None
    method: str | None = None
    bucket_date: date | None = None
    projected_available: DecimalString | None = None
    earliest_full_date: date | None = None
    shortage_qty: DecimalString | None = None
    shortage_date: date | None = None
    policy_version: str | None = None
    begin_qty: DecimalString | None = None
    supply_qty: DecimalString | None = None
    demand_qty: DecimalString | None = None
    last_rebuilt_at: TimestampString | None = None


class PlanningWorkbenchRow(TypedReportRow):
    """One typed row of ``reporting.v_planning_workbench`` (V-14; GET /api/v1/reports/planning-workbench).

    All 20 view columns are declared; they stay optional so ``fields=`` projection
    (unselected keys omitted before serialization) still validates.
    """

    tenant_id: UUID | None = None
    supply_plan_id: UUID | None = None
    suggestion_id: UUID | None = None
    item_id: UUID | None = None
    item_number: str | None = None
    item_name: str | None = None
    location_id: UUID | None = None
    location_code: str | None = None
    action_type: str | None = None
    qty: DecimalString | None = None
    due_date: date | None = None
    status: str | None = None
    priority: int | None = None
    source_rule_id: UUID | None = None
    created_doc_type: str | None = None
    created_doc_id: UUID | None = None
    action_message_id: UUID | None = None
    message_type: str | None = None
    severity: str | None = None
    action_message: str | None = None


class PurchaseHistoryRow(TypedReportRow):
    """One typed row of ``reporting.v_purchase_history`` (V-15; GET /api/v1/reports/purchase-history).

    All 18 view columns are declared; they stay optional so ``fields=`` projection
    (unselected keys omitted before serialization) still validates.
    """

    tenant_id: UUID | None = None
    vendor_id: UUID | None = None
    vendor_name: str | None = None
    item_id: UUID | None = None
    item_number: str | None = None
    item_name: str | None = None
    purchase_order_id: UUID | None = None
    document_number: str | None = None
    transaction_date: date | None = None
    qty_ordered: DecimalString | None = None
    qty_received: NumericString | None = None
    qty_billed: NumericString | None = None
    amount_received_base: NumericString | None = None
    amount_billed_base: NumericString | None = None
    unit_price: DecimalString | None = None
    currency_code: str | None = None
    location_id: UUID | None = None
    location_code: str | None = None


class ManufacturingWorkbenchRow(TypedReportRow):
    """One typed row of ``reporting.v_manufacturing_workbench`` (V-16; GET /api/v1/reports/manufacturing-workbench).

    All 20 view columns are declared; they stay optional so ``fields=`` projection
    (unselected keys omitted before serialization) still validates.
    """

    tenant_id: UUID | None = None
    work_order_id: UUID | None = None
    document_number: str | None = None
    assembly_item_id: UUID | None = None
    assembly_item_number: str | None = None
    assembly_item_name: str | None = None
    wo_type: str | None = None
    status: str | None = None
    qty_ordered: DecimalString | None = None
    qty_built: DecimalString | None = None
    qty_scrapped: DecimalString | None = None
    uom_id: UUID | None = None
    start_date: date | None = None
    end_date: date | None = None
    shortage_qty: NumericString | None = None
    wip_value: DecimalString | None = None
    qty_issued: DecimalString | None = None
    qty_completed: DecimalString | None = None
    location_id: UUID | None = None
    location_code: str | None = None


class LotExpiryRow(TypedReportRow):
    """One typed row of ``reporting.v_lot_expiry`` (V-17; GET /api/v1/reports/lot-expiry).

    All 13 view columns are declared; they stay optional so ``fields=`` projection
    (unselected keys omitted before serialization) still validates.
    """

    tenant_id: UUID | None = None
    lot_id: UUID | None = None
    item_id: UUID | None = None
    item_number: str | None = None
    item_name: str | None = None
    lot_number: str | None = None
    expiry_date: date | None = None
    is_active: bool | None = None
    location_id: UUID | None = None
    location_code: str | None = None
    inventory_status_id: UUID | None = None
    status_code: str | None = None
    qty_on_hand: DecimalString | None = None


class SerialHistoryRow(TypedReportRow):
    """One typed row of ``reporting.v_serial_history`` (V-18; GET /api/v1/reports/serial-history).

    All 25 view columns are declared; they stay optional so ``fields=`` projection
    (unselected keys omitted before serialization) still validates. ``location_id`` is the
    destination location when present, otherwise the source location
    (``COALESCE(to_location_id, from_location_id)``); the from/to columns are kept.
    """

    tenant_id: UUID | None = None
    history_id: UUID | None = None
    serial_id: UUID | None = None
    serial_number: str | None = None
    item_id: UUID | None = None
    item_number: str | None = None
    item_name: str | None = None
    transaction_id: UUID | None = None
    line_id: UUID | None = None
    event: str | None = None
    from_location_id: UUID | None = None
    from_location_code: str | None = None
    from_bin_id: UUID | None = None
    from_status_id: UUID | None = None
    to_location_id: UUID | None = None
    to_location_code: str | None = None
    to_bin_id: UUID | None = None
    to_status_id: UUID | None = None
    ownership: str | None = None
    occurred_at: TimestampString | None = None
    location_id: UUID | None = None
    location_code: str | None = None
    class_ref: str | None = None
    department_ref: str | None = None
    subsidiary_ref: str | None = None


class ConsignedBalanceRow(TypedReportRow):
    """One typed row of ``reporting.v_consigned_balance`` (V-19; GET /api/v1/reports/consigned-balance).

    All 14 view columns are declared; they stay optional so ``fields=`` projection
    (unselected keys omitted before serialization) still validates.
    """

    tenant_id: UUID | None = None
    agreement_id: UUID | None = None
    agreement_number: str | None = None
    vendor_id: UUID | None = None
    vendor_name: str | None = None
    item_id: UUID | None = None
    item_number: str | None = None
    item_name: str | None = None
    location_id: UUID | None = None
    location_code: str | None = None
    qty_consigned: DecimalString | None = None
    value_consigned: DecimalString | None = None
    inventory_status_id: UUID | None = None
    status_code: str | None = None


class QualityInspectionStatusRow(TypedReportRow):
    """One typed row of ``reporting.v_quality_inspection_status`` (V-20; GET /api/v1/reports/quality-inspections).

    All 17 view columns are declared; they stay optional so ``fields=`` projection
    (unselected keys omitted before serialization) still validates.
    """

    tenant_id: UUID | None = None
    inspection_id: UUID | None = None
    inspection_number: str | None = None
    item_id: UUID | None = None
    item_number: str | None = None
    item_name: str | None = None
    location_id: UUID | None = None
    location_code: str | None = None
    source_entity_type: str | None = None
    source_entity_id: UUID | None = None
    status: str | None = None
    disposition: str | None = None
    inspector_id: UUID | None = None
    started_at: TimestampString | None = None
    completed_at: TimestampString | None = None
    result_summary: dict[str, Any] | None = None
    result_count: int | None = None


class AvailableToBuildRow(TypedReportRow):
    """One typed row of ``reporting.v_available_to_build`` (V-21; GET /api/v1/reports/available-to-build).

    All 14 view columns are declared; they stay optional so ``fields=`` projection
    (unselected keys omitted before serialization) still validates.
    """

    tenant_id: UUID | None = None
    assembly_item: UUID | None = None
    location_id: UUID | None = None
    level_mode: str | None = None
    basis: str | None = None
    as_of: TimestampString | None = None
    buildable_qty: NumericString | None = None
    limiting_component: UUID | None = None
    per_level: list[dict[str, Any]] | None = None
    policy_version: str | None = None
    input_hash: str | None = None
    qty_per_component: NumericString | None = None
    available_component_qty: NumericString | None = None
    degraded: bool | None = None


class InventoryBalancePage(ReportingDTO):
    """Typed page of V-02 ``reporting.v_inventory_balance`` rows (/api/v1/inventory/balances/search)."""

    items: list[InventoryBalanceRow]
    next_cursor: str | None = None
    freshness: FreshnessOut


class InventoryValuationPage(ReportingDTO):
    """Typed page of V-03 ``reporting.v_inventory_valuation`` rows (GET /api/v1/reports/inventory-valuation)."""

    items: list[InventoryValuationRow]
    next_cursor: str | None = None
    freshness: FreshnessOut


class InventoryValuationDetailPage(ReportingDTO):
    """Typed page of V-04 ``reporting.v_inventory_valuation_detail`` rows (GET /api/v1/reports/inventory-valuation-detail)."""

    items: list[InventoryValuationDetailRow]
    next_cursor: str | None = None
    freshness: FreshnessOut


class InventorySnapshotPage(ReportingDTO):
    """Typed page of V-05 ``reporting.v_inventory_snapshot`` rows (GET /api/v1/reports/inventory-snapshot)."""

    items: list[InventorySnapshotRow]
    next_cursor: str | None = None
    freshness: FreshnessOut


class NegativeInventoryPage(ReportingDTO):
    """Typed page of V-06 ``reporting.v_negative_inventory`` rows (GET /api/v1/reports/negative-inventory)."""

    items: list[NegativeInventoryRow]
    next_cursor: str | None = None
    freshness: FreshnessOut


class OpenCommitmentsPage(ReportingDTO):
    """Typed page of V-07 ``reporting.v_open_commitments`` rows (GET /api/v1/reports/open-commitments)."""

    items: list[OpenCommitmentsRow]
    next_cursor: str | None = None
    freshness: FreshnessOut


class BackordersPage(ReportingDTO):
    """Typed page of V-08 ``reporting.v_backorders`` rows (GET /api/v1/reports/backorders)."""

    items: list[BackordersRow]
    next_cursor: str | None = None
    freshness: FreshnessOut


class PendingFulfillmentPage(ReportingDTO):
    """Typed page of V-09 ``reporting.v_pending_fulfillment`` rows (GET /api/v1/reports/pending-fulfillment)."""

    items: list[PendingFulfillmentRow]
    next_cursor: str | None = None
    freshness: FreshnessOut


class InventoryActivityDetailPage(ReportingDTO):
    """Typed page of V-10 ``reporting.v_inventory_activity_detail`` rows (GET /api/v1/reports/inventory-activity and /api/v1/inventory/details/search)."""

    items: list[InventoryActivityDetailRow]
    next_cursor: str | None = None
    freshness: FreshnessOut


class TurnoverInputsPage(ReportingDTO):
    """Typed page of V-11 ``reporting.v_inventory_turnover_inputs`` rows (GET /api/v1/reports/turnover)."""

    items: list[TurnoverInputsRow]
    next_cursor: str | None = None
    freshness: FreshnessOut


class ProfitabilityInputsPage(ReportingDTO):
    """Typed page of V-12 ``reporting.v_inventory_profitability_inputs`` rows (GET /api/v1/reports/profitability)."""

    items: list[ProfitabilityInputsRow]
    next_cursor: str | None = None
    freshness: FreshnessOut


class RevenuePage(ReportingDTO):
    """Typed page of V-22 ``reporting.v_revenue`` rows (GET /api/v1/reports/revenue)."""

    items: list[RevenueRow]
    next_cursor: str | None = None
    freshness: FreshnessOut


class RevenueDetailPage(ReportingDTO):
    """Typed page of V-23 ``reporting.v_revenue_detail`` rows (GET /api/v1/reports/revenue-detail)."""

    items: list[RevenueDetailRow]
    next_cursor: str | None = None
    freshness: FreshnessOut


class AtpWorkbenchPage(ReportingDTO):
    """Typed page of V-13 ``reporting.v_atp_current`` rows (GET /api/v1/reports/atp-workbench)."""

    items: list[AtpWorkbenchRow]
    next_cursor: str | None = None
    freshness: FreshnessOut


class PlanningWorkbenchPage(ReportingDTO):
    """Typed page of V-14 ``reporting.v_planning_workbench`` rows (GET /api/v1/reports/planning-workbench)."""

    items: list[PlanningWorkbenchRow]
    next_cursor: str | None = None
    freshness: FreshnessOut


class PurchaseHistoryPage(ReportingDTO):
    """Typed page of V-15 ``reporting.v_purchase_history`` rows (GET /api/v1/reports/purchase-history)."""

    items: list[PurchaseHistoryRow]
    next_cursor: str | None = None
    freshness: FreshnessOut


class ManufacturingWorkbenchPage(ReportingDTO):
    """Typed page of V-16 ``reporting.v_manufacturing_workbench`` rows (GET /api/v1/reports/manufacturing-workbench)."""

    items: list[ManufacturingWorkbenchRow]
    next_cursor: str | None = None
    freshness: FreshnessOut


class LotExpiryPage(ReportingDTO):
    """Typed page of V-17 ``reporting.v_lot_expiry`` rows (GET /api/v1/reports/lot-expiry)."""

    items: list[LotExpiryRow]
    next_cursor: str | None = None
    freshness: FreshnessOut


class SerialHistoryPage(ReportingDTO):
    """Typed page of V-18 ``reporting.v_serial_history`` rows (GET /api/v1/reports/serial-history)."""

    items: list[SerialHistoryRow]
    next_cursor: str | None = None
    freshness: FreshnessOut


class ConsignedBalancePage(ReportingDTO):
    """Typed page of V-19 ``reporting.v_consigned_balance`` rows (GET /api/v1/reports/consigned-balance)."""

    items: list[ConsignedBalanceRow]
    next_cursor: str | None = None
    freshness: FreshnessOut


class QualityInspectionStatusPage(ReportingDTO):
    """Typed page of V-20 ``reporting.v_quality_inspection_status`` rows (GET /api/v1/reports/quality-inspections)."""

    items: list[QualityInspectionStatusRow]
    next_cursor: str | None = None
    freshness: FreshnessOut


class AvailableToBuildPage(ReportingDTO):
    """Typed page of V-21 ``reporting.v_available_to_build`` rows (GET /api/v1/reports/available-to-build)."""

    items: list[AvailableToBuildRow]
    next_cursor: str | None = None
    freshness: FreshnessOut


class ReportCatalogueEntry(ReportingDTO):
    view_name: str
    view_number: str | None = None
    slug: str | None = None
    purpose: str | None = None
    materialized: bool | None = None
    cost_visible: bool | None = None
    order_key: str | None = None
    freshness: FreshnessOut | None = None


class ReportCatalogueDerivedEntry(ReportingDTO):
    """A computed (non-view) report endpoint exposed alongside the 21 reporting views.

    A derived report is exported through its own dedicated route (``export_path``) because it needs
    the required period bounds/filters and cannot go through the generic
    ``/reports/{report}/export`` route. ``exportable`` says whether that dedicated export exists;
    ``export_path`` is the absolute API path when it does.
    """

    path: str
    slug: str | None = None
    purpose: str | None = None
    scope: str | None = None
    cost_visible: bool | None = None
    filters: list[str] = Field(default_factory=list)
    required_filters: list[str] = Field(default_factory=list)
    exportable: bool = False
    export_path: str | None = None


class ReportCatalogue(ReportingDTO):
    contract: str
    version: str
    items: list[ReportCatalogueEntry]
    derived: list[ReportCatalogueDerivedEntry] = Field(default_factory=list)
    total: int | None = None


class ReportExportOut(ReportingDTO):
    """Non-JSON export descriptor (kept for OpenAPI completeness; export returns a Response)."""

    media_type: str | None = None
    row_count: int | None = None


#: view name -> (typed row model, typed page model). Covers all 21 ``reporting.v_*`` views:
#: V-01 (Stock Ledger posting lines) and V-02..V-23 (one row/page model each). Shared by the
#: reporting routes/tests so a new view or column cannot silently stay untyped.
TYPED_VIEW_MODELS: dict[str, tuple[type[TypedReportRow], type[ReportingDTO]]] = {
    "v_stock_ledger": (StockLedgerRow, StockLedgerPage),
    "v_inventory_balance": (InventoryBalanceRow, InventoryBalancePage),
    "v_inventory_valuation": (InventoryValuationRow, InventoryValuationPage),
    "v_inventory_valuation_detail": (InventoryValuationDetailRow, InventoryValuationDetailPage),
    "v_inventory_snapshot": (InventorySnapshotRow, InventorySnapshotPage),
    "v_negative_inventory": (NegativeInventoryRow, NegativeInventoryPage),
    "v_open_commitments": (OpenCommitmentsRow, OpenCommitmentsPage),
    "v_backorders": (BackordersRow, BackordersPage),
    "v_pending_fulfillment": (PendingFulfillmentRow, PendingFulfillmentPage),
    "v_inventory_activity_detail": (InventoryActivityDetailRow, InventoryActivityDetailPage),
    "v_inventory_turnover_inputs": (TurnoverInputsRow, TurnoverInputsPage),
    "v_inventory_profitability_inputs": (ProfitabilityInputsRow, ProfitabilityInputsPage),
    "v_atp_current": (AtpWorkbenchRow, AtpWorkbenchPage),
    "v_planning_workbench": (PlanningWorkbenchRow, PlanningWorkbenchPage),
    "v_purchase_history": (PurchaseHistoryRow, PurchaseHistoryPage),
    "v_manufacturing_workbench": (ManufacturingWorkbenchRow, ManufacturingWorkbenchPage),
    "v_lot_expiry": (LotExpiryRow, LotExpiryPage),
    "v_serial_history": (SerialHistoryRow, SerialHistoryPage),
    "v_consigned_balance": (ConsignedBalanceRow, ConsignedBalancePage),
    "v_quality_inspection_status": (QualityInspectionStatusRow, QualityInspectionStatusPage),
    "v_available_to_build": (AvailableToBuildRow, AvailableToBuildPage),
    "v_revenue": (RevenueRow, RevenuePage),
    "v_revenue_detail": (RevenueDetailRow, RevenueDetailPage),
}


__all__ = [
    "AtpWorkbenchPage",
    "AtpWorkbenchRow",
    "AvailableToBuildPage",
    "AvailableToBuildRow",
    "BackordersPage",
    "BackordersRow",
    "ConsignedBalancePage",
    "ConsignedBalanceRow",
    "DecimalString",
    "FreshnessOut",
    "InventoryActivityDetailPage",
    "InventoryActivityDetailRow",
    "InventoryBalancePage",
    "InventoryBalanceRow",
    "InventorySnapshotPage",
    "InventorySnapshotRow",
    "InventoryValuationDetailPage",
    "InventoryValuationDetailRow",
    "InventoryValuationPage",
    "InventoryValuationRow",
    "LotExpiryPage",
    "LotExpiryRow",
    "ManufacturingWorkbenchPage",
    "ManufacturingWorkbenchRow",
    "NegativeInventoryPage",
    "NegativeInventoryRow",
    "NumericString",
    "OpenCommitmentsPage",
    "OpenCommitmentsRow",
    "PendingFulfillmentPage",
    "PendingFulfillmentRow",
    "PlanningWorkbenchPage",
    "PlanningWorkbenchRow",
    "ProfitabilityInputsPage",
    "ProfitabilityInputsRow",
    "PurchaseHistoryPage",
    "PurchaseHistoryRow",
    "QualityInspectionStatusPage",
    "QualityInspectionStatusRow",
    "ReportCatalogue",
    "ReportCatalogueDerivedEntry",
    "ReportCatalogueEntry",
    "ReportExportOut",
    "ReportPage",
    "RevenueDetailPage",
    "RevenueDetailRow",
    "RevenuePage",
    "RevenueRow",
    "SerialHistoryPage",
    "SerialHistoryRow",
    "StockLedgerPage",
    "StockLedgerRow",
    "StockLedgerSummaryPage",
    "StockLedgerSummaryRow",
    "TimestampString",
    "TurnoverInputsPage",
    "TurnoverInputsRow",
    "TYPED_VIEW_MODELS",
    "TypedReportRow",
    "ReportingDTO",
]
