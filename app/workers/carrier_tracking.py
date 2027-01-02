"""Poll approved physical inbound packages for one company. No purchasing or warehouse writes."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
import time
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from datetime import timedelta
from uuid import UUID

import httpx
from sqlalchemy import and_, func, null, or_, select, text, update

from app.core.models.platform import tenant
from app.db.session import get_sessionmaker
from app.modules.procurement import tables as t
from app.modules.procurement.carrier_fedex_dhl import dhl, fedex
from app.modules.procurement.carrier_http import CarrierHTTP, Snapshot, TrackingError
from app.modules.procurement.carrier_observations import RETENTION, TERMINAL, normalized, tracking_key
from app.modules.procurement.carrier_usps_ups import ups, usps
from app.modules.procurement.errors import DomainDisabled as ProcurementDisabled
from app.modules.procurement.service import ProcurementService
from app.modules.procurement.supplier_store import Factory, Row, SupplierStore, now, transaction
from app.modules.wms.errors import DomainDisabled as WarehouseDisabled
from app.modules.wms.service import WmsService
from app.modules.wms.tables import inbound_shipment as shipment

log = logging.getLogger(__name__)
tracking = t.carrier_tracking
LOOKUPS = {"USPS": usps, "UPS": ups, "FEDEX": fedex, "DHL": dhl}


@dataclass(frozen=True)
class Profile:
    credentials: dict[str, str] = field(repr=False)
    poll_minutes: int
    spacing: int


def _profile(company: str, carrier: str) -> Profile | None:
    if carrier not in LOOKUPS:
        return None
    try:
        config = json.loads(os.environ["SCM_CARRIER_CREDENTIALS"])[company][carrier]
        if not isinstance(config, dict) or config.get("enabled") is not True:
            return None
        fields = ("api_key",) if carrier == "DHL" else ("client_id", "client_secret")
        creds = {key: config[key] for key in fields}
        if not all(isinstance(v, str) and v.strip() and v.isascii() and v.isprintable() for v in creds.values()):
            return None
        minutes = config.get("poll_minutes", 60)
        spacing = config.get("request_interval_seconds", 360 if carrier == "DHL" else 30)
        if type(minutes) is int and 15 <= minutes <= 1440 and type(spacing) is int and 10 <= spacing <= 86400:
            return Profile(creds, minutes, spacing)
    except (KeyError, TypeError, ValueError, RecursionError):
        pass
    log.warning("invalid carrier configuration tenant=%s carrier=%s", company, carrier)
    return None


async def _active(store: SupplierStore) -> bool:
    if await store.db.scalar(select(tenant.c.status).where(tenant.c.id == store.tenant)) != "ACTIVE":
        return False
    try:
        await store.procurement._require_enabled()
        await WmsService(store.db, store.tenant)._require_enabled()
    except (ProcurementDisabled, WarehouseDisabled):
        return False
    return True


def _packages(store: SupplierStore, carrier: str):
    po = t.purchase_order
    return (
        store.query(shipment)
        .join(po, and_(po.c.tenant_id == shipment.c.tenant_id, po.c.id == shipment.c.purchase_order_id))
        .where(
            shipment.c.shipment_number.startswith(ProcurementService.SUPPLIER_PACKAGE_PREFIX),
            shipment.c.status.in_(("DRAFT", "IN_TRANSIT")),
            po.c.status.in_(("APPROVED", "PENDING_RECEIPT", "PARTIALLY_RECEIVED")),
            func.upper(func.trim(shipment.c.carrier_code)) == carrier,
            shipment.c.tracking_number.is_not(None),
        )
    )


async def _claim(store: SupplierStore, carrier: str, profile: Profile) -> tuple[Row, str] | None:
    if not await _active(store):
        return None
    # Serialize the per-company carrier budget only for this brief DB transaction.
    lock = text("SELECT pg_try_advisory_xact_lock(hashtextextended(:key,0))")
    if not await store.db.scalar(lock, {"key": f"carrier:{store.tenant}:{carrier}"}):
        return None
    link = and_(tracking.c.tenant_id == shipment.c.tenant_id, tracking.c.inbound_shipment_id == shipment.c.id)
    clock = now()
    recent = (
        store.query(tracking)
        .join(shipment, link)
        .where(
            func.upper(func.trim(shipment.c.carrier_code)) == carrier,
            or_(
                tracking.c.last_attempt_at > clock - timedelta(seconds=profile.spacing),
                and_(tracking.c.error_code.in_(("RATE_LIMITED", "UNAUTHORIZED")), tracking.c.next_poll_at > clock),
            ),
        )
        .limit(1)
    )
    if (await store.db.execute(recent)).first():
        return None
    # Match tracking_key() for immutable labels, including terminal rows with no
    # next poll. A different label is a new parcel even after the old one expired.
    label = (
        func.upper(func.trim(shipment.c.carrier_code))
        .concat(":")
        .concat(func.upper(func.trim(shipment.c.tracking_number)))
    )
    current_key = func.encode(func.sha256(func.convert_to(label, text("'UTF8'"))), "hex")
    query = (
        _packages(store, carrier)
        .outerjoin(tracking, link)
        .where(or_(tracking.c.id.is_(None), tracking.c.next_poll_at <= clock, tracking.c.tracking_key != current_key))
        .order_by(func.coalesce(tracking.c.next_poll_at, shipment.c.created_at), shipment.c.id)
        .with_for_update(of=shipment, skip_locked=True)
        .limit(1)
    )
    row = (await store.db.execute(query)).mappings().first()
    if not row:
        return None
    number = row["tracking_number"].strip().upper()
    key = tracking_key(carrier, number)
    lease = {"last_attempt_at": clock, "next_poll_at": clock + timedelta(minutes=2)}
    prior = await store.lookup(tracking, lock=True, inbound_shipment_id=row["id"])
    if prior:
        if prior["tracking_key"] != key:
            # A replaced label starts with no observations or retry state from the old one.
            claim = await store.change(
                tracking,
                prior,
                tracking_key=key,
                snapshot=null(),
                observed_at=None,
                error_code=None,
                failure_count=0,
                **lease,
            )
        else:
            claim = await store.change(tracking, prior, **lease)
    else:
        claim = await store.add(tracking, inbound_shipment_id=row["id"], tracking_key=key, **lease)
    return claim, number


async def _finish(
    store: SupplierStore, carrier: str, profile: Profile, claim: Row, result: Snapshot | TrackingError
) -> None:
    if not await _active(store) or _profile(str(store.tenant), carrier) != profile:
        return
    query = _packages(store, carrier).where(shipment.c.id == claim["inbound_shipment_id"]).with_for_update(of=shipment)
    package = (await store.db.execute(query)).mappings().first()
    if not package or tracking_key(carrier, package["tracking_number"]) != claim["tracking_key"]:
        return
    current = await store.require(tracking, claim["id"], lock=True)
    if current["version"] != claim["version"]:
        return
    stamp = now()
    if isinstance(result, Snapshot):
        fresh = normalized(result, current["snapshot"] or {}, stamp)
        if fresh:
            due = None if result.status in TERMINAL else stamp + timedelta(minutes=profile.poll_minutes)
            await store.change(
                tracking, current, snapshot=fresh, observed_at=stamp, error_code=None, failure_count=0, next_poll_at=due
            )
            return
        result = TrackingError("STALE_RESPONSE")
    failures = current["failure_count"] + 1
    delay = max(profile.poll_minutes * 60, min(21600, 900 * 2 ** min(failures - 1, 5)), result.retry_after)
    changes: Row = {
        "error_code": result.code,
        "failure_count": failures,
        "next_poll_at": stamp + timedelta(seconds=delay),
    }
    await store.change(tracking, current, **changes)
    log.warning(
        "carrier lookup tenant=%s carrier=%s shipment=%s error=%s",
        store.tenant,
        carrier,
        claim["inbound_shipment_id"],
        result.code,
    )


async def poll_once(tenant_id: str, factory: Factory, carrier: str, http: CarrierHTTP) -> bool:
    profile = _profile(tenant_id, carrier)
    if not profile:
        return False
    async with transaction(tenant_id, factory) as store:
        pending = await _claim(store, carrier, profile)
    if not pending:
        return False
    claim, number = pending
    result: Snapshot | TrackingError
    try:
        if not re.fullmatch("[A-Z0-9]{1,64}", number):
            raise TrackingError("INVALID_REQUEST")
        async with asyncio.timeout(20):
            result = await LOOKUPS[carrier](http, profile.credentials, number)
    except TimeoutError:
        result = TrackingError("TIMEOUT")
    except TrackingError as error:
        result = error
    async with transaction(tenant_id, factory) as store:
        await _finish(store, carrier, profile, claim, result)
    return True


async def expire(tenant_id: str, factory: Factory) -> None:
    # Run even for disabled accounts. Keep the terminal marker to prevent repeat disclosure.
    async with transaction(tenant_id, factory) as store:
        await store.db.execute(
            update(tracking)
            .where(
                tracking.c.tenant_id == store.tenant,
                tracking.c.observed_at < now() - RETENTION,
                tracking.c.snapshot.is_not(None),
            )
            .values(snapshot=null(), version=tracking.c.version + 1)
        )


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tenant", type=UUID, required=True)
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    company = str(args.tenant)
    factory = get_sessionmaker()
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)
    async with AsyncExitStack() as stack:
        clients = {}
        for carrier in LOOKUPS:
            client = await stack.enter_async_context(
                httpx.AsyncClient(timeout=8, trust_env=False, headers={"Accept-Encoding": "identity"})
            )
            clients[carrier] = CarrierHTTP(client)
        sweep = 0.0
        while True:
            failed = False
            if time.monotonic() >= sweep:
                await expire(company, factory)
                sweep = time.monotonic() + 3600
            for carrier, http in clients.items():
                try:
                    await poll_once(company, factory, carrier, http)
                except Exception as exc:
                    failed = True
                    log.error("carrier poll tenant=%s carrier=%s error=%s", company, carrier, type(exc).__name__)
            if args.once:
                if failed:
                    raise SystemExit(1)
                return
            await asyncio.sleep(10)


if __name__ == "__main__":
    asyncio.run(main())
