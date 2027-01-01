"""Durable per-company supplier worker. Only READY may cross the send boundary."""

from __future__ import annotations

import argparse
import asyncio
import hmac
import logging
import time
from datetime import timedelta
from uuid import UUID

from app.core.models.platform import app_user, tenant
from app.core.repositories.auth import AuthRepository
from app.core.security.errors import ForbiddenScope, SecurityError
from app.db.session import get_sessionmaker
from app.modules.procurement.jlcpcb import SupplierError
from app.modules.procurement.supplier_catalog import adapter, parts
from app.modules.procurement.supplier_orders import authorize_buyer, review_token, validate_order
from app.modules.procurement.supplier_store import Factory, Row, SupplierStore, now, order, transaction

log = logging.getLogger(__name__)


async def _active(store: SupplierStore, record: Row) -> None:
    actor = record["confirmed_by"]
    authorize_buyer(store.tenant, actor)
    user = await store.require(app_user, actor)
    company = await store.require(tenant, store.tenant)
    if (
        user["status"] != "ACTIVE"
        or user["membership_status"] != "ACTIVE"
        or company["status"] != "ACTIVE"
        or user["token_version"] != record["selection"]["token_version"]
    ):
        raise ForbiddenScope("Buyer permission changed")
    # Role removal and grant expiry need not change the session token version.
    scopes = await AuthRepository(store.db).effective_scopes(store.tenant, actor)
    if "procurement.po.approve" not in scopes:
        raise ForbiddenScope("Buyer no longer has purchase approval permission")
    if record["selection"]["expires"] <= time.time():
        raise ForbiddenScope("Supplier review expired", code="REVIEW_EXPIRED")


async def _next(tenant_id: str, factory: Factory) -> tuple[Row, Row] | None:
    async with transaction(tenant_id, factory) as store:
        stale = store.query(order).where(order.c.status == "SENDING", order.c.updated_at < now() - timedelta(minutes=5))
        for row in (await store.db.execute(stale.limit(25).with_for_update(skip_locked=True))).mappings():
            await store.change(order, dict(row), status="UNKNOWN", outcome={"error": "DISPATCH_INTERRUPTED"})
        query = store.query(order).where(order.c.status == "READY").order_by(order.c.confirmed_at).limit(1)
        pending = (await store.db.execute(query)).mappings().first()
        if not pending:
            return None
        record = dict(pending)
        try:
            await _active(store, record)
            account = await store.enabled(record["connection_id"])
        except SecurityError as exc:
            await store.change(order, record, status="REJECTED", outcome={"error": exc.code})
            return None
        return record, account


async def _dispatch(tenant_id: str, factory: Factory, record: Row, account: Row) -> None:
    lines = record["selection"]["lines"]
    try:
        provider = adapter(account)
        fresh = await parts(account, [line["code"] for line in lines])
        payload = provider.prepare_order(lines)
        async with transaction(tenant_id, factory) as store:
            # The durable transition is the point of no return. Losing contenders make no call.
            await store.check_version(account)
            current = await store.require(order, record["id"], lock=True)
            if current["status"] != "READY" or current["version"] != record["version"]:
                return
            await _active(store, current)
            po = await validate_order(store, account, current, fresh, lock=True)
            token = review_token(
                account, current, po, current["confirmed_by"], current["selection"]["expires"], payload
            )
            if not hmac.compare_digest(token, current["payload_digest"]):
                raise ForbiddenScope("Order changed", code="STALE_REVIEW")
            claimed = await store.change(order, current, status="SENDING")
    except SecurityError as exc:
        # Still before the send. Do not automatically authorize a replacement.
        async with transaction(tenant_id, factory) as store:
            current = await store.require(order, record["id"], lock=True)
            if current["status"] == "READY" and current["version"] == record["version"]:
                await store.change(order, current, status="REJECTED", outcome={"error": exc.code})
        return

    try:
        result = await provider.submit(payload)
        status = "ACKNOWLEDGED"
    except SupplierError as exc:
        # A dropped response, malformed acknowledgment or ambiguous provider error
        # cannot establish non-acceptance. Even another worker may never resend it.
        result = {"error": exc.code}
        status = "UNKNOWN"
    async with transaction(tenant_id, factory) as store:
        await store.change(order, claimed, status=status, batch_number=result.get("batch_number"), outcome=result)
    log.log(
        logging.INFO if status == "ACKNOWLEDGED" else logging.ERROR,
        "supplier.dispatch tenant=%s order=%s status=%s",
        tenant_id,
        record["id"],
        status,
    )


async def run_once(tenant_id: str, factory: Factory) -> None:
    from app.modules.procurement.supplier_sync import sync_once

    pending = await _next(tenant_id, factory)
    if pending:
        await _dispatch(tenant_id, factory, *pending)
    await sync_once(tenant_id, factory)


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tenant", type=UUID, required=True)
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    factory = get_sessionmaker()
    while True:
        try:
            await run_once(str(args.tenant), factory)
        except Exception as exc:
            # DB drivers and HTTP exceptions can include private values.
            log.error("supplier.tick tenant=%s error=%s", args.tenant, type(exc).__name__)
            if args.once:
                raise SystemExit(1) from None
        if args.once:
            return
        await asyncio.sleep(10)


if __name__ == "__main__":
    asyncio.run(main())
