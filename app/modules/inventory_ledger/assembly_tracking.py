"""Validate physical dimensions before append-only ledger writes and serial projection triggers."""

from collections.abc import Mapping
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.inventory_ledger.errors import ValidationFailed

Row = dict[str, Any]


async def validate_tracked_assemblies(db: AsyncSession, tenant: UUID, command: Mapping[str, Any]) -> None:
    lines = command["movements"]
    modes: dict[UUID, str] = dict(
        (
            await db.execute(
                text(
                    "SELECT item_id, mode FROM item_master.assembly_tracking "
                    "WHERE tenant_id=:tenant AND item_id=ANY(CAST(:items AS uuid[]))"
                ),
                {"tenant": tenant, "items": list({line["item_id"] for line in lines})},
            )
        )
        .tuples()
        .all()
    )
    # A movement for an ordinary SKU can still carry identifiers. Protect assembly
    # identities even when the caller supplies a different item on the ledger line.
    other_refs = [ref for line in lines if line["item_id"] not in modes for ref in (line, *line["details"])]
    serial_ids = {ref["serial_id"] for ref in other_refs if ref["serial_id"]}
    lot_ids = {ref["lot_id"] for ref in other_refs if ref["lot_id"]}
    if (serial_ids or lot_ids) and await db.scalar(
        text("""
            SELECT EXISTS (
                SELECT 1 FROM traceability.serial_number s
                JOIN item_master.assembly_tracking a ON a.tenant_id=s.tenant_id AND a.item_id=s.item_id
                WHERE s.tenant_id=:tenant AND s.id=ANY(CAST(:serials AS uuid[]))
                UNION ALL
                SELECT 1 FROM traceability.lot l
                JOIN item_master.assembly_tracking a ON a.tenant_id=l.tenant_id AND a.item_id=l.item_id
                WHERE l.tenant_id=:tenant AND l.id=ANY(CAST(:lots AS uuid[]))
            )
        """),
        {"tenant": tenant, "serials": list(serial_ids), "lots": list(lot_ids)},
    ):
        raise ValidationFailed("Assembly identity belongs to a different item", code="TRACKING_MISMATCH")
    if not modes:
        return
    if not await db.scalar(
        text(
            "SELECT is_enabled FROM platform.feature_flag WHERE tenant_id=:tenant AND flag_key='inventory.numbered.enabled'"
        ),
        {"tenant": tenant},
    ):
        raise ValidationFailed("Numbered inventory is disabled", code="NUMBERING_DISABLED")

    lots: dict[UUID, UUID] = {}
    serials: dict[UUID, dict[bool, tuple[Row, Row]]] = {}
    for line in lines:
        item = line["item_id"]
        if item not in modes:
            continue
        mode = modes[item]
        for detail in line["details"]:
            lot, serial, qty = detail["lot_id"], detail["serial_id"], detail["qty_base"]
            if bool(lot) != (mode in ("LOT", "BOTH")) or bool(serial) != (mode in ("SERIAL", "BOTH")):
                raise ValidationFailed("Assembly dimensions do not match tracking mode", code="TRACKING_MISMATCH")
            if any(line[k] and line[k] != detail[k] for k in ("lot_id", "serial_id")) or qty * line["qty_base"] <= 0:
                raise ValidationFailed("Conflicting assembly detail and movement")
            if lot and lots.setdefault(lot, item) != item:
                raise ValidationFailed("Lot cannot refer to multiple items")
            if serial:
                legs = serials.setdefault(serial, {})
                if abs(qty) != 1 or (qty > 0) in legs:
                    raise ValidationFailed("One unit per distinct serial is required", code="SERIAL_CONFLICT")
                legs[qty > 0] = (line, detail)
    if lots:
        rows = (
            (
                await db.execute(
                    text(
                        "SELECT id,item_id FROM traceability.lot WHERE tenant_id=:tenant AND id=ANY(CAST(:ids AS uuid[])) "
                        "AND is_active AND (expiry_date IS NULL OR expiry_date>=:day) ORDER BY id FOR SHARE"
                    ),
                    {"tenant": tenant, "ids": list(lots), "day": command["transaction_date"]},
                )
            )
            .tuples()
            .all()
        )
        if dict(rows) != lots:
            raise ValidationFailed("An active, unexpired lot of this assembly is required", code="LOT_UNAVAILABLE")
    if not serials:
        return

    if command.get("reversal_of_transaction_id") and any(len(legs) == 2 for legs in serials.values()):
        # 0039 updates the projection after each insert. Reverse the destination before
        # restoring the source so the final serial position is the original bin.
        lines.sort(key=lambda line: line["qty_base"] > 0)
    params = {"tenant": tenant, "ids": list(serials)}
    # Lock identities across locations. A balance lock alone cannot protect a first receipt.
    rows = (
        (
            await db.execute(
                text(
                    "SELECT s.id,s.item_id,s.state,s.ownership,t.reversal_of_transaction_id AS reversed FROM traceability.serial_number s "
                    "LEFT JOIN inventory_ledger.inventory_transaction t ON t.tenant_id=s.tenant_id AND t.id=s.last_transaction_id "
                    "WHERE s.tenant_id=:tenant AND s.id=ANY(CAST(:ids AS uuid[])) ORDER BY s.id FOR UPDATE OF s"
                ),
                params,
            )
        )
        .mappings()
        .all()
    )
    if len(rows) != len(serials):
        raise ValidationFailed("Registered assembly serials required", code="SERIAL_REQUIRED")
    positions = (
        await db.execute(
            text(
                "SELECT serial_id,lot_id,location_id,inventory_status_id,ownership,qty_class,qty_on_hand FROM inventory_ledger.inventory_balance "
                "WHERE tenant_id=:tenant AND serial_id=ANY(CAST(:ids AS uuid[]))"
            ),
            params,
        )
    ).all()
    current = {}
    for balance in positions:
        if any(detail["lot_id"] != balance.lot_id for _, detail in serials[balance.serial_id].values()):
            raise ValidationFailed("Serial is bound to another lot", code="TRACKING_MISMATCH")
        if balance.qty_on_hand:
            current[balance.serial_id] = balance
    for serial_row in rows:
        legs = serials[serial_row["id"]]
        position = current.get(serial_row["id"])
        if any(line["item_id"] != serial_row["item_id"] for line, _ in legs.values()):
            raise ValidationFailed("Serial does not belong to this assembly", code="SERIAL_MISMATCH")
        if False in legs:
            source, detail = legs[False]
            if (
                not position
                or position.qty_on_hand != 1
                or (source["location_id"], detail["inventory_status_id"], detail["ownership"], source["qty_class"])
                != (position.location_id, position.inventory_status_id, position.ownership, position.qty_class)
            ):
                raise ValidationFailed("Assembly serial is unavailable at the source", code="SERIAL_CONFLICT")
        elif serial_row["state"] == "UNKNOWN" and legs[True][1]["ownership"] != serial_row["ownership"]:
            raise ValidationFailed("Serial ownership differs from registered custody", code="TRACKING_MISMATCH")
        elif position or (
            serial_row["state"] != "UNKNOWN"
            and not serial_row["reversed"]
            and command["posting_type"] in {"T-01", "T-15"}
        ):
            raise ValidationFailed("Assembly serial is already in use", code="SERIAL_CONFLICT")
        if len(legs) == 2 and legs[False][1]["lot_id"] != legs[True][1]["lot_id"]:
            raise ValidationFailed("A transfer must preserve the serial's lot")
