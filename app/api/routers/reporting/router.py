"""FS-15 Reporting API (read-only, `/api/v1`, catalogued scopes, tenant + data-scope filtered).

Thin transport over :class:`app.modules.reporting.service.ReportService`. Every endpoint is GET-only,
returns decimal strings/UTC timestamps, a stable ``next_cursor`` and freshness metadata. Cost/margin
endpoints require ``reporting.cost.view``; exports require ``reporting.export``. Router registration is
integrator-owned; this module exports ``router`` and ``ROUTE_SCOPES`` only.
"""

from __future__ import annotations

import csv
import io
from datetime import date
from typing import Annotated, Any, NoReturn

from fastapi import APIRouter, Depends, HTTPException, Query, Response

from app.api.deps import DbDep, PrincipalDep, require_scope
from app.api.routing import SCMAPIRoute
from app.api.schemas import reporting as reporting_dto
from app.api.schemas.common import PROBLEM_RESPONSES
from app.modules.reporting.catalogue import (
    ENDPOINTS,
    REPORT_ALIASES,
    REPORT_COST,
    REPORT_EXPORT,
    REPORT_READ,
)
from app.modules.reporting.service import ReportingError, ReportService

router = APIRouter(prefix="/api/v1", responses=PROBLEM_RESPONSES, tags=["reporting"], route_class=SCMAPIRoute)


def _raise(exc: Exception) -> NoReturn:
    if isinstance(exc, ReportingError):
        raise HTTPException(
            status_code=exc.status_code, detail={"code": exc.code, "message": exc.message, "details": exc.details}
        ) from exc
    raise exc


def _service(db: DbDep, principal: PrincipalDep) -> ReportService:
    return ReportService(db, tenant_id=principal.tenant_id, app_user_id=principal.app_user_id)


ServiceDep = Annotated[ReportService, Depends(_service)]
Read = Annotated[object, Depends(require_scope(REPORT_READ))]
Cost = Annotated[object, Depends(require_scope(REPORT_COST))]
Exporter = Annotated[object, Depends(require_scope(REPORT_EXPORT))]

ROUTE_SCOPES: dict[tuple[str, str], str] = {("GET", "/api/v1/reports"): REPORT_READ}
for _spec in ENDPOINTS:
    # Every registry entry (including both export routes) owns its exact mounted path.
    ROUTE_SCOPES[("GET", "/api/v1" + _spec.path)] = _spec.scope


async def _page(
    service: ReportService, view: str, filters: dict[str, Any], cursor: str | None, limit: int, fields: str | None
) -> dict[str, Any]:
    from app.modules.reporting.catalogue import FILTER_TYPES

    clean = {
        key: value
        for key, value in filters.items()
        if key in FILTER_TYPES and key not in {"cursor", "limit", "fields"} and value is not None and value != ""
    }
    try:
        page = await service.query(view, filters=clean, cursor=cursor, limit=limit, fields=fields)
    except Exception as exc:  # noqa: BLE001 - normalised to problem+json
        _raise(exc)
    return {"items": page.items, "next_cursor": page.next_cursor, "freshness": page.freshness}


@router.get("/reports", response_model=reporting_dto.ReportCatalogue)
async def report_catalogue(_: Read, service: ServiceDep) -> dict[str, Any]:
    return await service.catalogue()


@router.get("/reports/stock-ledger", response_model=reporting_dto.StockLedgerPage,
            response_model_exclude_unset=True)
async def stock_ledger(
    service: ServiceDep,
    _: Cost,
    item_id: str | None = None,
    location_id: str | None = None,
    status_id: str | None = None,
    ownership: str | None = None,
    lot_id: str | None = None,
    serial_id: str | None = None,
    transaction_type: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    source_doc_type: str | None = None,
    class_ref: str | None = None,
    department_ref: str | None = None,
    subsidiary_ref: str | None = None,
    cursor: str | None = None,
    limit: int = Query(100, ge=1, le=500),
    fields: str | None = None,
) -> dict[str, Any]:
    return await _page(service, "v_stock_ledger", locals(), cursor, limit, fields)


@router.get("/reports/stock-ledger-summary", response_model=reporting_dto.StockLedgerSummaryPage)
async def stock_ledger_summary(
    service: ServiceDep,
    _: Cost,
    date_from: Annotated[date, Query(description="Inclusive period start date (YYYY-MM-DD).")],
    date_to: Annotated[date, Query(description="Inclusive period end date (YYYY-MM-DD).")],
    item_id: str | None = None,
    location_id: str | None = None,
    class_ref: str | None = None,
    department_ref: str | None = None,
    subsidiary_ref: str | None = None,
    status_id: str | None = None,
    ownership: str | None = None,
    cursor: str | None = None,
    limit: int = Query(100, ge=1, le=500),
) -> dict[str, Any]:
    """NetSuite-shaped Stock Ledger period summary (D-13 / P4-2).

    One row per item/location plus class/department/subsidiary when present. Both period bounds are
    required and inclusive; beginning is the position strictly before ``date_from`` and flows are
    ``date_from <= transaction_date <= date_to``. Quantities are stock units and values are the
    tenant's primary (base) currency; the page carries ``as_of``, the period bounds, the currency
    code and freshness metadata. Cost-gated by ``reporting.cost.view`` like the posting-line report.
    """
    filters = {
        "item_id": item_id, "location_id": location_id, "class_ref": class_ref,
        "department_ref": department_ref, "subsidiary_ref": subsidiary_ref,
        "status_id": status_id, "ownership": ownership,
    }
    try:
        page = await service.stock_ledger_summary(
            date_from=date_from, date_to=date_to, filters=filters, cursor=cursor, limit=limit
        )
    except Exception as exc:  # noqa: BLE001 - normalised to problem+json
        _raise(exc)
    return {
        "items": page.items,
        "next_cursor": page.next_cursor,
        "freshness": page.freshness,
        "as_of": page.as_of,
        "date_from": page.date_from,
        "date_to": page.date_to,
        "currency_code": page.currency_code,
    }


def _summary_export_body(page: Any, format: str) -> tuple[str, str]:
    """Serialize a period-summary page for export with the same typed wire model as GET.

    JSON reuses ``StockLedgerSummaryPage`` serialization (UUID/date/decimal fixed-point/``as_of``
    ``…Z`` parity with the report endpoint); CSV writes one row per summary grain with the typed
    row's column order and JSON-safe cell values (``None`` -> empty cell). Like the generic
    ``/reports/{report}/export`` route, an empty CSV has no header/rows.
    """
    payload = {
        "items": page.items,
        "next_cursor": page.next_cursor,
        "freshness": page.freshness,
        "as_of": page.as_of,
        "date_from": page.date_from,
        "date_to": page.date_to,
        "currency_code": page.currency_code,
    }
    model = reporting_dto.StockLedgerSummaryPage.model_validate(payload)
    if format == "csv":
        rows = [row.model_dump(mode="json") for row in model.items]
        output = io.StringIO()
        if rows:
            writer = csv.DictWriter(output, fieldnames=list(rows[0].keys()))
            writer.writeheader()
            writer.writerows(rows)
        return output.getvalue(), "text/csv"
    return model.model_dump_json(), "application/json"


@router.get(
    "/reports/stock-ledger-summary/export",
    response_class=Response,
    response_model=None,
    dependencies=[Depends(require_scope(REPORT_EXPORT))],
)
async def export_stock_ledger_summary(
    service: ServiceDep,
    _: Exporter,
    date_from: Annotated[date, Query(description="Inclusive period start date (YYYY-MM-DD).")],
    date_to: Annotated[date, Query(description="Inclusive period end date (YYYY-MM-DD).")],
    format: str = Query("json", pattern="^(json|csv)$"),
    item_id: str | None = None,
    location_id: str | None = None,
    class_ref: str | None = None,
    department_ref: str | None = None,
    subsidiary_ref: str | None = None,
    status_id: str | None = None,
    ownership: str | None = None,
    cursor: str | None = None,
    limit: int | None = Query(default=None, ge=1),
) -> Response:
    """Export the NetSuite-shaped Stock Ledger period summary as JSON or CSV (D-13).

    Same required inclusive ``date_from``/``date_to`` and optional filters as
    ``GET /reports/stock-ledger-summary``; ``reporting.export`` is required (the existing export
    pattern, independent of ``reporting.cost.view``). ``limit`` bounds one page: when omitted the
    default is ``min(reporting.export_page_size, reporting.export_max_rows)`` (10000 / 100000 by
    default); an explicit limit may be up to ``reporting.export_max_rows`` (larger requests are
    rejected with 422 ``REPORT_LIMIT_EXCEEDED``). JSON carries ``next_cursor`` and the
    period/currency/freshness metadata, CSV emits the typed row columns of one page.
    """
    filters = {
        "item_id": item_id, "location_id": location_id, "class_ref": class_ref,
        "department_ref": department_ref, "subsidiary_ref": subsidiary_ref,
        "status_id": status_id, "ownership": ownership,
    }
    try:
        effective_limit, max_rows = await service.resolve_export_limit(limit)
        page = await service.stock_ledger_summary(
            date_from=date_from, date_to=date_to, filters=filters, cursor=cursor,
            limit=effective_limit, max_limit=max_rows,
        )
    except Exception as exc:  # noqa: BLE001 - normalised to problem+json
        _raise(exc)
    body, media_type = _summary_export_body(page, format)
    # Single-page export with an explicit continuation token (D-13 residual; see phase4/reporting.md):
    # the opaque cursor is also exposed as X-Next-Page-Token for both formats so CSV callers can
    # continue with ?cursor=<token>; the header is absent on the final page. (Kept out of the
    # docstring so the OpenAPI operation description stays byte-identical to the committed contract.)
    headers = {"X-Next-Page-Token": page.next_cursor} if page.next_cursor else None
    return Response(content=body, media_type=media_type, headers=headers)


@router.get("/reports/inventory-valuation", response_model=reporting_dto.InventoryValuationPage,
            response_model_exclude_unset=True)
async def inventory_valuation(
    service: ServiceDep,
    _: Cost,
    item_id: str | None = None,
    location_id: str | None = None,
    costing_method: str | None = None,
    as_of: str | None = None,
    cursor: str | None = None,
    limit: int = Query(100, ge=1, le=500),
    fields: str | None = None,
) -> dict[str, Any]:
    return await _page(service, "v_inventory_valuation", locals(), cursor, limit, fields)


@router.get("/reports/inventory-valuation-detail", response_model=reporting_dto.InventoryValuationDetailPage,
            response_model_exclude_unset=True)
async def inventory_valuation_detail(
    service: ServiceDep,
    _: Cost,
    item_id: str | None = None,
    location_id: str | None = None,
    layer_date_from: str | None = None,
    layer_date_to: str | None = None,
    cursor: str | None = None,
    limit: int = Query(100, ge=1, le=500),
    fields: str | None = None,
) -> dict[str, Any]:
    return await _page(service, "v_inventory_valuation_detail", locals(), cursor, limit, fields)


@router.get("/reports/inventory-snapshot", response_model=reporting_dto.InventorySnapshotPage,
            response_model_exclude_unset=True)
async def inventory_snapshot(
    service: ServiceDep,
    _: Read,
    item_id: str | None = None,
    location_id: str | None = None,
    status_id: str | None = None,
    category_id: str | None = None,
    as_of: str | None = None,
    cursor: str | None = None,
    limit: int = Query(100, ge=1, le=500),
    fields: str | None = None,
) -> dict[str, Any]:
    return await _page(service, "v_inventory_snapshot", locals(), cursor, limit, fields)


@router.get("/reports/negative-inventory", response_model=reporting_dto.NegativeInventoryPage,
            response_model_exclude_unset=True)
async def negative_inventory(
    service: ServiceDep,
    _: Cost,
    item_id: str | None = None,
    location_id: str | None = None,
    include_estimated: bool | None = None,
    cursor: str | None = None,
    limit: int = Query(100, ge=1, le=500),
    fields: str | None = None,
) -> dict[str, Any]:
    return await _page(service, "v_negative_inventory", locals(), cursor, limit, fields)


@router.get("/reports/backorders", response_model=reporting_dto.BackordersPage,
            response_model_exclude_unset=True)
async def backorders(
    service: ServiceDep,
    _: Read,
    item_id: str | None = None,
    location_id: str | None = None,
    external_ref: str | None = None,
    required_by_to: str | None = None,
    cursor: str | None = None,
    limit: int = Query(100, ge=1, le=500),
    fields: str | None = None,
) -> dict[str, Any]:
    return await _page(service, "v_backorders", locals(), cursor, limit, fields)


@router.get("/reports/pending-fulfillment", response_model=reporting_dto.PendingFulfillmentPage,
            response_model_exclude_unset=True)
async def pending_fulfillment(
    service: ServiceDep,
    _: Read,
    item_id: str | None = None,
    location_id: str | None = None,
    external_ref: str | None = None,
    required_by_from: str | None = None,
    required_by_to: str | None = None,
    cursor: str | None = None,
    limit: int = Query(100, ge=1, le=500),
    fields: str | None = None,
) -> dict[str, Any]:
    return await _page(service, "v_pending_fulfillment", locals(), cursor, limit, fields)


@router.get("/reports/inventory-activity", response_model=reporting_dto.InventoryActivityDetailPage,
            response_model_exclude_unset=True)
async def inventory_activity(
    service: ServiceDep,
    _: Read,
    item_id: str | None = None,
    location_id: str | None = None,
    transaction_id: str | None = None,
    bin_id: str | None = None,
    lot_id: str | None = None,
    serial_id: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    cursor: str | None = None,
    limit: int = Query(100, ge=1, le=500),
    fields: str | None = None,
) -> dict[str, Any]:
    return await _page(service, "v_inventory_activity_detail", locals(), cursor, limit, fields)


@router.get("/reports/turnover", response_model=reporting_dto.TurnoverInputsPage,
            response_model_exclude_unset=True)
async def turnover(
    service: ServiceDep,
    _: Cost,
    item_id: str | None = None,
    location_id: str | None = None,
    class_ref: str | None = None,
    department_ref: str | None = None,
    subsidiary_ref: str | None = None,
    period_from: str | None = None,
    period_to: str | None = None,
    cursor: str | None = None,
    limit: int = Query(100, ge=1, le=500),
    fields: str | None = None,
) -> dict[str, Any]:
    return await _page(service, "v_inventory_turnover_inputs", locals(), cursor, limit, fields)


@router.get("/reports/profitability", response_model=reporting_dto.ProfitabilityInputsPage,
            response_model_exclude_unset=True)
async def profitability(
    service: ServiceDep,
    _: Cost,
    item_id: str | None = None,
    category_id: str | None = None,
    location_id: str | None = None,
    class_ref: str | None = None,
    department_ref: str | None = None,
    subsidiary_ref: str | None = None,
    period_from: str | None = None,
    period_to: str | None = None,
    cursor: str | None = None,
    limit: int = Query(100, ge=1, le=500),
    fields: str | None = None,
) -> dict[str, Any]:
    return await _page(service, "v_inventory_profitability_inputs", locals(), cursor, limit, fields)


@router.get("/reports/revenue", response_model=reporting_dto.RevenuePage,
            response_model_exclude_unset=True)
async def revenue(
    service: ServiceDep,
    _: Cost,
    item_id: str | None = None,
    location_id: str | None = None,
    period_from: str | None = None,
    period_to: str | None = None,
    currency_code: str | None = None,
    cursor: str | None = None,
    limit: int = Query(100, ge=1, le=500),
    fields: str | None = None,
) -> dict[str, Any]:
    """Inventory Revenue aggregate (V-22): item/location/month/currency revenue from the external feed."""
    return await _page(service, "v_revenue", locals(), cursor, limit, fields)


@router.get("/reports/revenue-detail", response_model=reporting_dto.RevenueDetailPage,
            response_model_exclude_unset=True)
async def revenue_detail(
    service: ServiceDep,
    _: Cost,
    item_id: str | None = None,
    location_id: str | None = None,
    period_from: str | None = None,
    period_to: str | None = None,
    transaction_number: str | None = None,
    currency_code: str | None = None,
    cursor: str | None = None,
    limit: int = Query(100, ge=1, le=500),
    fields: str | None = None,
) -> dict[str, Any]:
    """Inventory Revenue Detail (V-23): one row per revenue transaction line (period bounds on transaction_date)."""
    return await _page(service, "v_revenue_detail", locals(), cursor, limit, fields)


@router.get("/reports/lot-expiry", response_model=reporting_dto.LotExpiryPage,
            response_model_exclude_unset=True)
async def lot_expiry(
    service: ServiceDep,
    _: Read,
    item_id: str | None = None,
    location_id: str | None = None,
    expiry_before: str | None = None,
    include_expired: bool | None = None,
    cursor: str | None = None,
    limit: int = Query(100, ge=1, le=500),
    fields: str | None = None,
) -> dict[str, Any]:
    return await _page(service, "v_lot_expiry", locals(), cursor, limit, fields)


@router.get("/reports/serial-history", response_model=reporting_dto.SerialHistoryPage,
            response_model_exclude_unset=True)
async def serial_history(
    service: ServiceDep,
    _: Read,
    serial_id: str | None = None,
    item_id: str | None = None,
    location_id: str | None = None,
    serial_number: str | None = None,
    event: str | None = None,
    class_ref: str | None = None,
    department_ref: str | None = None,
    subsidiary_ref: str | None = None,
    occurred_from: str | None = None,
    occurred_to: str | None = None,
    cursor: str | None = None,
    limit: int = Query(100, ge=1, le=500),
    fields: str | None = None,
) -> dict[str, Any]:
    return await _page(service, "v_serial_history", locals(), cursor, limit, fields)


@router.get("/reports/consigned-balance", response_model=reporting_dto.ConsignedBalancePage,
            response_model_exclude_unset=True)
async def consigned_balance(
    service: ServiceDep,
    _: Read,
    vendor_id: str | None = None,
    agreement_id: str | None = None,
    item_id: str | None = None,
    location_id: str | None = None,
    cursor: str | None = None,
    limit: int = Query(100, ge=1, le=500),
    fields: str | None = None,
) -> dict[str, Any]:
    return await _page(service, "v_consigned_balance", locals(), cursor, limit, fields)


@router.get("/reports/quality-inspections", response_model=reporting_dto.QualityInspectionStatusPage,
            response_model_exclude_unset=True)
async def quality_inspections(
    service: ServiceDep,
    _: Read,
    item_id: str | None = None,
    location_id: str | None = None,
    status: str | None = None,
    disposition: str | None = None,
    source_entity_type: str | None = None,
    cursor: str | None = None,
    limit: int = Query(100, ge=1, le=500),
    fields: str | None = None,
) -> dict[str, Any]:
    return await _page(service, "v_quality_inspection_status", locals(), cursor, limit, fields)


@router.get("/reports/purchase-history", response_model=reporting_dto.PurchaseHistoryPage,
            response_model_exclude_unset=True)
async def purchase_history(
    service: ServiceDep,
    _: Read,
    vendor_id: str | None = None,
    item_id: str | None = None,
    location_id: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    purchase_order_id: str | None = None,
    cursor: str | None = None,
    limit: int = Query(100, ge=1, le=500),
    fields: str | None = None,
) -> dict[str, Any]:
    return await _page(service, "v_purchase_history", locals(), cursor, limit, fields)


@router.get("/reports/manufacturing-workbench", response_model=reporting_dto.ManufacturingWorkbenchPage,
            response_model_exclude_unset=True)
async def manufacturing_workbench(
    service: ServiceDep,
    _: Read,
    location_id: str | None = None,
    assembly_item_id: str | None = None,
    status: str | None = None,
    shortage_only: bool | None = None,
    cursor: str | None = None,
    limit: int = Query(100, ge=1, le=500),
    fields: str | None = None,
) -> dict[str, Any]:
    return await _page(service, "v_manufacturing_workbench", locals(), cursor, limit, fields)


@router.get("/reports/planning-workbench", response_model=reporting_dto.PlanningWorkbenchPage,
            response_model_exclude_unset=True)
async def planning_workbench(
    service: ServiceDep,
    _: Read,
    plan_id: str | None = None,
    item_id: str | None = None,
    location_id: str | None = None,
    action_type: str | None = None,
    status: str | None = None,
    cursor: str | None = None,
    limit: int = Query(100, ge=1, le=500),
    fields: str | None = None,
) -> dict[str, Any]:
    return await _page(service, "v_planning_workbench", locals(), cursor, limit, fields)


@router.get("/reports/atp-workbench", response_model=reporting_dto.AtpWorkbenchPage,
            response_model_exclude_unset=True)
async def atp_workbench(
    service: ServiceDep,
    _: Read,
    item_id: str | None = None,
    location_id: str | None = None,
    bucket_from: str | None = None,
    bucket_to: str | None = None,
    cursor: str | None = None,
    limit: int = Query(100, ge=1, le=500),
    fields: str | None = None,
) -> dict[str, Any]:
    return await _page(service, "v_atp_current", locals(), cursor, limit, fields)


@router.get("/inventory/balances/search", response_model=reporting_dto.InventoryBalancePage,
            response_model_exclude_unset=True)
async def balance_search(
    service: ServiceDep,
    _: Read,
    item_id: str | None = None,
    location_id: str | None = None,
    status_id: str | None = None,
    bin_id: str | None = None,
    as_of: str | None = None,
    cursor: str | None = None,
    limit: int = Query(100, ge=1, le=500),
    fields: str | None = None,
) -> dict[str, Any]:
    return await _page(service, "v_inventory_balance", locals(), cursor, limit, fields)


@router.get("/inventory/details/search", response_model=reporting_dto.InventoryActivityDetailPage,
            response_model_exclude_unset=True)
async def detail_search(
    service: ServiceDep,
    _: Read,
    item_id: str | None = None,
    location_id: str | None = None,
    bin_id: str | None = None,
    lot_id: str | None = None,
    serial_id: str | None = None,
    status_id: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    cursor: str | None = None,
    limit: int = Query(100, ge=1, le=500),
    fields: str | None = None,
) -> dict[str, Any]:
    return await _page(service, "v_inventory_activity_detail", locals(), cursor, limit, fields)


@router.get("/reports/open-commitments", response_model=reporting_dto.OpenCommitmentsPage,
            response_model_exclude_unset=True)
async def open_commitments(
    service: ServiceDep,
    _: Read,
    item_id: str | None = None,
    location_id: str | None = None,
    external_ref: str | None = None,
    required_by_to: str | None = None,
    cursor: str | None = None,
    limit: int = Query(100, ge=1, le=500),
    fields: str | None = None,
) -> dict[str, Any]:
    return await _page(service, "v_open_commitments", locals(), cursor, limit, fields)


@router.get("/reports/available-to-build", response_model=reporting_dto.AvailableToBuildPage,
            response_model_exclude_unset=True)
async def available_to_build(
    service: ServiceDep,
    _: Read,
    assembly_item_id: str | None = None,
    location_id: str | None = None,
    level_mode: str | None = None,
    basis: str | None = None,
    as_of: str | None = None,
    policy_version: str | None = None,
    cursor: str | None = None,
    limit: int = Query(100, ge=1, le=500),
    fields: str | None = None,
) -> dict[str, Any]:
    return await _page(service, "v_available_to_build", locals(), cursor, limit, fields)


@router.get("/reports/{report}/export", response_class=Response, response_model=None, dependencies=[Depends(require_scope(REPORT_EXPORT))])
async def export_report(
    report: str,
    service: ServiceDep,
    _: Exporter,
    format: str = Query("json", pattern="^(json|csv)$"),
    cursor: str | None = None,
    limit: int | None = Query(default=None, ge=1),
    fields: str | None = None,
) -> Response:
    if report not in REPORT_ALIASES:
        raise HTTPException(
            status_code=404, detail={"code": "REPORT_NOT_FOUND", "message": f"unknown report {report!r}"}
        )
    try:
        page = await service.export_view_page(
            report, cursor=cursor, limit=limit, format=format, fields=fields
        )
    except Exception as exc:  # noqa: BLE001
        _raise(exc)
    # Same continuation-token semantics as the summary export (D-13): the opaque next cursor is
    # exposed as X-Next-Page-Token for both JSON and CSV, and absent on the final page. Kept in a
    # comment (not a docstring) so the OpenAPI operation description stays unchanged.
    headers = {"X-Next-Page-Token": page.next_cursor} if page.next_cursor else None
    return Response(content=page.body, media_type=page.media_type, headers=headers)


__all__ = ["ROUTE_SCOPES", "router"]
