"""Tenant-scoped, resumable reads of supplier-owned observations."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from uuid import UUID

from sqlalchemy import select, update

from app.core.models.platform import tenant
from app.modules.procurement import supplier_catalog as catalog
from app.modules.procurement import tables as t
from app.modules.procurement.errors import InvalidStateTransition, ProcurementError, ValidationFailed
from app.modules.procurement.jlcpcb import SupplierError
from app.modules.procurement.supplier_store import (
    Factory,
    Row,
    SupplierStore,
    connection,
    now,
    offer,
    order,
    sync,
    transaction,
)

_STAGES = ("OFFERS", "BALANCES", "ORDERS")
_FINAL_PO_STATES = ("CANCELLED", "CLOSED", "VOID")
_PAGE_SIZE = 100
_PAGES_PER_POLL = 8
_LEASE = timedelta(minutes=2)


async def _active(store: SupplierStore) -> bool:
    return await store.db.scalar(select(tenant.c.status).where(tenant.c.id == store.tenant)) == "ACTIVE"


async def _enqueue(store: SupplierStore, account: Row, operation: str) -> Row:
    # Caller holds the connection lock. Both scheduler and manual requests coalesce here.
    query = store.query(sync).where(
        sync.c.connection_id == account["id"],
        sync.c.operation == operation,
        sync.c.status.in_(("PENDING", "RUNNING")),
    )
    existing = (await store.db.execute(query.order_by(sync.c.created_at).limit(1))).mappings().first()
    if existing:
        return dict(existing)
    return await store.add(
        sync, connection_id=account["id"], operation=operation, details={"account_version": account["version"]}
    )


async def queue_sync(store: SupplierStore, ident: UUID, operation: str) -> Row:
    if operation not in (*_STAGES, "ALL"):
        raise ValidationFailed("Unsupported sync operation")
    if not await _active(store):
        raise InvalidStateTransition("Company is inactive")
    account = await store.enabled(ident, lock=True)
    job = await _enqueue(store, account, operation)
    await store.audit("sync_requested", sync, job)
    return job


async def _schedule(store: SupplierStore) -> None:
    query = (
        store.query(connection)
        .join(t.vendor, t.vendor.c.id == connection.c.vendor_id)
        .where(
            t.vendor.c.tenant_id == store.tenant,
            t.vendor.c.is_inactive.is_(False),
            connection.c.status == "ENABLED",
            connection.c.sync_minutes.is_not(None),
            connection.c.next_sync_at <= now(),
        )
        .order_by(connection.c.next_sync_at)
        .limit(1)
        .with_for_update(of=connection, skip_locked=True)
    )
    due = (await store.db.execute(query)).mappings().first()
    if not due:
        return
    await _enqueue(store, dict(due), "ALL")
    # A schedule tick must not invalidate the buyer's account configuration version.
    await store.db.execute(
        update(connection)
        .where(connection.c.tenant_id == store.tenant, connection.c.id == due["id"])
        .values(next_sync_at=now() + timedelta(minutes=due["sync_minutes"]))
    )


async def _claim(store: SupplierStore) -> Row | None:
    if not await _active(store):
        return None
    if await store.procurement._flag("procurement.p2p.enabled"):
        await _schedule(store)
    # Claim one connection at a time. Each committed checkpoint renews its lease.
    active = sync.alias()
    busy = (
        select(active.c.id)
        .where(
            active.c.tenant_id == store.tenant,
            active.c.connection_id == sync.c.connection_id,
            active.c.status == "RUNNING",
            active.c.updated_at > now() - _LEASE,
        )
        .exists()
    )
    query = (
        store.query(sync)
        .join(connection, connection.c.id == sync.c.connection_id)
        .where(connection.c.tenant_id == store.tenant, sync.c.status.in_(("PENDING", "RUNNING")), ~busy)
        .order_by(sync.c.created_at, sync.c.id)
        .limit(1)
        .with_for_update(skip_locked=True)
    )
    candidate = (await store.db.execute(query)).mappings().first()
    if not candidate:
        return None
    return await store.change(sync, dict(candidate), status="RUNNING")


def _linked(store: SupplierStore, account: Row):
    return (
        store.query(offer)
        .join(t.item_vendor, t.item_vendor.c.id == offer.c.item_vendor_id)
        .where(
            offer.c.connection_id == account["id"],
            t.item_vendor.c.vendor_id == account["vendor_id"],
            t.item_vendor.c.tenant_id == store.tenant,
            t.item_vendor.c.is_inactive.is_(False),
        )
    )


async def _targets(store: SupplierStore, account: Row, stage: str, details: Row) -> list[Row]:
    if stage == "BALANCES":
        return []
    if stage == "OFFERS":
        query = _linked(store, account)
        table, size = offer, _PAGE_SIZE
    elif stage == "ORDERS":
        po = t.purchase_order
        query = (
            store.query(order)
            .join(po, po.c.id == order.c.purchase_order_id)
            .where(
                po.c.tenant_id == store.tenant,
                po.c.status.not_in(_FINAL_PO_STATES),
                order.c.connection_id == account["id"],
                order.c.status.in_(("ACKNOWLEDGED", "PARTIAL")),
                order.c.batch_number.is_not(None),
            )
        )
        table, size = order, 1
    else:
        raise ValidationFailed("Unsupported sync operation")
    if "after" in details:
        query = query.where(table.c.id > UUID(details["after"]))
    result = (await store.db.execute(query.order_by(table.c.id).limit(size + 1))).mappings().all()
    if len(result) > size:
        details["after"] = str(result[size - 1]["id"])
    else:
        details.pop("after", None)
    return [dict(row) for row in result[:size]]


async def _read(account: Row, stage: str, targets: list[Row], details: Row) -> list[Row]:
    if stage == "BALANCES":
        page = details.pop("page", 1)
        result = await catalog.adapter(account).balances(page, _PAGE_SIZE)
        if result["next_page"] is not None:
            details["page"] = result["next_page"]
        return result["items"]
    if not targets:
        return []
    if stage == "OFFERS":
        return await catalog.parts(account, [part["code"] for part in targets])
    return [await catalog.adapter(account).order(targets[0]["batch_number"])]


def _reconcile(intent: Row, result: Row) -> Row:
    status, lines = result["status"], result["lines"]
    previous = intent["outcome"].get("status")
    if result["batch_number"] != intent["batch_number"] or status == "UNKNOWN":
        raise SupplierError("SUPPLIER_UNCONFIRMED")
    if previous in ("COMPLETED", "CANCELLED") and status != previous:
        raise SupplierError("SUPPLIER_CONFLICT")
    expected = {line["code"]: line for line in intent["selection"]["lines"]}
    remaining = {code: int(line["quantity"]) for code, line in expected.items()}
    cancelled = status == "CANCELLED"
    mismatch = False
    for line in lines:
        code = line["code"]
        if line["order_status"] in ("CANCELED", "DELETED") or line["status"] == "CANCELED":
            cancelled = True
        if (
            code not in expected
            or line["quantity"] is None
            or line["unit_price"] is None
            or line["status"] == "UNKNOWN"
            or line["order_status"] == "UNKNOWN"
            or Decimal(line["unit_price"]) != Decimal(expected[code]["unit_price"])
        ):
            mismatch = True
            continue
        remaining[code] -= int(line["quantity"])
    outcome = {"status": status, "lines": lines}
    if cancelled or mismatch or any(remaining.values()):
        outcome["error"] = "SUPPLIER_CANCELLED" if cancelled else "SUPPLIER_ORDER_MISMATCH"
        return {"status": "PARTIAL", "outcome": outcome}
    return {"status": "ACKNOWLEDGED", "outcome": outcome}


async def _apply(store: SupplierStore, account: Row, stage: str, targets: list[Row], result: list[Row]) -> int:
    if stage == "BALANCES":
        balances = {row["code"]: row for row in result}
        query = _linked(store, account).where(offer.c.code.in_(balances))
        rows = (await store.db.execute(query)).mappings().all()
        for linked in rows:
            await store.change(offer, dict(linked), private_balance=balances[linked["code"]], balance_at=now())
        return len(rows)
    for row, observed in zip(targets, result, strict=True):
        if stage == "OFFERS":
            if any(row["snapshot"].get(field) != observed.get(field) for field in catalog.IDENTITY_FIELDS):
                raise SupplierError("SUPPLIER_IDENTITY_CHANGED")
            await store.change(offer, row, snapshot=observed, observed_at=now())
        else:
            # Serialize the single batch result with manual closure. A lookup that was
            # already in flight must not revise the evidence after the PO closes.
            po = await store.require(t.purchase_order, row["purchase_order_id"], lock=True)
            if po["status"] in _FINAL_PO_STATES:
                return 0
            await store.change(order, row, **_reconcile(row, observed))
    return len(targets)


async def sync_once(tenant_id: str, factory: Factory) -> bool:
    """Process a bounded slice of one job. Checkpoint data and cursor atomically."""
    async with transaction(tenant_id, factory) as store:
        job = await _claim(store)
    if not job:
        return False
    stages = _STAGES if job["operation"] == "ALL" else (job["operation"],)
    try:
        for index in range(_PAGES_PER_POLL):
            details = dict(job["details"])
            stage = details.pop("stage", stages[0])
            async with transaction(tenant_id, factory) as store:
                account = await store.enabled(job["connection_id"])
                version = details.setdefault("account_version", account["version"])
                if not await _active(store) or account["version"] != version:
                    raise InvalidStateTransition("Supplier account changed")
                targets = await _targets(store, account, stage, details)

            result = await _read(account, stage, targets, details)

            async with transaction(tenant_id, factory) as store:
                await store.check_version(account)
                if not await _active(store):
                    raise InvalidStateTransition("Company is inactive")
                count = await _apply(store, account, stage, targets, result)
                details[stage.lower()] = details.get(stage.lower(), 0) + count
                if "page" in details or "after" in details:
                    details["stage"] = stage
                elif stage != stages[-1]:
                    details["stage"] = stages[stages.index(stage) + 1]
                else:
                    await store.change(sync, job, status="SUCCEEDED", completed_at=now(), details=details)
                    return True
                state = "PENDING" if index + 1 == _PAGES_PER_POLL else "RUNNING"
                updated = await store.change(sync, job, status=state, details=details)
            job = updated
    except (SupplierError, ProcurementError) as exc:
        # A recovered worker owns a newer version. Never fail or overwrite its checkpoint.
        async with transaction(tenant_id, factory) as store:
            current = await store.require(sync, job["id"], lock=True)
            if current["version"] == job["version"]:
                await store.change(
                    sync,
                    job,
                    status="FAILED",
                    completed_at=now(),
                    details={**job["details"], "stage": stage, "error": exc.code},
                )
    return True
