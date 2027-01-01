"""Inbound supplier data stays separate from item identity and inventory."""

from __future__ import annotations

import hashlib
import json
from datetime import timedelta
from uuid import UUID

from sqlalchemy.exc import IntegrityError

from app.modules.item_master import tables as items
from app.modules.item_master.service import ItemMasterService
from app.modules.procurement import supplier_models as dto
from app.modules.procurement import tables as t
from app.modules.procurement.errors import DuplicateDocument, InvalidStateTransition, ValidationFailed
from app.modules.procurement.jlcpcb import JLCPCB, SupplierError
from app.modules.procurement.supplier_store import Row, SupplierStore, connection, now, offer


def digest(*values: object) -> str:
    return hashlib.sha256(json.dumps(values, sort_keys=True, default=str, separators=(",", ":")).encode()).hexdigest()


def adapter(account: Row) -> JLCPCB:
    return JLCPCB(account["account_ref"], account["credential_ref"], str(account["tenant_id"]))


async def parts(account: Row, codes: list[str]) -> list[Row]:
    if len(codes) != len(set(codes)):
        raise ValidationFailed("Choose each supplier listing only once")
    rows = await adapter(account).parts(codes)
    if [r["code"] for r in rows] != codes:
        raise SupplierError("SUPPLIER_UNCONFIRMED")
    return rows


async def connect(store: SupplierStore, data: dto.SupplierConnect) -> Row:
    await store.procurement._require_enabled()
    vendor = await store.require(t.vendor, data.vendor_id)
    if vendor["is_inactive"]:
        raise InvalidStateTransition("Vendor is inactive")
    try:
        row = await store.add(connection, provider="JLCPCB", **data.model_dump())
    except IntegrityError as exc:
        raise DuplicateDocument("This supplier account is already bound") from exc
    await store.audit("connected", connection, row)
    return row


async def probe(store: SupplierStore, ident: UUID, code: str) -> Row:
    await store.procurement._require_enabled()
    account = await store.require(connection, ident)
    await parts(account, [code])
    row = await store.change(connection, account, tested_at=now())
    await store.audit("tested", connection, row)
    return row


async def configure(store: SupplierStore, ident: UUID, data: dto.SupplierPatch) -> Row:
    row = await store.require(connection, ident, lock=True)
    if row["version"] != data.version:
        raise InvalidStateTransition("Supplier account changed", code="STALE_VERSION")
    values = data.model_dump(exclude_unset=True, exclude={"version"})
    if not values or any(v is None and k != "sync_minutes" for k, v in values.items()):
        raise ValidationFailed("Provide nonempty settings")
    if data.credential_ref:
        if len(values) != 1:
            raise ValidationFailed("Rotate and test credentials before activation")
        values.update(status="INACTIVE", tested_at=None, allow_orders=False, next_sync_at=None)
    elif values.get("status", row["status"]) == "ENABLED":
        await store.procurement._require_enabled()
        if not row["tested_at"]:
            raise InvalidStateTransition("Test this credential before activation")
        minutes = values.get("sync_minutes", row["sync_minutes"])
        values["next_sync_at"] = now() + timedelta(minutes=minutes) if minutes else None
    else:
        if data.allow_orders:
            raise InvalidStateTransition("Activate before enabling orders")
        values.update(allow_orders=False, next_sync_at=None)
    changed = await store.change(connection, row, **values)
    await store.audit("configured", connection, changed)
    return changed


async def each_item(store: SupplierStore, item_id: UUID) -> Row:
    item = await store.require(items.item, item_id)
    if not item["is_active"]:
        raise ValidationFailed("Inactive catalog item")
    if item["base_uom_id"]:
        unit = await store.require(items.uom, item["base_uom_id"])
        if not unit["is_active"] or unit["code"].upper() not in {"EA", "EACH", "PCS", "PC"}:
            raise ValidationFailed("Supplier imports require individual pieces")
    return item


async def match(store: SupplierStore, ident: UUID, data: dto.SupplierImports, *, apply: bool = False) -> Row:
    account = await store.enabled(ident)
    snapshots = await parts(account, [line.code for line in data.lines])
    if apply:
        await store.check_version(account)
    matches = []
    for line in data.lines:
        prior = await store.lookup(offer, connection_id=ident, code=line.code)
        if line.item_id:
            item = await each_item(store, line.item_id)
            link = await store.lookup(t.item_vendor, vendor_id=account["vendor_id"], item_id=line.item_id)
            if prior and (not link or prior["item_vendor_id"] != link["id"]):
                raise InvalidStateTransition("A different item owns this listing")
            if link and link["is_inactive"]:
                raise InvalidStateTransition("Item-vendor link is inactive")
            matches.append((item["version"], link, prior))
        else:
            if prior or await store.lookup(items.item, item_number=line.new_item_number):
                raise DuplicateDocument("Part or item number already linked")
            matches.append((None, None, None))
    token = digest(store.tenant, store.actor, ident, account["version"], data.lines, snapshots, matches)
    if not apply:
        return {"preview": token, "parts": snapshots}
    if not isinstance(data, dto.SupplierApply) or token != data.preview:
        raise InvalidStateTransition("Preview changed. Review the current mapping.", code="STALE_PREVIEW")
    saved = []
    for line, part, (_, link, prior) in zip(data.lines, snapshots, matches, strict=True):
        item_id = line.item_id
        if not item_id:
            created = await ItemMasterService(store.db, store.tenant, app_user_id=store.actor).create_item(
                {
                    "item_number": line.new_item_number,
                    "display_name": (part["name"] or part["code"])[:150],
                    "item_type_code": "INVENTORY",
                    "inventory": {},
                    "purchasing": {},
                }
            )
            item_id = UUID(str(created["id"]))
        if not link:
            link = await store.lookup(t.item_vendor, vendor_id=account["vendor_id"], item_id=item_id)
        if not link:
            link = await store.procurement.associate_item_vendor(
                {
                    "item_id": item_id,
                    "vendor_id": account["vendor_id"],
                    "vendor_item_code": line.code,
                    "currency_code": part["currency"],
                },
                actor_id=str(store.actor),
            )
        if prior:
            row = await store.change(offer, prior, snapshot=part, observed_at=now())
        else:
            row = await store.add(
                offer,
                connection_id=ident,
                code=line.code,
                item_vendor_id=UUID(str(link["id"])),
                snapshot=part,
                observed_at=now(),
            )
        await store.audit("linked", offer, row)
        saved.append(row)
    return {"offers": saved}


async def offers(store: SupplierStore, ident: UUID, cursor: UUID | None, limit: int) -> Row:
    await store.require(connection, ident)
    query = store.query(offer).where(offer.c.connection_id == ident)
    if cursor:
        query = query.where(offer.c.id > cursor)
    rows = (await store.db.execute(query.order_by(offer.c.id).limit(limit + 1))).mappings().all()
    return {"offers": rows[:limit], "next_cursor": rows[limit - 1]["id"] if len(rows) > limit else None}


IDENTITY_FIELDS = ("model", "package", "brand", "pack_qty")
