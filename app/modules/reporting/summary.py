"""D-13 / P4-2: NetSuite-shaped Stock Ledger **period summary** over ``reporting.v_stock_ledger``.

Reference: Oracle NetSuite, *Viewing the Stock Ledger*
(https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/section_4521145431.html). The page
defines the columns this module projects: Beginning Inv Qty On-Hand, Beginning Average Cost,
Beginning Inv On-Hand Value, Receipts, Other Inv Inputs, Total Input Quantity, Value of Inputs,
Last Receipt Date, Sales, Other Inv Outputs, Total Output Quantity, Value of Outputs, Last Sales
Date, Ending Inv Qty On-Hand, Ending Average Cost and Ending Inv On-Hand Value. Quantity columns
are **stock units** (``qty_base`` on ON_HAND lines) and value columns are **primary currency**
(``value_base``, the tenant base currency). The repo's average cost is the page's formula
``value / quantity`` (``null`` when the quantity is zero); it is a period reference, not the
``item_cost.avg_cost`` record.

Period semantics (repo definition; NetSuite's page is not explicit about the boundary):

* ``date_from`` / ``date_to`` are inclusive and both required; ``date_from <= date_to``.
* **Beginning** = sum of all ON_HAND ledger lines with ``transaction_date < date_from``.
* **Period flows** = ON_HAND ledger lines with ``date_from <= transaction_date <= date_to``, so a
  posting dated exactly on ``date_from`` is a flow (not part of beginning) and one dated exactly on
  ``date_to`` is included.
* **Ending** = beginning + (total input - total output) by quantity and
  beginning + value_of_inputs - value_of_outputs by value. Both are also evaluated from the same
  signed ``qty_base`` / ``value_base`` facts, so the identities hold exactly.
* ``last_receipt_date`` / ``last_sales_date`` are the latest date inside the period in the
  **Receipts** / **Sales** buckets (not Other Inv Inputs / Other Inv Outputs); blank (``null``)
  when the bucket has no activity in the period.

Movement classification (repo mapping, labelled as such; no NetSuite parity is claimed):

* **Receipts** — ``RECEIPT``, ``ASSEMBLY_BUILD``, ``WIP_COMPLETION`` lines moving **IN**. This is
  NetSuite's "item receipts, standalone bills, assembly builds, and work order completions".
* **Sales** — ``FULFILLMENT`` and ``KIT_FULFILLMENT`` lines moving **OUT** (NetSuite: "cash sales,
  standalone invoices, and item fulfillments").
* **Other Inv Inputs** — every other physical line moving **IN**: positive ``ADJUSTMENT``,
  ``WORKSHEET``, ``TRANSFER``, ``RETURN``, ``TO_RECEIPT``, ``COUNT_VARIANCE``,
  ``CONSIGNED_RECEIPT``, ``CONSIGNED_ADJUST``, ``CONSIGNED_OWNERSHIP``, ``ASSEMBLY_UNBUILD``
  component returns, and reversal / bootstrap lines.
* **Other Inv Outputs** — every other physical line moving **OUT**: negative ``ADJUSTMENT``,
  ``WORKSHEET``, ``TRANSFER``, ``TO_FULFILLMENT``, ``VENDOR_RETURN``, ``WIP_ISSUE``,
  ``ASSEMBLY_UNBUILD`` assembly leg, assembly-build/WIP-completion component issues,
  ``COUNT_VARIANCE``, consigned adjustments/ownership, reversals and bootstrap lines.
* **Value-only lines** (``qty_base = 0``) add no quantity. Only the inventory-capitalising classes
  ``REVALUATION``, ``STANDARD_REVALUATION``, ``LANDED_COST`` and ``LANDED_COST_EST`` change the
  inventory asset value; they are allocated to **Value of Inputs** when ``value_base >= 0`` and to
  **Value of Outputs** when ``value_base < 0`` (reported as ``-value_base``), so the ending-value
  roll-forward includes revaluations and landed costs. The remaining value-only classes
  (``COST_ONLY``, ``VARIANCE``, ``COGS_ADJUST``, ``DROP_SHIP``) are **excluded** from beginning /
  ending value and from Value of Inputs / Value of Outputs: repo posting rules treat them as
  AP/accrual, variance, COGS or drop-ship reclasses, not inventory value (the C-10 cost gate
  likewise excludes ``COGS_ADJUST``/``VARIANCE`` from ``item_cost.value_base``). This is a labelled
  repo definition, not a NetSuite GL account balance (the repo has no GL).
* **Direction** is authoritative for input vs output; ``value_base`` is reported signed for the
  physical buckets. In normal flows Value of Inputs / Value of Outputs are non-negative; a
  negative input value or positive output value keeps its sign so the roll-forward stays exact.
* ``qty_class = 'IN_TRANSIT'`` lines are **excluded**: this is an on-hand report. A transfer-order
  fulfilment leaves on-hand at the source (Other Inv Outputs) and a transfer-order receipt arrives
  on-hand at the destination (Other Inv Inputs); the in-transit leg itself is not on-hand.
* A line is in exactly one bucket: unknown movement types fall back by direction, and a physical
  line with a missing/foreign direction falls back by the sign of ``qty_base``. No physical line is
  dropped from the roll-forward.

Rows are emitted only for grains with non-zero beginning/ending or period activity; a fully
zeroed historical grain (beginning 0, no period flow) is omitted. Ordering is deterministic:
``item_id, location_id, class_ref, department_ref, subsidiary_ref`` ascending (dimension text
coalesced to ``''`` for ordering/cursors, ``null`` in the payload).
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.reporting.service import (
    DEFAULT_PAGE,
    MAX_PAGE,
    ReportingError,
    decode_cursor,
    encode_cursor,
    json_safe,
)

#: NetSuite "Receipts": item receipts, assembly builds, work order completions (moving IN).
RECEIPT_MOVEMENT_TYPES: frozenset[str] = frozenset({"RECEIPT", "ASSEMBLY_BUILD", "WIP_COMPLETION"})
#: NetSuite "Sales": sales/fulfilments (moving OUT).
SALES_MOVEMENT_TYPES: frozenset[str] = frozenset({"FULFILLMENT", "KIT_FULFILLMENT"})
#: Value-only (qty 0) classes that capitalise into inventory value (T-24 / T-26 / T-27 semantics).
#: COST_ONLY, VARIANCE, COGS_ADJUST and DROP_SHIP are non-inventory value postings and are excluded.
INVENTORY_VALUE_ONLY_MOVEMENT_TYPES: frozenset[str] = frozenset({
    "REVALUATION", "STANDARD_REVALUATION", "LANDED_COST", "LANDED_COST_EST",
})

SUMMARY_ORDER_KEY: tuple[str, ...] = ("item_id", "location_id", "class_ref", "department_ref", "subsidiary_ref")
SUMMARY_FILTERS: tuple[str, ...] = (
    "item_id", "location_id", "class_ref", "department_ref", "subsidiary_ref", "status_id", "ownership",
    "date_from", "date_to",
)
SUMMARY_REQUIRED_FILTERS: tuple[str, ...] = ("date_from", "date_to")
_UUID_FILTERS = frozenset({"item_id", "location_id", "status_id"})
_OWNERSHIPS = frozenset({"OWNED", "CONSIGNED", "IN_TRANSIT"})
_DATE_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_SCOPE_COLUMNS = {"LOCATION": "location_id", "CLASS": "class_ref", "DEPARTMENT": "department_ref",
                  "SUBSIDIARY": "subsidiary_ref"}


def movement_bucket(*, movement_type: str, movement_direction: str, qty_base: Decimal,
                    value_base: Decimal) -> str:
    """Pure mirror of the SQL bucket ``CASE`` (used by the mapping unit tests).

    Returns one of ``RECEIPTS``, ``SALES``, ``OTHER_INPUTS``, ``OTHER_OUTPUTS``, ``VALUE_IN``,
    ``VALUE_OUT`` or ``EXCLUDED`` (a non-inventory value-only posting).
    """
    if qty_base == 0:
        if movement_type not in INVENTORY_VALUE_ONLY_MOVEMENT_TYPES:
            return "EXCLUDED"
        return "VALUE_IN" if value_base >= 0 else "VALUE_OUT"
    if movement_direction == "IN":
        return "RECEIPTS" if movement_type in RECEIPT_MOVEMENT_TYPES else "OTHER_INPUTS"
    if movement_direction == "OUT":
        return "SALES" if movement_type in SALES_MOVEMENT_TYPES else "OTHER_OUTPUTS"
    if qty_base > 0:
        return "OTHER_INPUTS"
    if qty_base < 0:
        return "OTHER_OUTPUTS"
    return "VALUE_IN"


def bucket_case_sql() -> str:
    """SQL ``CASE`` whose values match :func:`movement_bucket`."""
    receipts = ", ".join(f"'{value}'" for value in sorted(RECEIPT_MOVEMENT_TYPES))
    sales = ", ".join(f"'{value}'" for value in sorted(SALES_MOVEMENT_TYPES))
    capitalising = ", ".join(f"'{value}'" for value in sorted(INVENTORY_VALUE_ONLY_MOVEMENT_TYPES))
    return (
        "CASE WHEN qty_base = 0 THEN "
        f"CASE WHEN movement_type IN ({capitalising}) THEN "
        "CASE WHEN value_base >= 0 THEN 'VALUE_IN' ELSE 'VALUE_OUT' END "
        "ELSE 'EXCLUDED' END "
        f"WHEN movement_direction = 'IN' THEN CASE WHEN movement_type IN ({receipts}) "
        "THEN 'RECEIPTS' ELSE 'OTHER_INPUTS' END "
        f"WHEN movement_direction = 'OUT' THEN CASE WHEN movement_type IN ({sales}) "
        "THEN 'SALES' ELSE 'OTHER_OUTPUTS' END "
        "WHEN qty_base > 0 THEN 'OTHER_INPUTS' "
        "WHEN qty_base < 0 THEN 'OTHER_OUTPUTS' "
        "ELSE 'VALUE_IN' END"
    )


@dataclass(slots=True)
class SummaryPage:
    items: list[dict[str, Any]]
    next_cursor: str | None
    freshness: dict[str, Any]
    as_of: str
    date_from: str
    date_to: str
    currency_code: str | None


def _as_date(value: date | str, name: str) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    raw = str(value).strip()
    if not _DATE_PATTERN.match(raw):
        raise ReportingError("REPORT_DATE_INVALID", f"{name} must be an ISO date (YYYY-MM-DD)",
                             status_code=422, details={"filter": name, "value": raw})
    try:
        return date.fromisoformat(raw)
    except ValueError as exc:
        raise ReportingError("REPORT_DATE_INVALID", f"{name} is not a valid calendar date",
                             status_code=422, details={"filter": name, "value": raw}) from exc


def parse_summary_dates(date_from: date | str, date_to: date | str) -> tuple[date, date]:
    """Validate the required period bounds; both are inclusive and ``date_from <= date_to``."""
    if date_from in (None, "") or date_to in (None, ""):
        raise ReportingError("REPORT_DATE_REQUIRED", "date_from and date_to are required (YYYY-MM-DD)",
                             status_code=422)
    frm = _as_date(date_from, "date_from")
    to = _as_date(date_to, "date_to")
    if frm > to:
        raise ReportingError("REPORT_DATE_RANGE_INVALID", "date_from must be on or before date_to",
                             status_code=422,
                             details={"date_from": frm.isoformat(), "date_to": to.isoformat()})
    return frm, to


def normalise_summary_filters(filters: Mapping[str, Any] | None) -> dict[str, Any]:
    """Validate and normalise the optional summary filters (UUID / ownership / dimension text)."""
    clean: dict[str, Any] = {}
    for key, raw in (filters or {}).items():
        if key in SUMMARY_REQUIRED_FILTERS or raw is None or raw == "":
            continue
        if key not in SUMMARY_FILTERS:
            raise ReportingError("REPORT_FILTER_NOT_ALLOWED", f"filter {key!r} is not allowed for v_stock_ledger summary",
                                 status_code=422, details={"filter": key})
        value = str(raw).strip()
        if not value:
            continue
        if key in _UUID_FILTERS:
            try:
                clean[key] = str(UUID(value))
            except (ValueError, AttributeError, TypeError) as exc:
                raise ReportingError("REPORT_FILTER_INVALID", f"filter {key!r} must be a UUID",
                                     status_code=422, details={"filter": key, "value": value}) from exc
        elif key == "ownership":
            upper = value.upper()
            if upper not in _OWNERSHIPS:
                raise ReportingError("REPORT_FILTER_INVALID",
                                     "ownership must be one of OWNED, CONSIGNED, IN_TRANSIT",
                                     status_code=422, details={"filter": key, "value": value})
            clean[key] = upper
        else:  # class_ref / department_ref / subsidiary_ref
            clean[key] = value
    return clean


def build_summary_sql(*, tenant_id: str, date_from: date, date_to: date,
                      filters: Mapping[str, Any] | None = None,
                      scope: Mapping[str, Sequence[str]] | None = None,
                      cursor_values: Sequence[Any] | None = None,
                      limit: int = DEFAULT_PAGE, max_limit: int = MAX_PAGE) -> tuple[str, dict[str, Any]]:
    """Build the parameterised summary query; returns ``(sql, params)``."""
    clean = normalise_summary_filters(filters)
    params: dict[str, Any] = {"tenant": str(tenant_id), "date_from": date_from, "date_to": date_to}
    clauses = [
        "tenant_id = CAST(:tenant AS uuid)",
        "qty_class = 'ON_HAND'",
        "transaction_date <= CAST(:date_to AS date)",
    ]
    for key, value in clean.items():
        if key in _UUID_FILTERS:
            column = "inventory_status_id" if key == "status_id" else key
            clauses.append(f"{column} = CAST(:f_{key} AS uuid)")
        elif key == "ownership":
            clauses.append(f"ownership = CAST(:f_{key} AS text)")
        else:
            clauses.append(f"BTRIM({key}) = CAST(:f_{key} AS text)")
        params[f"f_{key}"] = value
    for scope_type, values in (scope or {}).items():
        if not values:
            continue
        scope_column = _SCOPE_COLUMNS.get(str(scope_type).upper())
        if not scope_column:
            # Fail closed: an unknown scope type cannot be applied to the summary either.
            raise ReportingError(
                "REPORT_SCOPE_UNENFORCEABLE",
                f"report 'v_stock_ledger' cannot be constrained by {scope_type} data scope; access denied",
                status_code=403,
                details={
                    "view": "v_stock_ledger",
                    "scope_types": [str(scope_type).upper()],
                    "reason": "view_lacks_scope_dimension",
                },
            )
        param = f"scope_{scope_type.lower()}"
        if scope_column == "location_id":
            clauses.append(f"CAST(location_id AS text) = ANY(CAST(:{param} AS text[]))")
        else:
            clauses.append(f"BTRIM({scope_column}) = ANY(CAST(:{param} AS text[]))")
        params[param] = [str(value) for value in values]
    where = " AND ".join(clauses)

    cursor_sql = ""
    if cursor_values is not None:
        cursor_sql = (
            " AND (item_id, location_id, COALESCE(class_ref, ''), COALESCE(department_ref, ''), "
            "COALESCE(subsidiary_ref, '')) > (CAST(:cursor_0 AS uuid), CAST(:cursor_1 AS uuid), "
            "CAST(:cursor_2 AS text), CAST(:cursor_3 AS text), CAST(:cursor_4 AS text))"
        )
        for index, value in enumerate(cursor_values):
            params[f"cursor_{index}"] = value

    params["row_limit"] = max(1, min(int(limit), max(1, int(max_limit)))) + 1
    sql = f"""
WITH scoped AS (
    SELECT item_id, location_id,
           NULLIF(BTRIM(item_number), '') AS item_number,
           NULLIF(BTRIM(item_name), '') AS item_name,
           NULLIF(BTRIM(location_code), '') AS location_code,
           NULLIF(BTRIM(class_ref), '') AS class_ref,
           NULLIF(BTRIM(department_ref), '') AS department_ref,
           NULLIF(BTRIM(subsidiary_ref), '') AS subsidiary_ref,
           transaction_date AS effective_date,
           qty_base, value_base,
           {bucket_case_sql()} AS bucket
      FROM reporting.v_stock_ledger
     WHERE {where}
),
grouped AS (
    SELECT item_id, location_id, class_ref, department_ref, subsidiary_ref,
           MAX(item_number) AS item_number,
           MAX(item_name) AS item_name,
           MAX(location_code) AS location_code,
           COALESCE(SUM(qty_base) FILTER (WHERE effective_date < CAST(:date_from AS date)), 0) AS beginning_qty_on_hand,
           COALESCE(SUM(value_base) FILTER (WHERE effective_date < CAST(:date_from AS date) AND bucket <> 'EXCLUDED'), 0) AS beginning_value,
           COALESCE(SUM(qty_base) FILTER (WHERE effective_date >= CAST(:date_from AS date) AND bucket = 'RECEIPTS'), 0) AS receipts_qty,
           COALESCE(SUM(qty_base) FILTER (WHERE effective_date >= CAST(:date_from AS date) AND bucket = 'OTHER_INPUTS'), 0) AS other_inputs_qty,
           COALESCE(SUM(value_base) FILTER (WHERE effective_date >= CAST(:date_from AS date) AND bucket IN ('RECEIPTS', 'OTHER_INPUTS', 'VALUE_IN')), 0) AS value_of_inputs,
           COALESCE(SUM(-qty_base) FILTER (WHERE effective_date >= CAST(:date_from AS date) AND bucket = 'SALES'), 0) AS sales_qty,
           COALESCE(SUM(-qty_base) FILTER (WHERE effective_date >= CAST(:date_from AS date) AND bucket = 'OTHER_OUTPUTS'), 0) AS other_outputs_qty,
           COALESCE(-SUM(value_base) FILTER (WHERE effective_date >= CAST(:date_from AS date) AND bucket IN ('SALES', 'OTHER_OUTPUTS', 'VALUE_OUT')), 0) AS value_of_outputs,
           MAX(effective_date) FILTER (WHERE effective_date >= CAST(:date_from AS date) AND bucket = 'RECEIPTS') AS last_receipt_date,
           MAX(effective_date) FILTER (WHERE effective_date >= CAST(:date_from AS date) AND bucket = 'SALES') AS last_sales_date
      FROM scoped
     GROUP BY item_id, location_id, class_ref, department_ref, subsidiary_ref
),
computed AS (
    SELECT item_id, location_id, class_ref, department_ref, subsidiary_ref,
           item_number, item_name, location_code,
           ROUND(beginning_qty_on_hand, 12) AS beginning_qty_on_hand,
           ROUND(beginning_value / NULLIF(beginning_qty_on_hand, 0), 12) AS beginning_average_cost,
           ROUND(beginning_value, 12) AS beginning_value,
           ROUND(receipts_qty, 12) AS receipts_qty,
           ROUND(other_inputs_qty, 12) AS other_inputs_qty,
           ROUND(receipts_qty + other_inputs_qty, 12) AS total_input_qty,
           ROUND(value_of_inputs, 12) AS value_of_inputs,
           last_receipt_date,
           ROUND(sales_qty, 12) AS sales_qty,
           ROUND(other_outputs_qty, 12) AS other_outputs_qty,
           ROUND(sales_qty + other_outputs_qty, 12) AS total_output_qty,
           ROUND(value_of_outputs, 12) AS value_of_outputs,
           last_sales_date,
           ROUND(beginning_qty_on_hand + receipts_qty + other_inputs_qty - sales_qty - other_outputs_qty, 12) AS ending_qty_on_hand,
           ROUND((beginning_value + value_of_inputs - value_of_outputs)
                 / NULLIF(beginning_qty_on_hand + receipts_qty + other_inputs_qty - sales_qty - other_outputs_qty, 0), 12) AS ending_average_cost,
           ROUND(beginning_value + value_of_inputs - value_of_outputs, 12) AS ending_value
      FROM grouped
)
SELECT * FROM computed
 WHERE (beginning_qty_on_hand <> 0 OR beginning_value <> 0
        OR receipts_qty <> 0 OR other_inputs_qty <> 0
        OR sales_qty <> 0 OR other_outputs_qty <> 0
        OR value_of_inputs <> 0 OR value_of_outputs <> 0){cursor_sql}
 ORDER BY item_id, location_id, COALESCE(class_ref, ''), COALESCE(department_ref, ''), COALESCE(subsidiary_ref, '')
 LIMIT :row_limit
"""
    return sql, params


async def run_stock_ledger_summary(
    session: AsyncSession,
    *,
    tenant_id: str,
    date_from: date | str,
    date_to: date | str,
    filters: Mapping[str, Any] | None = None,
    scope: Mapping[str, Sequence[str]] | None = None,
    cursor: str | None = None,
    limit: int = DEFAULT_PAGE,
    freshness: dict[str, Any] | None = None,
    max_limit: int = MAX_PAGE,
) -> SummaryPage:
    """Execute the period summary for one tenant; returns a JSON-safe :class:`SummaryPage`.

    ``max_limit`` is the page ceiling: ``MAX_PAGE`` for the ordinary summary report and the tenant's
    ``reporting.export_max_rows`` for the summary export (the export route resolves the limit).
    """
    frm, to = parse_summary_dates(date_from, date_to)
    clean = normalise_summary_filters(filters)
    limit = max(1, min(int(limit), max(1, int(max_limit))))
    cursor_values = decode_cursor(cursor, len(SUMMARY_ORDER_KEY)) if cursor else None
    if cursor_values is not None:
        try:
            cursor_values = [
                str(UUID(str(cursor_values[0]))), str(UUID(str(cursor_values[1]))),
                "" if cursor_values[2] is None else str(cursor_values[2]),
                "" if cursor_values[3] is None else str(cursor_values[3]),
                "" if cursor_values[4] is None else str(cursor_values[4]),
            ]
        except (ValueError, TypeError, AttributeError) as exc:
            raise ReportingError("REPORT_CURSOR_INVALID", "cursor does not match the report ordering",
                                 details={"cursor": cursor}) from exc
    sql, params = build_summary_sql(
        tenant_id=str(tenant_id), date_from=frm, date_to=to, filters=clean, scope=scope,
        cursor_values=cursor_values, limit=limit, max_limit=max_limit,
    )
    as_of = datetime.now(UTC)
    result = await session.execute(text(sql), params)
    raw_rows = [dict(row._mapping) for row in result.all()]
    next_cursor = None
    if len(raw_rows) > limit:
        raw_rows = raw_rows[:limit]
        last = raw_rows[-1]
        next_cursor = encode_cursor([
            last.get("item_id"), last.get("location_id"),
            last.get("class_ref") or "", last.get("department_ref") or "", last.get("subsidiary_ref") or "",
        ])
    items = [{key: json_safe(value) for key, value in row.items()} for row in raw_rows]
    currency = await session.scalar(
        text("SELECT base_currency_code FROM platform.tenant WHERE id = CAST(:tenant AS uuid)"),
        {"tenant": str(tenant_id)},
    )
    if freshness is None:
        freshness = {
            "view_name": "v_stock_ledger", "materialized": False, "last_refreshed_at": None,
            "refresh_status": "UNKNOWN", "max_staleness_seconds": 0, "degraded": False,
        }
    return SummaryPage(
        items=items,
        next_cursor=next_cursor,
        freshness=freshness,
        as_of=as_of.isoformat(),
        date_from=frm.isoformat(),
        date_to=to.isoformat(),
        currency_code=str(currency) if currency else None,
    )


__all__ = [
    "INVENTORY_VALUE_ONLY_MOVEMENT_TYPES", "RECEIPT_MOVEMENT_TYPES", "SALES_MOVEMENT_TYPES",
    "SUMMARY_FILTERS", "SUMMARY_ORDER_KEY",
    "SUMMARY_REQUIRED_FILTERS", "SummaryPage", "bucket_case_sql", "build_summary_sql",
    "movement_bucket", "normalise_summary_filters", "parse_summary_dates",
    "run_stock_ledger_summary",
]
