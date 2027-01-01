"""Physical delivery planning and receipt reconciliation. Only procurement posts inventory."""

from __future__ import annotations

from collections import defaultdict
from datetime import UTC, date, datetime
from decimal import Decimal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, computed_field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.idempotency_store import IdempotencyStore, build_fingerprint
from app.core.security.idempotency import IdempotencyOutcome
from app.modules.procurement.carrier_observations import RETENTION, CarrierObservation, tracking_key
from app.modules.procurement.errors import InvalidStateTransition, NotFound, QuantityExceedsOrder, ValidationFailed
from app.modules.procurement.service import ProcurementService
from app.modules.wms.service import WmsService


class Allocation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    purchase_order_line_id: UUID
    qty_expected: Decimal = Field(gt=0, max_digits=28, decimal_places=12)


class InboundPlan(BaseModel):
    """Explicit physical package in PO units. The package ID is unique across the tenant."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    package_id: str = Field(min_length=1, max_length=128, pattern=r"^[a-zA-Z0-9._/-]+$")
    location_id: UUID
    carrier_code: str | None = Field(default=None, min_length=1, max_length=64)
    tracking_number: str | None = Field(default=None, min_length=1, max_length=128)
    expected_arrival_date: date | None = None
    in_transit: bool = Field(default=False, strict=True)
    lines: list[Allocation] = Field(min_length=1, max_length=100)


class PackageLine(BaseModel):
    id: UUID
    purchase_order_line_id: UUID | None
    item_id: UUID
    qty_expected: Decimal
    uom_id: UUID | None


class Package(BaseModel):
    id: UUID
    shipment_number: str
    status: str
    location_id: UUID
    carrier_code: str | None
    tracking_number: str | None
    expected_arrival_date: date | None
    tracking: CarrierObservation | None = None
    lines: list[PackageLine] = Field(default_factory=list)

    @computed_field
    def package_id(self) -> str:
        return self.shipment_number.removeprefix(ProcurementService.SUPPLIER_PACKAGE_PREFIX)


class ReceiptLine(BaseModel):
    item_receipt_id: UUID
    item_receipt_line_id: UUID
    purchase_order_line_id: UUID | None
    inbound_shipment_id: UUID | None
    receiving_order_id: UUID | None
    status: str
    received_at: datetime
    posted_transaction_id: UUID | None
    reversal_transaction_id: UUID | None
    qty_received: Decimal
    inventory_status: str | None


class FulfillmentLine(BaseModel):
    purchase_order_line_id: UUID
    item_id: UUID | None
    uom_id: UUID | None
    ordered: Decimal
    cancelled: Decimal
    returned: Decimal
    posted: Decimal
    posted_by_status: dict[str, Decimal] = Field(
        default_factory=dict, description="Inventory status at receipt posting. Later releases or moves are separate."
    )
    open: Decimal
    draft: Decimal = Decimal(0)
    counted_deferred: Decimal = Decimal(0)
    remaining_to_count: Decimal = Decimal(0)
    expected: Decimal = Decimal(0)
    in_transit: Decimal = Decimal(0)
    delivered_pending_count: Decimal = Decimal(0)
    short: Decimal = Decimal(0)


class Fulfillment(BaseModel):
    purchase_order_id: UUID
    status: str
    external_custody: bool
    lines: list[FulfillmentLine]
    packages: list[Package]
    receipts: list[ReceiptLine]


async def fulfillment(session: AsyncSession, tenant_id: str, po_id: str) -> Fulfillment:
    """Read quantities at PO-line grain. WMS header transitions never establish a count."""
    params = {"tenant": UUID(str(tenant_id)), "po": UUID(str(po_id))}
    # Serialize this multi-query view with receipt/ASN changes, including partial counts.
    po = (
        await session.execute(
            text("""
        SELECT p.status, EXISTS (
            SELECT 1 FROM procurement.supplier_order s
            WHERE s.tenant_id=p.tenant_id AND s.purchase_order_id=p.id
        ) AS external_custody
        FROM procurement.purchase_order p WHERE p.tenant_id=:tenant AND p.id=:po FOR SHARE OF p
    """),
            params,
        )
    ).one_or_none()
    if po is None:
        raise NotFound("purchase order not found")

    rows = (
        await session.execute(
            text("""
        SELECT id AS purchase_order_line_id, item_id, uom_id, qty_ordered AS ordered,
               CASE WHEN :closed THEN qty_ordered-qty_received ELSE qty_cancelled END AS cancelled,
               qty_returned AS returned, qty_received AS posted,
               CASE WHEN :closed OR :supplier_only OR is_closed THEN 0
                    ELSE greatest(0, qty_ordered-qty_cancelled-qty_received) END AS open
        FROM procurement.purchase_order_line
        WHERE tenant_id=:tenant AND purchase_order_id=:po ORDER BY line_number
    """),
            {**params, "closed": po.status in {"CANCELLED", "VOID"}, "supplier_only": po.external_custody},
        )
    ).mappings()
    lines = {row["purchase_order_line_id"]: FulfillmentLine.model_validate(row) for row in rows}
    status_rows = await session.execute(
        text("""
        SELECT l.purchase_order_line_id, s.code, sum(d.qty_received) AS quantity
        FROM procurement.item_receipt r
        JOIN procurement.item_receipt_line l ON l.tenant_id=r.tenant_id AND l.item_receipt_id=r.id
        JOIN procurement.item_receipt_detail d ON d.tenant_id=l.tenant_id AND d.item_receipt_line_id=l.id
        JOIN traceability.inventory_status s ON s.tenant_id=d.tenant_id AND s.id=d.inventory_status_id
        WHERE r.tenant_id=:tenant AND r.purchase_order_id=:po AND r.status='POSTED'
        GROUP BY l.purchase_order_line_id, s.code
        """),
        params,
    )
    for entry in status_rows:
        if entry.purchase_order_line_id in lines:
            lines[entry.purchase_order_line_id].posted_by_status[entry.code] = entry.quantity
    receipt_rows = (
        await session.execute(
            text("""
        SELECT r.id AS item_receipt_id, l.id AS item_receipt_line_id, l.purchase_order_line_id,
               o.inbound_shipment_id, o.id AS receiving_order_id, r.status, r.received_at,
               r.posted_transaction_id, r.reversal_transaction_id, l.qty_received, s.code AS inventory_status
        FROM procurement.item_receipt r
        JOIN procurement.item_receipt_line l ON l.tenant_id=r.tenant_id AND l.item_receipt_id=r.id
        LEFT JOIN wms.receiving_order o ON o.tenant_id=r.tenant_id AND o.item_receipt_id=r.id
        LEFT JOIN traceability.inventory_status s ON s.tenant_id=l.tenant_id AND s.id=l.inventory_status_id
        WHERE r.tenant_id=:tenant AND r.purchase_order_id=:po ORDER BY r.received_at, r.id, l.line_number
    """),
            params,
        )
    ).mappings()
    receipts = [ReceiptLine.model_validate(row) for row in receipt_rows]
    counted: defaultdict[tuple[UUID, UUID], Decimal] = defaultdict(Decimal)
    completed: set[UUID] = set()
    for receipt in receipts:
        if receipt.status in {"REVERSED", "VOID"}:
            continue
        key = receipt.purchase_order_line_id
        if key is None or key not in lines:
            continue
        if receipt.status == "PENDING_POSTING":
            lines[key].counted_deferred += receipt.qty_received
        elif receipt.status == "DRAFT":
            lines[key].draft += receipt.qty_received
        if receipt.inbound_shipment_id:
            completed.add(receipt.inbound_shipment_id)
            counted[receipt.inbound_shipment_id, key] += receipt.qty_received

    shipment_rows = (
        await session.execute(
            text("""
        SELECT s.id, s.shipment_number, s.status, s.location_id, s.carrier_code,
               s.tracking_number, s.expected_arrival_date, l.id AS line_id,
               l.purchase_order_line_id, l.item_id, l.uom_id, l.qty_expected,
               c.tracking_key, c.snapshot, c.observed_at, c.last_attempt_at, c.next_poll_at, c.error_code
        FROM wms.inbound_shipment s JOIN wms.inbound_shipment_line l
          ON l.tenant_id=s.tenant_id AND l.inbound_shipment_id=s.id
        LEFT JOIN procurement.carrier_tracking c
          ON c.tenant_id=s.tenant_id AND c.inbound_shipment_id=s.id
        WHERE s.tenant_id=:tenant AND s.purchase_order_id=:po ORDER BY s.created_at, s.id, l.line_number
    """),
            params,
        )
    ).mappings()
    packages: dict[UUID, Package] = {}
    terminal_labels: set[UUID] = set()
    allocations: defaultdict[tuple[UUID, UUID], Decimal] = defaultdict(Decimal)
    for row in shipment_rows:
        shipment = row["id"]
        if shipment not in packages:
            package = Package.model_validate(row)
            if (
                package.status != "CANCELLED"
                and package.carrier_code
                and package.tracking_number
                and row["last_attempt_at"]
                and row["tracking_key"] == tracking_key(package.carrier_code, package.tracking_number)
            ):
                # Purging a delivered or returned parcel must not resurrect an old transit estimate.
                if row["observed_at"] and row["next_poll_at"] is None:
                    terminal_labels.add(shipment)
                if (not row["observed_at"] or row["observed_at"] >= datetime.now(UTC) - RETENTION) and (
                    row["snapshot"] or row["error_code"]
                ):
                    package.tracking = CarrierObservation.model_validate({**row, **(row["snapshot"] or {})})
            packages[shipment] = package
        allocation = PackageLine.model_validate({**row, "id": row["line_id"]})
        packages[shipment].lines.append(allocation)
        key = allocation.purchase_order_line_id
        if key is not None and key in lines and row["status"] != "CANCELLED":
            allocations[shipment, key] += allocation.qty_expected

    for (shipment, key), quantity in allocations.items():
        if shipment in completed:
            lines[key].short += max(Decimal(0), quantity - counted[shipment, key])
        elif packages[shipment].status != "RECEIVED":
            lines[key].expected += quantity
            package = packages[shipment]
            carrier_status = package.tracking.status if package.tracking else None
            if carrier_status == "DELIVERED" or package.status in {"ARRIVED", "RECEIVING"}:
                lines[key].delivered_pending_count += quantity
            elif shipment not in terminal_labels and (
                package.status == "IN_TRANSIT" or carrier_status in {"IN_TRANSIT", "OUT_FOR_DELIVERY"}
            ):
                lines[key].in_transit += quantity
    if not po.external_custody:
        for line in lines.values():
            line.remaining_to_count = max(Decimal(0), line.open - line.counted_deferred - line.draft)
    return Fulfillment(
        purchase_order_id=params["po"],
        status=po.status,
        external_custody=po.external_custody,
        lines=list(lines.values()),
        packages=list(packages.values()),
        receipts=receipts,
    )


async def prepare_inbound(
    session: AsyncSession,
    tenant_id: str,
    po_id: str,
    data: InboundPlan,
    actor_id: str,
    idempotency_key: str,
) -> Package:
    """Create one ASN for a verified physical shipment, never a count or receipt."""
    store = IdempotencyStore(session)
    endpoint = "supplier.prepare_inbound"
    decision = await store.guard(
        tenant_id=tenant_id,
        endpoint_id=endpoint,
        key=idempotency_key,
        actor_id=actor_id,
        request_fingerprint_hash=build_fingerprint(
            method="POST",
            tenant_id=tenant_id,
            endpoint_id=endpoint,
            path=f"/api/v1/supplier-integrations/purchase-orders/{po_id}/packages",
            body=data.model_dump(mode="json"),
        ),
    )
    if decision.outcome == IdempotencyOutcome.REPLAY and decision.record:
        return Package.model_validate(decision.record.response_body)
    decision.raise_for_conflict()

    po = await ProcurementService(session, tenant_id).require_receivable_po(po_id)
    if po["po_type"] != "STANDARD":
        raise InvalidStateTransition("only standard physical purchase orders can be packaged")
    params = {"tenant": UUID(str(tenant_id)), "po": UUID(str(po_id)), "location": data.location_id}
    rows = (
        await session.execute(
            text("""
        SELECT l.id, l.item_id, l.unit_price, l.uom_id,
               coalesce(l.ship_to_location_id, p.ship_to_location_id) AS destination
        FROM procurement.purchase_order p JOIN procurement.purchase_order_line l
          ON l.tenant_id=p.tenant_id AND l.purchase_order_id=p.id
        JOIN item_master.item i ON i.tenant_id=l.tenant_id AND i.id=l.item_id
        JOIN item_master.item_type_definition t ON t.tenant_id=i.tenant_id AND t.id=i.item_type_id
        WHERE p.tenant_id=:tenant AND p.id=:po AND i.is_active AND t.can_stock
          AND NOT (l.is_drop_ship OR l.is_special_order OR l.is_closed)
          AND (l.uom_id IS NULL OR l.uom_id=i.base_uom_id)
    """),
            params,
        )
    ).mappings()
    eligible = {row["id"]: row for row in rows}
    view = await fulfillment(session, tenant_id, po_id)
    shipment_number = ProcurementService.SUPPLIER_PACKAGE_PREFIX + data.package_id
    if any(package.shipment_number == shipment_number for package in view.packages):
        raise InvalidStateTransition("a package with this ID already exists")
    capacity = {line.purchase_order_line_id: line.remaining_to_count - line.expected for line in view.lines}
    other_path = {
        r.purchase_order_line_id
        for r in view.receipts
        if r.inbound_shipment_id is None and r.status not in {"REVERSED", "VOID"}
    }
    other_path.update(
        line.purchase_order_line_id
        for package in view.packages
        if package.status != "CANCELLED"
        and not package.shipment_number.startswith(ProcurementService.SUPPLIER_PACKAGE_PREFIX)
        for line in package.lines
    )
    shipment_lines = []
    for allocation in data.lines:
        key = allocation.purchase_order_line_id
        row = eligible.pop(key, None)
        if not row or row["destination"] != data.location_id:
            raise ValidationFailed("a unique stock PO line in base units with matching destination is required")
        if key in other_path:
            raise InvalidStateTransition("this PO line is already using a different receiving workflow")
        if allocation.qty_expected > capacity[key]:
            raise QuantityExceedsOrder("package exceeds unallocated PO quantity")
        shipment_lines.append(
            {
                "purchase_order_line_id": key,
                "qty_expected": allocation.qty_expected,
                "item_id": row["item_id"],
                "unit_cost": row["unit_price"],
                "uom_id": row["uom_id"],
            }
        )

    warehouse = await session.scalar(
        text("""
        SELECT w.id FROM wms.warehouse w JOIN traceability.location l
          ON l.tenant_id=w.tenant_id AND l.id=w.location_id
        WHERE w.tenant_id=:tenant AND w.location_id=:location AND w.is_active AND w.is_wms_enabled
          AND NOT l.is_inactive FOR SHARE OF w,l
    """),
        params,
    )
    if warehouse is None:
        raise InvalidStateTransition("an active WMS destination is required; use standard PO receipts otherwise")
    wms = WmsService(session, tenant_id)
    shipment = await wms.create_inbound_shipment(
        {
            "purchase_order_id": po_id,
            "vendor_id": po["vendor_id"],
            "location_id": data.location_id,
            "expected_arrival_date": data.expected_arrival_date,
            "carrier_code": data.carrier_code,
            "tracking_number": data.tracking_number,
            "lines": shipment_lines,
        },
        actor_id=actor_id,
        supplier_package_id=data.package_id,
    )
    if data.in_transit:
        shipment = await wms.transition_inbound_shipment(shipment["id"], "IN_TRANSIT", actor_id=actor_id)
    result = Package.model_validate(shipment)
    await store.complete(
        tenant_id=tenant_id,
        endpoint_id=endpoint,
        key=idempotency_key,
        response_status=201,
        response_body=result.model_dump(mode="json"),
        resource_id=result.id,
    )
    return result
