"""FS-15 D-13 revenue feed: external order-boundary revenue transactions (``reporting.revenue_transaction``).

The repository has no sales-order / invoice / GL revenue source, so Inventory Revenue (V-22) and
Revenue Detail (V-23) are fed by an external order-boundary service-scope endpoint
(``PUT /api/v1/internal/order-boundary/revenue-transactions`` and the canonical un-prefixed alias
``PUT /internal/order-boundary/revenue-transactions``, scope ``platform.internal``, R-11
``Idempotency-Key`` required). This module owns the validation, the atomic replace/upsert write and
the post-write refresh of the materialised profitability projection (V-12) so revenue is reflected
immediately.

Semantics:

* every row is validated before any row is written (transaction number, positive quantity,
  non-negative sales price / total revenue, 3-letter uppercase currency, positive line number,
  duplicate ``(transaction_number, line_number)`` within the request rejected);
* item and location must exist for the authenticated tenant (checked with an explicit tenant filter
  and under the table's tenant RLS policy);
* ``replace=true`` (default) atomically deletes the tenant's revenue rows and inserts the request
  rows inside one savepoint; ``replace=false`` upserts the request rows by
  ``(transaction_number, line_number)`` and keeps existing rows that are not mentioned;
* on any failure nothing is written (the savepoint rolls back);
* after a successful write the materialised view ``reporting.v_inventory_profitability_inputs`` is
  refreshed through the migration-owned ``SECURITY DEFINER`` function
  ``reporting.refresh_profitability_inputs()`` (non-concurrently, inside the same transaction) so
  ``GET /reports/profitability`` reflects the new revenue immediately. The API DB role
  (``inventory_app``/``platform_app``) is a non-owner with no ownership/MAINTAIN on the matview and
  only EXECUTE on that function; a raw ``REFRESH MATERIALIZED VIEW`` as the app role fails with
  InsufficientPrivilegeError on production-like role setups (review 23 BLOCKER-1). If the function
  raises or does not return true, the savepoint rolls back and the feed fails (never silently claims
  success with stale profitability); the plain views V-22/V-23 are immediate.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.reporting.refresh import refresh_profitability_inputs
from app.modules.reporting.service import ReportingError

#: Maximum revenue rows accepted in one feed request (mirrors the order-boundary doubles bound).
MAX_FEED_ROWS = 5000
CURRENCY_PATTERN = re.compile(r"^[A-Z]{3}$")

_INSERT_SQL = text(
    """
    INSERT INTO reporting.revenue_transaction
        (id, tenant_id, transaction_number, line_number, transaction_date, item_id, location_id,
         quantity_sold, sales_price, total_revenue, currency_code, external_ref, created_at,
         updated_at, version)
    VALUES
        (:id, CAST(:tenant AS uuid), :transaction_number, :line_number, :transaction_date,
         CAST(:item_id AS uuid), CAST(:location_id AS uuid), :quantity_sold, :sales_price,
         :total_revenue, :currency_code, :external_ref, :created_at, :updated_at, 1)
    ON CONFLICT (tenant_id, transaction_number, line_number) DO UPDATE SET
        transaction_date = EXCLUDED.transaction_date,
        item_id = EXCLUDED.item_id,
        location_id = EXCLUDED.location_id,
        quantity_sold = EXCLUDED.quantity_sold,
        sales_price = EXCLUDED.sales_price,
        total_revenue = EXCLUDED.total_revenue,
        currency_code = EXCLUDED.currency_code,
        external_ref = EXCLUDED.external_ref,
        updated_at = EXCLUDED.updated_at,
        version = reporting.revenue_transaction.version + 1
    """
)


def _invalid(row: int, field: str, reason: str, **extra: Any) -> ReportingError:
    details: dict[str, Any] = {"row": row, "field": field, "reason": reason}
    details.update(extra)
    return ReportingError(
        "REVENUE_VALIDATION_FAILED",
        f"revenue feed row {row} is invalid: {field}: {reason}",
        status_code=422,
        details=details,
    )


def _decimal(value: Any, *, row: int, field: str) -> Decimal:
    if isinstance(value, Decimal):
        out = value
    else:
        try:
            out = Decimal(str(value))
        except (InvalidOperation, ValueError, TypeError) as exc:
            raise _invalid(row, field, "must be a decimal number") from exc
    if not out.is_finite():
        raise _invalid(row, field, "must be a finite number")
    return out


def normalise_revenue_rows(rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Validate/normalise the request rows (pure; no database access). Raises ``ReportingError`` 422."""
    if not isinstance(rows, Sequence) or isinstance(rows, str | bytes):
        raise ReportingError(
            "REVENUE_VALIDATION_FAILED", "rows must be an array", status_code=422, details={"field": "rows"}
        )
    if len(rows) > MAX_FEED_ROWS:
        raise ReportingError(
            "REVENUE_VALIDATION_FAILED",
            f"rows must contain at most {MAX_FEED_ROWS} entries",
            status_code=422,
            details={"field": "rows", "max_rows": MAX_FEED_ROWS, "row_count": len(rows)},
        )
    parsed: list[dict[str, Any]] = []
    seen: set[tuple[str, int]] = set()
    for index, raw in enumerate(rows):
        if not isinstance(raw, Mapping):
            raise _invalid(index, "row", "must be an object")
        transaction_number = str(raw.get("transaction_number") or "").strip()
        if not transaction_number:
            raise _invalid(index, "transaction_number", "is required")
        if len(transaction_number) > 100:
            raise _invalid(index, "transaction_number", "must be at most 100 characters")
        try:
            line_number = int(raw.get("line_number", 1))
        except (TypeError, ValueError) as exc:
            raise _invalid(index, "line_number", "must be an integer") from exc
        if isinstance(raw.get("line_number", 1), bool) or line_number < 1:
            raise _invalid(index, "line_number", "must be a positive integer")
        key = (transaction_number, line_number)
        if key in seen:
            raise _invalid(
                index, "transaction_number/line_number", "duplicate revenue line in request",
                transaction_number=transaction_number, line_number=line_number,
            )
        seen.add(key)

        raw_date = raw.get("transaction_date")
        if isinstance(raw_date, datetime):
            transaction_date = raw_date.date()
        elif isinstance(raw_date, date):
            transaction_date = raw_date
        else:
            try:
                transaction_date = date.fromisoformat(str(raw_date))
            except (TypeError, ValueError) as exc:
                raise _invalid(index, "transaction_date", "must be an ISO date (YYYY-MM-DD)") from exc

        try:
            item_id = raw.get("item_id") if isinstance(raw.get("item_id"), UUID) else UUID(str(raw.get("item_id")))
            location_id = (
                raw.get("location_id")
                if isinstance(raw.get("location_id"), UUID)
                else UUID(str(raw.get("location_id")))
            )
        except (TypeError, ValueError, AttributeError) as exc:
            raise _invalid(index, "item_id/location_id", "must be UUIDs") from exc

        quantity_sold = _decimal(raw.get("quantity_sold"), row=index, field="quantity_sold")
        if quantity_sold <= 0:
            raise _invalid(index, "quantity_sold", "must be > 0")
        sales_price = _decimal(raw.get("sales_price", 0), row=index, field="sales_price")
        if sales_price < 0:
            raise _invalid(index, "sales_price", "must be >= 0")
        total_revenue = _decimal(raw.get("total_revenue"), row=index, field="total_revenue")
        if total_revenue < 0:
            raise _invalid(index, "total_revenue", "must be >= 0")

        currency_code = str(raw.get("currency_code") or "USD").strip()
        if not CURRENCY_PATTERN.match(currency_code):
            raise _invalid(index, "currency_code", "must be a 3-letter uppercase ISO currency code")

        external_ref_raw = raw.get("external_ref")
        external_ref = None if external_ref_raw is None else str(external_ref_raw).strip() or None
        if external_ref is not None and len(external_ref) > 200:
            raise _invalid(index, "external_ref", "must be at most 200 characters")

        parsed.append({
            "transaction_number": transaction_number,
            "line_number": line_number,
            "transaction_date": transaction_date,
            "item_id": item_id,
            "location_id": location_id,
            "quantity_sold": quantity_sold,
            "sales_price": sales_price,
            "total_revenue": total_revenue,
            "currency_code": currency_code,
            "external_ref": external_ref,
        })
    return parsed


async def _check_references(session: AsyncSession, *, tenant_id: str, rows: Sequence[Mapping[str, Any]]) -> None:
    """Verify every referenced item and location exists for the tenant (no partial-write side effects)."""
    item_ids = list(dict.fromkeys(str(row["item_id"]) for row in rows))
    location_ids = list(dict.fromkeys(str(row["location_id"]) for row in rows))
    if item_ids:
        result = await session.execute(
            text(
                "SELECT CAST(id AS text) AS id FROM item_master.item "
                "WHERE tenant_id = CAST(:tenant AS uuid) AND CAST(id AS text) = ANY(CAST(:ids AS text[]))"
            ),
            {"tenant": tenant_id, "ids": item_ids},
        )
        found = {str(row[0]) for row in result.all()}
        missing = [item for item in item_ids if item not in found]
        if missing:
            index = next(i for i, row in enumerate(rows) if str(row["item_id"]) in missing)
            raise _invalid(index, "item_id", "item does not exist for the tenant", value=missing[0])
    if location_ids:
        result = await session.execute(
            text(
                "SELECT CAST(id AS text) AS id FROM traceability.location "
                "WHERE tenant_id = CAST(:tenant AS uuid) AND CAST(id AS text) = ANY(CAST(:ids AS text[]))"
            ),
            {"tenant": tenant_id, "ids": location_ids},
        )
        found = {str(row[0]) for row in result.all()}
        missing = [loc for loc in location_ids if loc not in found]
        if missing:
            index = next(i for i, row in enumerate(rows) if str(row["location_id"]) in missing)
            raise _invalid(index, "location_id", "location does not exist for the tenant", value=missing[0])


async def _tenant_revenue_summary(session: AsyncSession, *, tenant_id: str) -> dict[str, Any]:
    result = await session.execute(
        text(
            "SELECT COUNT(*) AS row_count, COALESCE(SUM(total_revenue), 0) AS total_revenue, "
            "       COALESCE(array_agg(DISTINCT currency_code ORDER BY currency_code), ARRAY[]::text[]) AS currencies "
            "  FROM reporting.revenue_transaction WHERE tenant_id = CAST(:tenant AS uuid)"
        ),
        {"tenant": tenant_id},
    )
    row = result.mappings().one()
    total = row["total_revenue"]
    total_text = format(total, "f") if isinstance(total, Decimal) else str(total)
    return {
        "row_count": int(row["row_count"]),
        "total_revenue": total_text,
        "currencies": [str(code) for code in (row["currencies"] or [])],
    }


async def apply_revenue_feed(
    session: AsyncSession,
    *,
    tenant_id: str,
    rows: Sequence[Mapping[str, Any]],
    replace: bool = True,
) -> dict[str, Any]:
    """Validate and atomically apply a revenue feed request; refresh V-12 and return the tenant summary."""
    normalised = normalise_revenue_rows(rows)
    await _check_references(session, tenant_id=tenant_id, rows=normalised)
    now = datetime.now(UTC)
    payload = [
        {
            "id": uuid4(),
            "tenant": tenant_id,
            "transaction_number": row["transaction_number"],
            "line_number": row["line_number"],
            "transaction_date": row["transaction_date"],
            "item_id": str(row["item_id"]),
            "location_id": str(row["location_id"]),
            "quantity_sold": row["quantity_sold"],
            "sales_price": row["sales_price"],
            "total_revenue": row["total_revenue"],
            "currency_code": row["currency_code"],
            "external_ref": row["external_ref"],
            "created_at": now,
            "updated_at": now,
        }
        for row in normalised
    ]
    async with session.begin_nested():
        if replace:
            await session.execute(
                text("DELETE FROM reporting.revenue_transaction WHERE tenant_id = CAST(:tenant AS uuid)"),
                {"tenant": tenant_id},
            )
        if payload:
            await session.execute(_INSERT_SQL, payload)
        # Materialised V-12 must reflect new revenue immediately. Refresh through the migration-role
        # SECURITY DEFINER function (the app role does not own the matview and cannot REFRESH it
        # directly); the function runs non-concurrently inside this transaction and raises on error.
        # Plain V-22/V-23 views are immediate.
        await refresh_profitability_inputs(session)
    summary = await _tenant_revenue_summary(session, tenant_id=tenant_id)
    summary["submitted_row_count"] = len(normalised)
    summary["replace"] = bool(replace)
    return summary


__all__ = ["MAX_FEED_ROWS", "CURRENCY_PATTERN", "apply_revenue_feed", "normalise_revenue_rows"]
