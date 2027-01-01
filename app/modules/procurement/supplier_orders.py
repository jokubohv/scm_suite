"""Convert reviewed listings to SCM drafts and bind explicit purchase consent to an exact quote."""

from __future__ import annotations

import hmac
import json
import os
import time
from decimal import Decimal
from uuid import UUID

from app.core.config import get_settings
from app.core.security.errors import ForbiddenScope
from app.modules.item_master import tables as items
from app.modules.procurement import supplier_models as dto
from app.modules.procurement import tables as t
from app.modules.procurement.errors import InvalidStateTransition
from app.modules.procurement.service import money
from app.modules.procurement.supplier_catalog import IDENTITY_FIELDS, adapter, digest, each_item, parts
from app.modules.procurement.supplier_store import Row, SupplierStore, now, offer, order

MAX_REVIEW_SECONDS = 600


def authorize_buyer(tenant: UUID, actor: UUID | None) -> None:
    """An operator-granted company buyer AND a PO approver are needed for confirmation."""
    try:
        buyers = json.loads(os.getenv("SCM_SUPPLIER_BUYERS", "{}"))[str(tenant)]
        if actor and isinstance(buyers, list) and str(actor) in buyers:
            return
    except (KeyError, ValueError, TypeError):
        pass
    raise ForbiddenScope("No external purchasing grant")


def _price(part: Row, quantity: int) -> str:
    minimum, multiple, available = part["minimum_qty"], part["multiple"], part["presale"]
    if not minimum or not multiple or available is None or not part["currency"]:
        raise InvalidStateTransition("Confirm currency, quantity rules and preorder availability")
    if quantity < int(minimum) or quantity > int(available) or quantity % int(multiple):
        raise InvalidStateTransition("Quantity violates supplier minimum, pack multiple or preorder availability")
    for tier in part["prices"]:
        if int(tier["minimum"]) <= quantity and (tier["maximum"] is None or quantity <= int(tier["maximum"])):
            price = Decimal(tier["unit_price"])
            if 0 < price < 10**12 and price == money(price):
                return format(price.normalize(), "f")
    raise InvalidStateTransition("A matching tier with an exact positive unit price is required")


async def selections(
    store: SupplierStore, account: Row, quantities: list[dto.SupplierQuantity], fresh: list[Row]
) -> list[Row]:
    result = []
    for line, part in zip(quantities, fresh, strict=True):
        listing = await store.lookup(offer, connection_id=account["id"], code=line.code)
        if not listing or not listing["item_vendor_id"]:
            raise InvalidStateTransition("Link this listing to a catalog item first")
        if any(listing["snapshot"].get(k) != part[k] for k in IDENTITY_FIELDS):
            raise InvalidStateTransition("Supplier identity changed. Review the import again.")
        link = await store.require(t.item_vendor, listing["item_vendor_id"])
        if (
            link["vendor_id"] != account["vendor_id"]
            or link["is_inactive"]
            or link["currency_code"] != part["currency"]
        ):
            raise InvalidStateTransition("Linked vendor or currency changed")
        if line.quantity < link["min_order_qty"]:
            raise InvalidStateTransition("Quantity is below the vendor minimum")
        item = await each_item(store, link["item_id"])
        purchasing = await store.lookup(items.item_purchasing, item_id=item["id"])
        units = [link["purchase_uom_id"], (purchasing or {}).get("purchase_uom_id")]
        if any(u and u != item["base_uom_id"] for u in units):
            raise InvalidStateTransition("A non-piece purchase unit needs manual review")
        result.append(
            {
                "item_id": str(link["item_id"]),
                "code": line.code,
                "quantity": line.quantity,
                "unit_price": _price(part, line.quantity),
                "currency": part["currency"],
                "package": part["package"],
                "model": part["model"],
                "brand": part["brand"],
                "pack_qty": part["pack_qty"],
                "uom_id": str(item["base_uom_id"]) if item["base_uom_id"] else None,
            }
        )
    return result


async def draft(store: SupplierStore, ident: UUID, data: dto.SupplierDraft) -> Row:
    account = await store.enabled(ident)
    fresh = await parts(account, [line.code for line in data.lines])
    await store.check_version(account)
    lines = await selections(store, account, data.lines, fresh)
    vendor = await store.require(t.vendor, account["vendor_id"])
    if any(line["currency"] != vendor["currency_code"] for line in lines):
        raise InvalidStateTransition("Verify supplier currency against the vendor")
    po = await store.procurement.create_purchase_order(
        {
            "vendor_id": str(account["vendor_id"]),
            "currency_code": vendor["currency_code"],
            "memo": "Supplier-held components for assembly. No warehouse receipt.",
            "lines": [
                {
                    "item_id": line["item_id"],
                    "uom_id": line["uom_id"],
                    "qty_ordered": line["quantity"],
                    "unit_price": line["unit_price"],
                    "description": line["code"],
                }
                for line in lines
            ],
        },
        actor_id=str(store.actor),
    )
    record = await store.add(
        order, connection_id=ident, purchase_order_id=UUID(str(po["id"])), selection={"lines": lines}
    )
    await store.audit("drafted", order, record)
    return record


async def validate_order(store: SupplierStore, account: Row, record: Row, fresh: list[Row], *, lock: bool) -> Row:
    if not account["allow_orders"]:
        raise InvalidStateTransition("This connection is read-only")
    po = await store.require(t.purchase_order, record["purchase_order_id"], lock=lock)
    if po["status"] != "APPROVED" or po["vendor_id"] != account["vendor_id"] or po["po_type"] != "STANDARD":
        raise InvalidStateTransition("An approved standard purchase order for this vendor is required")
    lines = record["selection"]["lines"]
    quantities = [dto.SupplierQuantity(code=line["code"], quantity=line["quantity"]) for line in lines]
    if await selections(store, account, quantities, fresh) != lines:
        raise InvalidStateTransition("Quote or item changed. Create a new draft.")
    query = (
        store.query(t.purchase_order_line)
        .where(t.purchase_order_line.c.purchase_order_id == po["id"])
        .order_by(t.purchase_order_line.c.line_number)
    )
    stored = (await store.db.execute(query)).mappings().all()
    if len(lines) != len(stored):
        raise InvalidStateTransition("Purchase order lines changed")
    for line, row in zip(lines, stored, strict=True):
        if (
            line["currency"] != po["currency_code"]
            or row["currency_code"] != line["currency"]
            or row["item_id"] != UUID(line["item_id"])
            or row["qty_ordered"] != line["quantity"]
            or row["unit_price"] != Decimal(line["unit_price"])
            or row["is_closed"]
            or row["qty_cancelled"]
            or row["qty_received"]
            or row["qty_billed"]
            or row["is_drop_ship"]
            or row["is_special_order"]
            or row["ship_to_location_id"]
            or (str(row["uom_id"]) if row["uom_id"] else None) != line["uom_id"]
        ):
            raise InvalidStateTransition("PO line differs from approved component selection")
    if (
        po["total"] != sum(Decimal(line["unit_price"]) * line["quantity"] for line in lines)
        or po["ship_to_location_id"]
    ):
        raise InvalidStateTransition("Total or fulfillment terms changed")
    return po


def review_token(account: Row, record: Row, po: Row, actor: UUID, expires: int, payload: Row) -> str:
    # Include the exact wire destination without storing the provider's shipping details.
    content = digest(
        "supplier-confirm-v1",
        account["tenant_id"],
        actor,
        account["id"],
        account["version"],
        record["id"],
        po["id"],
        po["version"],
        record["selection"]["lines"],
        payload,
        expires,
    )
    return hmac.digest(get_settings().jwt_secret.encode(), content.encode(), "sha256").hex()


async def review(store: SupplierStore, data: dto.SupplierOrderReview, token_version: int) -> Row:
    confirming = isinstance(data, dto.SupplierConfirm)
    assert store.actor
    if confirming:
        authorize_buyer(store.tenant, store.actor)
    record = await store.require(order, data.order_id)
    if record["status"] != "DRAFT":
        raise InvalidStateTransition("Already submitted for supplier delivery")
    account = await store.enabled(record["connection_id"])
    lines = record["selection"]["lines"]
    fresh = await parts(account, [line["code"] for line in lines])
    payload = adapter(account).prepare_order(lines)
    if confirming:
        await store.check_version(account)
    po = await validate_order(store, account, record, fresh, lock=confirming)
    expires = data.expires_at if isinstance(data, dto.SupplierConfirm) else int(time.time()) + MAX_REVIEW_SECONDS
    token = review_token(account, record, po, store.actor, expires, payload)
    if isinstance(data, dto.SupplierConfirm):
        if expires <= time.time() or not hmac.compare_digest(token, data.preview):
            raise InvalidStateTransition("Review expired or changed", code="STALE_PREVIEW")
        row = await store.change(
            order,
            record,
            status="READY",
            confirmed_by=store.actor,
            confirmed_at=now(),
            payload_digest=token,
            selection={"lines": lines, "expires": expires, "token_version": token_version},
        )
        await store.audit("confirmed", order, row)
        return row
    return {
        "order_id": record["id"],
        "account_ref": account["account_ref"],
        "purchase_order_id": po["id"],
        "lines": lines,
        "currency": po["currency_code"],
        "total": str(po["total"]),
        "preview": token,
        "expires_at": expires,
    }
