"""Apply frozen PO requirements at both count and posting, under the PO lock."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any
from uuid import UUID

from app.modules.item_master.tracking import tracking_mode
from app.modules.procurement.errors import InvalidStateTransition, ValidationFailed
from app.modules.procurement.receiving_policy import controlled_lines, has_policy
from app.modules.procurement.service import ZERO, ProcurementService, _as_uuid, qty


class SerialConflict(InvalidStateTransition):
    code = "RECEIPT_SERIAL_CONFLICT"


async def policies_for_count(
    service: ProcurementService,
    po_id: Any,
    lines: Sequence[Mapping[str, Any]],
    *,
    existing: bool = False,
) -> dict[str, dict[str, Any]]:
    """An explicit PO line always follows its approval, including pre-policy approvals."""
    policies = await controlled_lines(service.session, service.tenant_id, po_id) if po_id else {}
    selected = {}
    for line in lines:
        ref = line.get("purchase_order_line_id")
        if ref and str(ref) in policies:
            selected[str(ref)] = policies[str(ref)]
        elif not existing and not ref and await has_policy(service.session, service.tenant_id, line["item_id"]):
            raise ValidationFailed("controlled items require a matching approved purchase order line")
    return selected


async def _lock_serials(
    service: ProcurementService, serials: dict[UUID, UUID], receipt_id: Any
) -> None:
    # Serialize reservations across POs before looking for competing drafts. An actual T-02
    # removes a serial from stock and permits a corrected receipt of that same physical unit.
    rows = await service._all(
        """SELECT s.id, s.item_id, s.state, s.ownership, t.reversal_of_transaction_id AS reversed_id
           FROM traceability.serial_number s
           LEFT JOIN inventory_ledger.inventory_transaction t
             ON t.tenant_id=s.tenant_id AND t.id=s.last_transaction_id AND t.transaction_type='T-02'
           WHERE s.tenant_id=:tenant_id AND s.id=ANY(CAST(:ids AS uuid[]))
           ORDER BY s.id FOR UPDATE OF s""",
        ids=list(serials),
    )
    if len(rows) != len(serials) or any(serials[_as_uuid(r["id"])] != _as_uuid(r["item_id"]) for r in rows):
        raise ValidationFailed("serial does not belong to the received item")
    if any(r["ownership"] != "OWNED" for r in rows):
        raise ValidationFailed("a controlled purchase cannot change the registered serial's ownership")
    if any(r["state"] != "UNKNOWN" and not (r["state"] == "SCRAPPED" and r["reversed_id"]) for r in rows):
        raise SerialConflict("a received serial is already in use")
    if await service._scalar(
        """SELECT 1 FROM procurement.item_receipt_detail d
           JOIN procurement.item_receipt_line l ON l.tenant_id=d.tenant_id AND l.id=d.item_receipt_line_id
           JOIN procurement.item_receipt r ON r.tenant_id=l.tenant_id AND r.id=l.item_receipt_id
           WHERE d.tenant_id=:tenant_id AND d.serial_id=ANY(CAST(:ids AS uuid[]))
             AND r.id IS DISTINCT FROM :receipt AND r.status IN ('DRAFT','PENDING_POSTING','POSTED')
           LIMIT 1""",
        ids=list(serials), receipt=_as_uuid(receipt_id) if receipt_id else None,
    ):
        raise SerialConflict("a received serial is reserved on another receipt")


async def validate_count(
    service: ProcurementService,
    po: Mapping[str, Any],
    receipt: Mapping[str, Any],
    policies: Mapping[str, dict[str, Any]],
    *,
    receipt_id: Any = None,
) -> list[dict[str, Any]]:
    """Resolve defaults once at count and revalidate the stored dimensions before posting."""
    lines = [dict(line) for line in receipt["lines"]]
    if any(p["tracking"] != "NONE" for p in policies.values()) and not await service._flag("inventory.numbered.enabled"):
        raise InvalidStateTransition("Enable numbered inventory for tracked receipts", code="NUMBERING_DISABLED")
    serials: dict[UUID, UUID] = {}
    for line in lines:
        ref = str(line.get("purchase_order_line_id"))
        if ref not in policies:
            continue
        policy = policies[ref]
        item_id = _as_uuid(line["item_id"])
        ordered = await service._one(
            """SELECT l.*, i.base_uom_id FROM procurement.purchase_order_line l
               JOIN item_master.item i ON i.id=l.item_id AND i.tenant_id=l.tenant_id AND i.is_active
               WHERE l.tenant_id=:tenant_id AND l.purchase_order_id=:po AND l.id=:ref
                 AND NOT (l.is_closed OR l.is_drop_ship) FOR UPDATE OF l""",
            po=_as_uuid(po["id"]), ref=_as_uuid(ref),
        )
        if not ordered or str(item_id) != ordered["item_id"] or str(item_id) != str(policy["item_id"]):
            raise ValidationFailed("controlled receipt requires an open physical PO line for this item")
        if receipt_id:
            # The reserved total already includes this pending count.
            await service._check_receipt_capacity(ordered, ZERO)
        uom = ordered["uom_id"] or ordered["base_uom_id"]
        if uom != ordered["base_uom_id"] or str(line.get("uom_id") or uom) != str(uom):
            raise ValidationFailed("receive controlled items in the approved base unit")
        line["uom_id"] = uom
        if line.get("unit_cost") is None:
            line["unit_cost"] = ordered["unit_price"]
        destination = ordered["ship_to_location_id"] or po["ship_to_location_id"]
        location = line.get("location_id") or receipt.get("location_id") or destination
        if not location or (destination and str(location) != destination) or (
            receipt.get("location_id") and str(receipt["location_id"]) != str(location)
        ):
            raise ValidationFailed("receipt location must match the approved destination")
        line["location_id"] = location
        status = line.get("inventory_status_id") or await service._default_status_id()
        site = await service._one(
            """SELECT l.is_bins_enabled FROM traceability.location l
               JOIN traceability.inventory_status s ON s.tenant_id=l.tenant_id
               WHERE l.tenant_id=:tenant_id AND l.id=:location AND NOT l.is_inactive
                 AND s.id=:status AND s.is_active AND NOT s.is_consigned FOR SHARE OF l,s""",
            location=_as_uuid(location), status=_as_uuid(status) if status else None,
        )
        if not site:
            raise ValidationFailed("active destination and owned inventory status required")
        line["inventory_status_id"] = status
        mode = policy["tracking"]
        if mode != await tracking_mode(service.session, service.tenant_id, item_id):
            raise InvalidStateTransition("item tracking differs from the approved PO")
        if str(line.get("ownership") or "OWNED").upper() != "OWNED":
            raise ValidationFailed("controlled purchase receipts require owned stock")
        details = line.get("details")
        if details and any(line.get(field) for field in ("bin_id", "lot_id", "serial_ids")):
            raise ValidationFailed("use receipt details or line dimensions, not both")
        if not details:
            details = [
                {"bin_id": line.get("bin_id"), "lot_id": line.get("lot_id"), "serial_id": serial,
                 "qty_received": 1 if serial else line["qty_received"]}
                for serial in line.get("serial_ids") or [None]
            ]
        seen = set()
        total = ZERO
        for detail in details:
            quantity = qty(detail.get("qty_received", line["qty_received"]))
            if quantity <= ZERO or str(detail.get("ownership") or "OWNED").upper() != "OWNED":
                raise ValidationFailed("each controlled detail requires a positive owned quantity")
            if str(detail.get("inventory_status_id") or status) != str(status):
                raise ValidationFailed("detail status must match the receipt line")
            total += quantity
            serial, lot, bin_id = (detail.get(key) for key in ("serial_id", "lot_id", "bin_id"))
            identity = (str(serial), str(lot), str(bin_id))
            if identity in seen:
                raise ValidationFailed("duplicate receipt detail")
            seen.add(identity)
            if bool(serial) != (mode in {"SERIAL", "BOTH"}) or bool(lot) != (mode in {"LOT", "BOTH"}):
                raise ValidationFailed("serial and lot details must match approved tracking")
            if serial:
                if quantity != 1 or _as_uuid(serial) in serials:
                    raise ValidationFailed("one distinct serial per unit is required")
                serials[_as_uuid(serial)] = item_id
            if lot and not await service._scalar(
                "SELECT 1 FROM traceability.lot WHERE tenant_id=:tenant_id AND item_id=:item "
                "AND id=:lot AND is_active FOR SHARE", item=item_id, lot=_as_uuid(lot),
            ):
                raise ValidationFailed("an active lot for this item is required")
            if (site["is_bins_enabled"] and not bin_id) or (bin_id and not await service._scalar(
                "SELECT 1 FROM traceability.bin WHERE tenant_id=:tenant_id AND location_id=:location "
                "AND id=:bin AND is_active FOR SHARE", location=_as_uuid(location), bin=_as_uuid(bin_id),
            )):
                raise ValidationFailed("an active bin for this destination is required")
        if total != qty(line["qty_received"]):
            raise ValidationFailed("receipt detail quantities must add up to the count")
        line["details"] = details
    if serials:
        await _lock_serials(service, serials, receipt_id)
    return lines


async def void_receipt(service: ProcurementService, receipt_id: Any, actor_id: Any, reason: str) -> dict[str, Any]:
    from app.modules.procurement.receiving_evidence import reverse_evidence
    from app.modules.wms.service import WmsService

    if not reason.strip():
        raise ValidationFailed("a reason is required to void a count")
    receipt = await service._locked_receipt(receipt_id)
    if receipt["status"] != "PENDING_POSTING" or not receipt.get("purchase_order_id"):
        raise InvalidStateTransition("only pending controlled receipts may be voided")
    await service.require_local_purchase_order(receipt["purchase_order_id"])
    if not await policies_for_count(service, receipt["purchase_order_id"], receipt["lines"]):
        raise InvalidStateTransition("only pending controlled receipts may be voided")
    await reverse_evidence(service.session, service.tenant_id, receipt_id, actor_id)
    await WmsService(service.session, service.tenant_id).release_count(receipt_id, reason, actor_id, void=True)
    await service._exec(
        "UPDATE procurement.item_receipt SET status='VOID', updated_at=now(), updated_by=:actor, "
        "version=version+1 WHERE tenant_id=:tenant_id AND id=:id",
        id=_as_uuid(receipt_id), actor=_as_uuid(actor_id),
    )
    await service._audit("receipt.voided", "procurement.item_receipt", receipt_id, {"reason": reason}, actor_id)
    return await service.get_receipt(receipt_id)
