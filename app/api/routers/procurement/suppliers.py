"""Supplier operations use user sessions. Delegated SCM keys never authorize a purchase."""

from __future__ import annotations

from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request

from app.api.deps import DbDep, PrincipalDep, require_scope
from app.api.routers.procurement.access import require_session
from app.modules.item_master.service import ItemMasterService
from app.modules.item_master.tracking import ASSEMBLY_TYPES
from app.modules.manufacturing.service import ManufacturingService
from app.modules.procurement import supplier_catalog as catalog
from app.modules.procurement import supplier_models as m
from app.modules.procurement import supplier_orders as orders
from app.modules.procurement import supplier_receiving as receiving
from app.modules.procurement.supplier_store import Row, SupplierStore, connection, order, sync

PREFIX = "/supplier-integrations"
VENDOR_READ = "procurement.vendor.read"
VENDOR_WRITE = "procurement.vendor.write"
PO_READ = "procurement.po.read"
PO_WRITE = "procurement.po.write"
PO_APPROVE = "procurement.po.approve"


def _store(db: DbDep, principal: PrincipalDep) -> SupplierStore:
    return SupplierStore(db, principal.tenant_id, principal.app_user_id)


async def _authorized_import(body: m.SupplierApply, principal: PrincipalDep) -> m.SupplierApply:
    # A dependency runs before the route-level idempotency wrapper, including on replay.
    if any(line.new_item_number for line in body.lines):
        await require_scope("items.create")(principal)
    if any(line.item_type_code in ASSEMBLY_TYPES for line in body.lines):
        await require_scope("manufacturing.write")(principal)
    return body


async def _create_item(store: SupplierStore, line: m.SupplierMatch, part: Row) -> tuple[UUID, UUID | None]:
    assembly = line.item_type_code in ASSEMBLY_TYPES
    created = await ItemMasterService(store.db, store.tenant, app_user_id=store.actor).create_item(
        {
            "item_number": line.new_item_number,
            "display_name": (part["name"] or part["code"])[:150],
            "item_type_code": line.item_type_code,
            "item_category_id": line.item_category_id,
            "actor_id": store.actor,
            "inventory": {"assembly_tracking_mode": line.tracking_mode} if assembly else {},
            "purchasing": {},
        }
    )
    item_id = UUID(str(created["id"]))
    if not assembly:
        return item_id, None
    outsourced = line.item_type_code == "OUTSOURCED"
    definition = await ManufacturingService(store.db, store.tenant, actor_id=store.actor).create_assembly_item(
        {"item_id": item_id, "assembly_type": "OUTSOURCED" if outsourced else "STANDARD", "is_outsourced": outsourced}
    )
    return item_id, UUID(str(definition["id"]))


def register(router: APIRouter, scopes: dict[tuple[str, str], str]) -> None:
    def endpoint(method: str, path: str, model: Any, scope: str, status: int = 200, *, additional: str | None = None):
        scopes[(method, "/api/v1" + PREFIX + path)] = scope
        return router.api_route(
            PREFIX + path,
            methods=[method],
            status_code=status,
            response_model=model,
            openapi_extra={"x-required-scopes": [scope, additional]} if additional else None,
            dependencies=[
                Depends(require_session),
                Depends(require_scope(scope, related=(additional,) if additional else ())),
            ],
        )

    @endpoint("POST", "/connections", m.SupplierConnection, VENDOR_WRITE, 201)
    async def connect_supplier(db: DbDep, principal: PrincipalDep, body: m.SupplierConnect):
        return await catalog.connect(_store(db, principal), body)

    @endpoint("GET", "/connections", list[m.SupplierConnection], VENDOR_READ)
    async def supplier_connections(db: DbDep, principal: PrincipalDep):
        store = _store(db, principal)
        return (await db.execute(store.query(connection).order_by(connection.c.account_ref))).mappings().all()

    @endpoint("POST", "/connections/{connection_id}/test", m.SupplierConnection, VENDOR_WRITE)
    async def test_supplier_connection(db: DbDep, principal: PrincipalDep, connection_id: UUID, body: m.SupplierProbe):
        return await catalog.probe(_store(db, principal), connection_id, body.code)

    @endpoint("PATCH", "/connections/{connection_id}", m.SupplierConnection, VENDOR_WRITE)
    async def update_supplier_connection(
        db: DbDep, principal: PrincipalDep, connection_id: UUID, body: m.SupplierPatch
    ):
        return await catalog.configure(_store(db, principal), connection_id, body)

    @endpoint("GET", "/connections/{connection_id}/parts/{code}", m.SupplierPart, VENDOR_READ)
    async def supplier_part(db: DbDep, principal: PrincipalDep, connection_id: UUID, code: m.Code):
        row = await _store(db, principal).enabled(connection_id)
        return (await catalog.parts(row, [code]))[0]

    @endpoint("GET", "/connections/{connection_id}/balances", m.SupplierBalances, VENDOR_READ)
    async def supplier_balances(
        db: DbDep,
        principal: PrincipalDep,
        connection_id: UUID,
        page: Annotated[int, Query(ge=1)] = 1,
        page_size: Annotated[int, Query(ge=1, le=100)] = 100,
    ):
        row = await _store(db, principal).enabled(connection_id)
        return await catalog.adapter(row).balances(page, page_size)

    @endpoint("POST", "/connections/{connection_id}/imports/preview", m.SupplierPreview, VENDOR_WRITE)
    async def preview_supplier_import(db: DbDep, principal: PrincipalDep, connection_id: UUID, body: m.SupplierImports):
        view = await catalog.match(_store(db, principal), connection_id, body)
        if not principal.permissions().has("items.create"):
            view["allowed_choices"] = ["LINK"]
        elif not principal.permissions().has("manufacturing.write"):
            view["allowed_choices"] = [choice for choice in view["allowed_choices"] if choice not in ASSEMBLY_TYPES]
        return view

    @endpoint("POST", "/connections/{connection_id}/imports/apply", m.SupplierImported, VENDOR_WRITE)
    async def apply_supplier_import(
        db: DbDep,
        principal: PrincipalDep,
        connection_id: UUID,
        body: Annotated[m.SupplierApply, Depends(_authorized_import)],
    ):
        async with db.begin_nested():
            return await catalog.match(_store(db, principal), connection_id, body, create_item=_create_item)

    @endpoint("GET", "/connections/{connection_id}/offers", m.SupplierOffers, VENDOR_READ)
    async def supplier_offers(
        db: DbDep,
        principal: PrincipalDep,
        connection_id: UUID,
        cursor: UUID | None = None,
        limit: Annotated[int, Query(ge=1, le=100)] = 50,
    ):
        return await catalog.offers(_store(db, principal), connection_id, cursor, limit)

    @endpoint("POST", "/connections/{connection_id}/po-drafts", m.SupplierOrder, PO_WRITE, 201)
    async def draft_supplier_order(db: DbDep, principal: PrincipalDep, connection_id: UUID, body: m.SupplierDraft):
        return await orders.draft(_store(db, principal), connection_id, body)

    @endpoint("POST", "/orders/preview", m.SupplierQuote, PO_READ)
    async def preview_supplier_order(db: DbDep, principal: PrincipalDep, body: m.SupplierOrderReview):
        return await orders.review(_store(db, principal), body, principal.token_version)

    @endpoint("POST", "/orders/confirm", m.SupplierOrder, PO_APPROVE)
    async def confirm_supplier_order(db: DbDep, principal: PrincipalDep, body: m.SupplierConfirm):
        return await orders.review(_store(db, principal), body, principal.token_version)

    @endpoint("GET", "/orders/{order_id}", m.SupplierOrder, PO_READ)
    async def get_supplier_order(db: DbDep, principal: PrincipalDep, order_id: UUID):
        return await _store(db, principal).require(order, order_id)

    @endpoint("GET", "/orders/{order_id}/fulfillment", m.SupplierFulfillment, PO_READ)
    async def get_supplier_fulfillment(db: DbDep, principal: PrincipalDep, order_id: UUID):
        return {"order": await _store(db, principal).require(order, order_id)}

    @endpoint("POST", "/connections/{connection_id}/syncs", m.SupplierSync, VENDOR_WRITE, 202)
    async def start_supplier_sync(db: DbDep, principal: PrincipalDep, connection_id: UUID, body: m.SupplierSyncRequest):
        from app.modules.procurement.supplier_sync import queue_sync

        return await queue_sync(_store(db, principal), connection_id, body.operation)

    @endpoint("GET", "/syncs/{sync_id}", m.SupplierSync, VENDOR_READ)
    async def get_supplier_sync(db: DbDep, principal: PrincipalDep, sync_id: UUID):
        return await _store(db, principal).require(sync, sync_id)

    @endpoint(
        "GET",
        "/purchase-orders/{po_id}/fulfillment",
        receiving.Fulfillment,
        PO_READ,
        additional="procurement.receipt.read",
    )
    async def get_supplier_receiving(db: DbDep, principal: PrincipalDep, po_id: UUID):
        return await receiving.fulfillment(db, principal.tenant_id, str(po_id))

    @endpoint("POST", "/purchase-orders/{po_id}/packages", receiving.Package, "wms.receive", 201, additional=PO_READ)
    async def prepare_supplier_package(
        db: DbDep, principal: PrincipalDep, po_id: UUID, body: receiving.InboundPlan, request: Request
    ):
        return await receiving.prepare_inbound(
            db, principal.tenant_id, str(po_id), body, principal.app_user_id, request.headers["Idempotency-Key"]
        )
