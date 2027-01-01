"""SCM bearer API and database through the JLCPCB HTTPS boundary, with no real orders."""

from __future__ import annotations

import json
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.modules.procurement.testing import seed_procurement_world

pytestmark = pytest.mark.integration
BASE = "/api/v1/supplier-integrations"


@pytest.fixture()
def supplier(monkeypatch, world):
    state = {"calls": [], "price": "2.35", "timeout": False}
    profile = {
        "account_ref": "lab",
        "app_id": "fixtures",
        "access_key": "fixture-access",
        "secret_key": "fixture-secret",
        "currency": "USD",
        "multiple": 5,
        "ordering_enabled": True,
        "stock_fee_policy_verified": True,
        "shipping_address": {
            "firstName": "Fixture",
            "lastName": "Lab",
            "country": "CN",
            "city": "Town",
            "streetAddress": "Private test address",
            "cellOrMobileNumber": "123456",
        },
    }
    tenant = str(world["tenant_id"])
    monkeypatch.setenv("SCM_JLCPCB_CREDENTIALS", json.dumps({tenant: {"test-key": profile}}))
    monkeypatch.setenv("SCM_SUPPLIER_BUYERS", json.dumps({tenant: [str(world["app_user_id"])]}))

    async def respond(self, request):
        assert request.url.host == "open.jlcpcb.com" and request.headers["authorization"].startswith("JOP ")
        body = json.loads(request.content)
        operation = request.url.path.split("/")[-1]
        state["calls"].append(operation)
        if operation == "getComponentDetailByCode":
            assert body["componentCodes"] == ["C8734"]
            data = [
                {
                    "componentCode": "C8734",
                    "description": "Test part",
                    "componentModel": "MCU",
                    "componentSpecification": "QFP",
                    "stockCount": 120,
                    "canPresaleNumber": 100,
                    "leastNumber": 1,
                    "priceRanges": [{"startQuantity": 1, "endQuantity": -1, "unitPrice": state["price"]}],
                }
            ]
        elif operation == "getPrivateComponentLibrary":
            data = [
                {
                    "componentCode": "C8734",
                    "jlcpcbParts": 5,
                    "globalSourcingParts": 2,
                    "consignedParts": 3,
                    "idleStock": 0,
                }
            ]
        elif operation == "create":
            assert body["items"] == [{"presaleType": "stock", "componentCode": "C8734", "presaleNumber": 10}]
            if state["timeout"]:
                raise httpx.ReadTimeout("response lost")
            data = {"batchNum": "PB123", "status": "CREATING"}
        else:
            assert operation == "detail"
            data = {
                "batchNum": "PB123",
                "batchStatus": "PROCESSING",
                "orders": [
                    {
                        "presaleOrderNo": "PR1",
                        "orderStatus": "CREATED",
                        "goods": [
                            {"componentCode": "C8734", "presaleNumber": 10, "goodsStatus": 10, "unitPrice": 2.35}
                        ],
                    }
                ],
            }
        return httpx.Response(200, json={"success": True, "code": 200, "data": data})

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", respond)
    return state


@pytest.fixture()
def api(client, world):
    async def call(method, route, data=None, expected=200, headers=None, key=None):
        auth = headers if headers is not None else world["headers"]
        response = await client.request(
            method, BASE + route, json=data, headers={**auth, "Idempotency-Key": key or str(uuid4())}
        )
        assert response.status_code == expected, response.text
        assert "fixture-secret" not in response.text and "Private test address" not in response.text
        return response.json()

    return call


async def connect(api, world):
    payload = {"vendor_id": str(world["vendor_id"]), "account_ref": "lab", "credential_ref": "test-key"}
    row = await api("POST", "/connections", payload, 201)
    assert row["status"] == "INACTIVE" and "credential_ref" not in row
    path = f"/connections/{row['id']}"
    await api("GET", path + "/parts/C8734", expected=409)
    tested = await api("POST", path + "/test", {"code": "C8734"})
    await api(
        "PATCH", path, {"version": tested["version"], "status": "ENABLED", "allow_orders": True, "sync_minutes": 30}
    )
    return path


async def test_connection_isolation_and_read_only(api, world, supplier, db_session, monkeypatch):
    from app.api import deps

    path = await connect(api, world)
    other = await seed_procurement_world(db_session, code_prefix="OTHER")
    await api("GET", path + "/parts/C8734", expected=404, headers=other["headers"])

    async def key_auth(key):
        return deps.AuthContext(
            kind="api_key",
            identity_id=str(world["identity_id"]),
            app_user_id=str(world["app_user_id"]),
            tenant_id=str(world["tenant_id"]),
            token_version=0,
            scopes=world["scopes"],
        )

    monkeypatch.setattr(deps, "authenticate_api_key", key_auth)
    await api("GET", path + "/parts/C8734", expected=403, headers={"X-API-Key": "test"})
    assert len(supplier["calls"]) == 1
    assert (await api("GET", path + "/parts/C8734"))["stock"] == "120"
    assert (await api("GET", path + "/balances"))["items"][0]["quantity"] == "10"
    monkeypatch.delenv("SCM_JLCPCB_CREDENTIALS")
    await api("GET", path + "/parts/C8734", expected=502)
    for table in ("item_vendor", "purchase_order", "item_receipt"):
        assert not await db_session.scalar(
            text(f"SELECT count(*) FROM procurement.{table} WHERE tenant_id=:tid"), {"tid": world["tenant_id"]}
        )


@pytest.mark.parametrize("scenario", ["accepted", "timeout", "revoked"])
async def test_link_draft_confirm_and_reconcile(api, client, world, db_session, supplier, scenario, monkeypatch):
    lost = scenario == "timeout"
    path = await connect(api, world)
    selection = {"lines": [{"code": "C8734", "item_id": str(world["item_id"])}]}
    preview = await api("POST", path + "/imports/preview", selection)
    applied = {**selection, "preview": preview["preview"]}
    result = await api("POST", path + "/imports/apply", applied, key="supplier-import")
    assert result == await api("POST", path + "/imports/apply", applied, key="supplier-import")
    assert len(result["offers"]) == 1
    await api("POST", path + "/imports/apply", applied, expected=409)
    draft = {"lines": [{"code": "C8734", "quantity": 10}]}
    await api("POST", path + "/po-drafts", {"lines": [{"code": "C8734", "quantity": 7}]}, 409)
    po = await api("POST", path + "/po-drafts", draft, 201)
    order_id = po["id"]
    po_id = po["purchase_order_id"]
    assert po["status"] == "DRAFT"
    await api("POST", "/orders/preview", {"order_id": order_id}, 409)
    from app.tests.integration.procurement.test_p2p_flow import _submit_and_approve

    await _submit_and_approve(client, world, po_id)
    assert "create" not in supplier["calls"]
    view = await api("POST", "/orders/preview", {"order_id": order_id})
    assert float(view["total"]) == 23.5
    confirm = {"order_id": order_id, "preview": view["preview"], "expires_at": view["expires_at"]}
    with monkeypatch.context() as no_buyer:
        no_buyer.delenv("SCM_SUPPLIER_BUYERS")
        await api("POST", "/orders/confirm", confirm, 403)
    supplier["price"] = "2.36"
    await api("POST", "/orders/confirm", confirm, 409)
    supplier["price"] = "2.35"
    assert (await api("POST", "/orders/confirm", confirm))["status"] == "READY"
    await api("POST", "/orders/confirm", confirm, 409)
    assert "create" not in supplier["calls"]
    from app.workers.supplier import run_once

    if scenario == "revoked":
        monkeypatch.delenv("SCM_SUPPLIER_BUYERS")
    supplier["timeout"] = lost
    factory = async_sessionmaker(db_session.bind, expire_on_commit=False, join_transaction_mode="create_savepoint")
    await db_session.commit()
    await run_once(str(world["tenant_id"]), factory)
    status = await api("GET", f"/orders/{order_id}")
    if scenario == "revoked":
        assert status["status"] == "REJECTED"
        assert "create" not in supplier["calls"]
        return
    assert status["status"] == ("UNKNOWN" if lost else "ACKNOWLEDGED")
    sync = await api("POST", path + "/syncs", {"operation": "ALL"}, 202)
    await db_session.commit()
    await run_once(str(world["tenant_id"]), factory)
    assert (await api("GET", f"/syncs/{sync['id']}"))["status"] == "SUCCEEDED"
    assert supplier["calls"].count("create") == 1
    fulfillment = await api("GET", f"/orders/{order_id}/fulfillment")
    assert fulfillment["custody"] == "SUPPLIER" and fulfillment["packages"] == []
    if not lost:
        assert fulfillment["order"]["outcome"]["status"] == "PROCESSING"
    assert not await db_session.scalar(
        text("SELECT count(*) FROM procurement.item_receipt WHERE tenant_id=:tid"), {"tid": world["tenant_id"]}
    )
    for action in ("cancel", "close"):
        response = await client.post(
            f"/api/v1/purchase-orders/{po_id}/{action}",
            json={"reason": "manual"},
            headers={**world["headers"], "Idempotency-Key": str(uuid4())},
        )
        assert response.status_code == 409 and "supplier" in response.text.lower(), response.text


async def test_new_item_requires_create_grant(api, world, supplier):
    from app.api.deps import token_service

    path = await connect(api, world)
    selection = {"lines": [{"code": "C8734", "new_item_number": "NEW-JLC-1"}]}
    preview = await api("POST", path + "/imports/preview", selection)
    applied = {**selection, "preview": preview["preview"]}
    await api("POST", path + "/imports/apply", applied, 403)
    token, _ = token_service().issue_access_token(
        identity_id=str(world["identity_id"]),
        app_user_id=str(world["app_user_id"]),
        tenant_id=str(world["tenant_id"]),
        token_version=0,
        scopes=[*world["scopes"], "items.create"],
    )
    result = await api("POST", path + "/imports/apply", applied, headers={"Authorization": f"Bearer {token}"})
    assert len(result["offers"]) == 1
    draft = await api("POST", path + "/po-drafts", {"lines": [{"code": "C8734", "quantity": 10}]}, 201)
    assert draft["status"] == "DRAFT"
