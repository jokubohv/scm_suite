"""An actual carrier scan is evidence of movement only, never of a warehouse count."""

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.api.deps import get_current_principal, token_service
from app.api.routers.procurement import router
from app.modules.procurement.carrier_http import CarrierHTTP
from app.tests.integration.wms.conftest import TENANT_ID, balance_on_hand, idem
from app.tests.integration.wms.test_supplier_receiving import _count, _plan, _po
from app.workers.carrier_tracking import poll_once

pytestmark = pytest.mark.integration
NUMBER = "9400000000000000000001"
CONFIG = "SCM_CARRIER_CREDENTIALS"


@pytest.fixture()
async def inbound(client, wms_app, db_session, seeded):
    wms_app.include_router(router)
    del wms_app.dependency_overrides[get_current_principal]

    def login(*scopes):
        token, _ = token_service().issue_access_token(
            identity_id=seeded["identity_id"],
            app_user_id=seeded["app_user_id"],
            tenant_id=str(TENANT_ID),
            token_version=0,
            scopes=frozenset({"procurement.po.read", *scopes}),
        )
        client.headers["Authorization"] = f"Bearer {token}"

    login("wms.receive", "wms.read", "procurement.receipt.post", "procurement.receipt.read")
    po = await _po(db_session, seeded)
    base = f"/api/v1/supplier-integrations/purchase-orders/{po['id']}"
    plan = _plan(seeded, po, "MAIL-BOX", 60).model_dump(mode="json")
    response = await client.post(
        base + "/packages", headers=idem(), json={**plan, "carrier_code": "usps", "tracking_number": NUMBER}
    )
    assert response.status_code == 201, response.text
    shipment = response.json()["id"]
    await db_session.commit()
    factory = async_sessionmaker(db_session.bind, expire_on_commit=False, join_transaction_mode="create_savepoint")
    return shipment, base + "/fulfillment", factory, login


def enable(monkeypatch, tenant=TENANT_ID):
    profile = {"client_id": "fixture-id", "client_secret": "fixture-secret", "enabled": True}
    monkeypatch.setenv(CONFIG, json.dumps({str(tenant): {"USPS": profile}}))


async def due(db):
    await db.execute(
        text(
            "UPDATE procurement.carrier_tracking SET next_poll_at=now()-interval '1 hour', last_attempt_at=now()-interval '2 hours' WHERE tenant_id=:tenant"
        ),
        {"tenant": TENANT_ID},
    )
    await db.commit()


async def test_automatic_delivery_is_independent_from_posting(inbound, client, db_session, seeded, monkeypatch):
    shipment, view, factory, login = inbound
    now = datetime.now(UTC).replace(microsecond=0)
    observed = now - timedelta(hours=1)
    state = "Out for Delivery"
    requests = []

    async def respond(request):
        requests.append(request.url.path)
        if request.url.path.endswith("/token"):
            return httpx.Response(200, json={"access_token": "private-token", "expires_in": 3600})
        assert json.loads(request.content) == [{"trackingNumber": NUMBER}]
        if state == "error":
            return httpx.Response(429, headers={"Retry-After": "14400"}, text="recipient private")
        scan = {
            "eventType": state,
            "GMTTimestamp": observed.isoformat() if observed else None,
            "recipientName": "Ada Private",
        }
        return httpx.Response(
            200,
            json=[
                {
                    "trackingNumber": NUMBER,
                    "status": state,
                    "statusCategory": state,
                    "deliveryDateExpectation": {"expectedDeliveryDate": now.date().isoformat()},
                    "trackingEvents": [scan, scan],
                }
            ],
        )

    async def read():
        result = await client.get(view)
        assert result.status_code == 200, result.text
        assert "Private" not in result.text and "private-token" not in result.text
        return result.json()

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as transport:
        http = CarrierHTTP(transport)

        async def tick():
            return await poll_once(str(TENANT_ID), factory, "USPS", http)

        enable(monkeypatch, uuid4())
        assert not await tick() and not requests
        enable(monkeypatch)
        assert await tick()
        assert not await tick()
        first = (await read())["packages"][0]["tracking"]
        assert first["status"] == "OUT_FOR_DELIVERY" and len(first["events"]) == 1
        assert first["estimated_delivery_date"] == now.date().isoformat()
        await due(db_session)
        state = "error"
        assert await tick()
        cached = (await read())["packages"][0]["tracking"]
        assert cached["status"] == "OUT_FOR_DELIVERY" and cached["error_code"] == "RATE_LIMITED"
        assert datetime.fromisoformat(cached["next_poll_at"]) >= now + timedelta(hours=4)
        await due(db_session)
        state = "In Transit"
        observed = now - timedelta(hours=2)
        assert await tick()
        assert (await read())["packages"][0]["tracking"]["status"] == "OUT_FOR_DELIVERY"
        await due(db_session)
        # A valid undated observation must not erase the prior dated event boundary.
        observed = None
        assert await tick()
        undated = (await read())["packages"][0]["tracking"]
        assert undated["status"] == "IN_TRANSIT" and undated["event_at"] is None
        await due(db_session)
        state = "Delivered"
        observed = now - timedelta(hours=2)
        assert await tick()
        stale = (await read())["packages"][0]["tracking"]
        assert stale["error_code"] == "STALE_RESPONSE" and stale["next_poll_at"] is not None
        await due(db_session)
        observed = now
        assert await tick()
        assert not await tick()
        assert requests.count("/oauth2/v3/token") == 1
    data = await read()
    package = data["packages"][0]
    assert package["tracking"]["status"] == "DELIVERED" and package["tracking"]["next_poll_at"] is None
    assert package["status"] == "IN_TRANSIT"
    assert not data["receipts"] and Decimal(data["lines"][0]["delivered_pending_count"]) == 60
    assert Decimal(data["lines"][0]["in_transit"]) == 0
    assert Decimal(await balance_on_hand(db_session, seeded["item_id"])) == 0
    await _count(client, shipment, 58)
    data = await read()
    assert Decimal(data["lines"][0]["posted"]) == 58 and Decimal(data["lines"][0]["delivered_pending_count"]) == 0
    assert Decimal(await balance_on_hand(db_session, seeded["item_id"])) == 58
    login()
    assert (await client.get(view)).status_code == 403


async def test_inflight_lease_and_cancelled_package(inbound, client, db_session, monkeypatch):
    shipment, view, factory, _ = inbound
    enable(monkeypatch)

    async def respond(request):
        if request.url.path.endswith("/token"):
            return httpx.Response(200, json={"access_token": "private-token"})
        assert not await poll_once(str(TENANT_ID), factory, "USPS", http)
        await db_session.execute(
            text("UPDATE wms.inbound_shipment SET status='CANCELLED' WHERE id=:id"), {"id": shipment}
        )
        await db_session.commit()
        return httpx.Response(
            200, json=[{"trackingNumber": NUMBER, "status": "Delivered", "statusCategory": "Delivered"}]
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as transport:
        http = CarrierHTTP(transport)
        assert await poll_once(str(TENANT_ID), factory, "USPS", http)
        assert not await poll_once(str(TENANT_ID), factory, "USPS", http)
    result = (await client.get(view)).json()
    assert result["packages"][0]["tracking"] is None and not result["receipts"]


async def test_changed_label_drops_old_scans_and_expired_terminal_does_not_repoll(
    inbound, client, db_session, monkeypatch
):
    from app.workers.carrier_tracking import expire

    shipment, view, factory, _ = inbound
    enable(monkeypatch)
    replacement = "9400000000000000000002"
    numbers = []

    async def respond(request):
        if request.url.path.endswith("/token"):
            return httpx.Response(200, json={"access_token": "fixture"})
        number = json.loads(request.content)[0]["trackingNumber"]
        numbers.append(number)
        if number == NUMBER:
            await db_session.execute(
                text("UPDATE wms.inbound_shipment SET tracking_number=:replacement WHERE id=:id"),
                {"replacement": replacement, "id": shipment},
            )
            await db_session.commit()
        return httpx.Response(
            200, json=[{"trackingNumber": number, "status": "Delivered", "statusCategory": "Delivered"}]
        )

    async def read():
        return (await client.get(view)).json()["packages"][0]["tracking"]

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as transport:
        http = CarrierHTTP(transport)
        assert await poll_once(str(TENANT_ID), factory, "USPS", http)
        assert await read() is None
        await due(db_session)
        assert await poll_once(str(TENANT_ID), factory, "USPS", http)
        assert (await read())["status"] == "DELIVERED"
        await db_session.execute(
            text(
                "UPDATE procurement.carrier_tracking SET observed_at=now()-interval '8 days',last_attempt_at=now()-interval '8 days' WHERE inbound_shipment_id=:id"
            ),
            {"id": shipment},
        )
        await db_session.commit()
        assert await read() is None
        await expire(str(TENANT_ID), factory)
        assert await db_session.scalar(
            text("SELECT snapshot IS NULL FROM procurement.carrier_tracking WHERE inbound_shipment_id=:id"),
            {"id": shipment},
        )
        assert not await poll_once(str(TENANT_ID), factory, "USPS", http)
        assert numbers == [NUMBER, replacement]
        line = (await client.get(view)).json()["lines"][0]
        assert Decimal(line["in_transit"]) == 0
        assert Decimal(line["delivered_pending_count"]) == 0
        assert Decimal(line["expected"]) == 60 and Decimal(line["posted"]) == 0


async def test_new_number_after_delivery_restarts_polling(inbound, client, db_session, monkeypatch):
    shipment, view, factory, _ = inbound
    enable(monkeypatch)
    replacement = "9400000000000000000003"
    requests = []

    async def respond(request):
        if request.url.path.endswith("/token"):
            return httpx.Response(200, json={"access_token": "fixture"})
        number = json.loads(request.content)[0]["trackingNumber"]
        requests.append(number)
        return httpx.Response(
            200, json=[{"trackingNumber": number, "status": "Delivered" if number == NUMBER else "In Transit"}]
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as transport:
        http = CarrierHTTP(transport)
        assert await poll_once(str(TENANT_ID), factory, "USPS", http)
        await db_session.execute(
            text(
                "UPDATE procurement.carrier_tracking SET last_attempt_at=now()-interval '2 hours' WHERE inbound_shipment_id=:id"
            ),
            {"id": shipment},
        )
        await db_session.execute(
            text("UPDATE wms.inbound_shipment SET tracking_number=:number WHERE id=:id"),
            {"number": replacement, "id": shipment},
        )
        await db_session.commit()
        assert await poll_once(str(TENANT_ID), factory, "USPS", http)
        assert requests == [NUMBER, replacement]
    package = (await client.get(view)).json()["packages"][0]
    assert package["tracking"]["status"] == "IN_TRANSIT"
