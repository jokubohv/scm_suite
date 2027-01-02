"""SCM bearer API and database through the JLCPCB HTTPS boundary, with no real orders."""

from __future__ import annotations

import json
from decimal import Decimal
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
                "batchStatus": "COMPLETED" if state["completed"] else "PROCESSING",
                "orders": [
                    {
                        "presaleOrderNo": "PR1",
                        "orderStatus": "FINISHED" if state["completed"] else "CREATED",
                        "goods": [
                            {
                                "componentCode": "C8734",
                                "presaleNumber": 10,
                                "goodsStatus": 20 if state["completed"] and not state["incomplete"] else 10,
                                "unitPrice": 2.35,
                            }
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


async def grant_approval(db, world):
    params = {"role": uuid4(), "scope": uuid4(), "tenant": world["tenant_id"], "user": world["app_user_id"]}
    for statement in (
        "INSERT INTO platform.role(id,tenant_id,code,name) VALUES(:role,:tenant,'PO','PO approver')",
        "INSERT INTO platform.permission_scope(id,tenant_id,scope,domain,action) "
        "VALUES(:scope,:tenant,'procurement.po.approve','procurement','approve')",
        "INSERT INTO platform.role_permission(tenant_id,role_id,scope_id) VALUES(:tenant,:role,:scope)",
        "INSERT INTO platform.user_role(tenant_id,user_id,role_id,effective_from) "
        "VALUES(:tenant,:user,:role,now()-interval '1 minute')",
    ):
        await db.execute(text(statement), params)
    return params


@pytest.mark.parametrize("scenario", ["accepted", "timeout", "revoked", "role_removed", "completed", "incomplete"])
async def test_link_draft_confirm_and_reconcile(api, client, world, db_session, supplier, scenario, monkeypatch):
    grant = await grant_approval(db_session, world)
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
    if scenario == "role_removed":
        await db_session.execute(
            text("DELETE FROM platform.user_role WHERE tenant_id=:tenant AND user_id=:user AND role_id=:role"), grant
        )
    supplier["timeout"] = lost
    factory = async_sessionmaker(db_session.bind, expire_on_commit=False, join_transaction_mode="create_savepoint")
    await db_session.commit()
    await run_once(str(world["tenant_id"]), factory)
    status = await api("GET", f"/orders/{order_id}")
    if scenario in {"revoked", "role_removed"}:
        assert status["status"] == "REJECTED"
        assert "create" not in supplier["calls"]
        return
    assert status["status"] == ("UNKNOWN" if lost else "ACKNOWLEDGED")
    supplier["completed"] = scenario in {"completed", "incomplete"}
    supplier["incomplete"] = scenario == "incomplete"
    sync = await api("POST", path + "/syncs", {"operation": "ALL"}, 202)
    await db_session.commit()
    await run_once(str(world["tenant_id"]), factory)
    assert (await api("GET", f"/syncs/{sync['id']}"))["status"] == "SUCCEEDED"
    assert supplier["calls"].count("create") == 1
    fulfillment = await api("GET", f"/orders/{order_id}/fulfillment")
    assert fulfillment["custody"] == "SUPPLIER" and fulfillment["packages"] == []
    if not lost:
        assert fulfillment["order"]["outcome"]["status"] == ("COMPLETED" if supplier["completed"] else "PROCESSING")
    assert not await db_session.scalar(
        text("SELECT count(*) FROM procurement.item_receipt WHERE tenant_id=:tid"), {"tid": world["tenant_id"]}
    )
    for action in ("cancel", "close"):
        response = await client.post(
            f"/api/v1/purchase-orders/{po_id}/{action}",
            json={"reason": "manual"},
            headers={**world["headers"], "Idempotency-Key": str(uuid4())},
        )
        if scenario == "completed" and action == "close":
            assert response.status_code == 200 and response.json()["status"] == "CLOSED", response.text
            continue
        assert response.status_code == 409 and "supplier" in response.text.lower(), response.text

    # A supplier-only component PO records the order without implying a local receipt or settlement.
    status = await client.get(f"/api/v1/purchase-orders/{po_id}/status", headers=world["headers"])
    assert status.status_code == 200, status.text
    info = status.json()
    assert info["status"] == ("CLOSED" if scenario == "completed" else "APPROVED")
    assert not info["received_fully"] and not info["billed_fully"]
    line = info["lines"][0]
    assert all(
        Decimal(line[field]) == 0
        for field in ("qty_received", "qty_billed", "qty_cancelled", "open_for_receipt", "open_for_billing")
    )
    local = await api("GET", f"/purchase-orders/{po_id}/fulfillment")
    assert local["external_custody"] and not local["receipts"] and not local["packages"]
    assert Decimal(local["lines"][0]["open"]) == 0
    if scenario == "completed":
        refresh = await api("POST", path + "/syncs", {"operation": "ALL"}, 202)
        await db_session.commit()
        await run_once(str(world["tenant_id"]), factory)
        assert (await api("GET", f"/syncs/{refresh['id']}"))["status"] == "SUCCEEDED"
        assert supplier["calls"].count("detail") == 1
        assert supplier["calls"].count("getPrivateComponentLibrary") == 2
    for table in (
        "procurement.item_receipt",
        "procurement.vendor_bill",
        "inventory_ledger.inventory_transaction",
        "inventory_ledger.inventory_balance",
        "platform.finance_journal_intent",
    ):
        assert not await db_session.scalar(
            text(f"SELECT count(*) FROM {table} WHERE tenant_id=:tid"), {"tid": world["tenant_id"]}
        ), table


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


async def test_replenishment_excludes_supplier_custody(api, client, world, db_session, supplier):
    from app.modules.procurement.facade import ProcurementFacade
    from app.modules.procurement.testing import _insert_location
    from app.tests.integration.procurement.test_p2p_flow import _submit_and_approve

    path = await connect(api, world)
    selection = {"lines": [{"code": "C8734", "item_id": str(world["item_id"])}]}
    view = await api("POST", path + "/imports/preview", selection)
    await api("POST", path + "/imports/apply", {**selection, "preview": view["preview"]})
    intent = await api("POST", path + "/po-drafts", {"lines": [{"code": "C8734", "quantity": 10}]}, 201)
    await _submit_and_approve(client, world, intent["purchase_order_id"])
    facade = ProcurementFacade(db_session, world["tenant_id"])
    item = str(world["item_id"])
    other = await _insert_location(db_session, world["tenant_id"], code="OTHER")
    for location in (world["location_id"], other):
        supply = await facade.get_open_po_supply(item, str(location))
        assert Decimal(supply["total_open_qty"]) == 0
    physical = await facade.create_draft_po(
        [{"item_id": item, "qty_ordered": 7, "unit_price": 2}],
        world["vendor_id"],
        {"actor_id": str(world["app_user_id"])},
    )
    await _submit_and_approve(client, world, physical["purchase_order_id"])
    assert Decimal((await facade.get_open_po_supply(item))["total_open_qty"]) == 7


def _creation_headers(world, *extra):
    from app.api.deps import token_service

    token, _ = token_service().issue_access_token(
        identity_id=str(world["identity_id"]),
        app_user_id=str(world["app_user_id"]),
        tenant_id=str(world["tenant_id"]),
        token_version=0,
        scopes=[*world["scopes"], "items.create", *extra],
    )
    return {"Authorization": f"Bearer {token}"}


@pytest.mark.parametrize(
    ("kind", "tracking", "assembly_type"),
    [
        ("INVENTORY", "NONE", None),
        ("SERIALIZED", "SERIAL", None),
        ("ASSEMBLY", "BOTH", "STANDARD"),
        ("OUTSOURCED", "LOT", "OUTSOURCED"),
    ],
)
async def test_supplier_creation_choices(api, world, supplier, db_session, kind, tracking, assembly_type):
    from app.modules.item_master.service import ItemMasterService

    path = await connect(api, world)
    for flag in ("manufacturing.enabled", "inventory.numbered.enabled"):
        await db_session.execute(
            text(
                "INSERT INTO platform.feature_flag(id,tenant_id,flag_key,is_enabled,source) "
                "VALUES(:id,:tenant,:flag,true,'TEST')"
            ),
            {"id": uuid4(), "tenant": world["tenant_id"], "flag": flag},
        )
    items = ItemMasterService(db_session, world["tenant_id"])
    category = await items.create_category({"code": "RACK"})
    line = {
        "choice": "CREATE",
        "code": "C8734",
        "new_item_number": "SERVER",
        "item_type_code": kind,
        "item_category_id": category["id"],
        "tracking_mode": tracking,
    }
    headers = _creation_headers(world, "manufacturing.write")
    preview = await api("POST", path + "/imports/preview", {"lines": [line]}, headers=headers)
    assert preview["allowed_choices"] == ["LINK", "INVENTORY", "SERIALIZED", "ASSEMBLY", "OUTSOURCED"]
    assert preview["fulfillment"] == "SUPPLIER_HELD_ONLY"
    applied = {"lines": [line], "preview": preview["preview"]}
    if assembly_type:
        await api("POST", path + "/imports/apply", applied, 403, headers=_creation_headers(world))
        wrong = {**applied, "lines": [{**line, "tracking_mode": "SERIAL"}]}
        await api("POST", path + "/imports/apply", wrong, 409, headers=headers)
    result = await api("POST", path + "/imports/apply", applied, headers=headers, key="adopt")
    await api("POST", path + "/imports/apply", applied, 403, key="adopt")
    item_id = result["items"][0]["item_id"]
    item = await items.get_item(item_id)
    assert item["item_type_code"] == kind and str(item["item_category_id"]) == category["id"]
    assert result["items"][0]["tracking_mode"] == tracking
    assembly = (
        (
            await db_session.execute(
                text("SELECT * FROM manufacturing.assembly_item WHERE tenant_id=:tenant AND item_id=:item"),
                {"tenant": world["tenant_id"], "item": item_id},
            )
        )
        .mappings()
        .one_or_none()
    )
    if assembly_type:
        assert assembly["assembly_type"] == assembly_type
        assert assembly["is_outsourced"] == (assembly_type == "OUTSOURCED")
        assert str(assembly["id"]) == result["items"][0]["assembly_item_id"]
    else:
        assert assembly is None
    link = {"lines": [{"choice": "LINK", "code": "C8734", "item_id": item_id}]}
    view = await api("POST", path + "/imports/preview", link)
    linked = await api("POST", path + "/imports/apply", {**link, "preview": view["preview"]})
    assert linked["items"][0]["tracking_mode"] == tracking
    assert (await items.get_item(item_id))["version"] == item["version"]
    for table in ("procurement.purchase_order", "inventory_ledger.inventory_balance"):
        assert not await db_session.scalar(
            text(f"SELECT count(*) FROM {table} WHERE tenant_id=:tenant"), {"tenant": world["tenant_id"]}
        )


async def test_disabled_assembly_import_rolls_back_master_and_link(api, world, supplier, db_session):
    path = await connect(api, world)
    line = {"choice": "CREATE", "code": "C8734", "new_item_number": "NO-FACTORY", "item_type_code": "ASSEMBLY"}
    headers = _creation_headers(world, "manufacturing.write")
    view = await api("POST", path + "/imports/preview", {"lines": [line]}, headers=headers)
    assert "ASSEMBLY" not in view["allowed_choices"]
    assert "MANUFACTURING_DISABLED" in view["items"][0]["missing_setup"]
    await api("POST", path + "/imports/apply", {"lines": [line], "preview": view["preview"]}, 409, headers=headers)
    for table, condition in (("item_master.item", "AND item_number='NO-FACTORY'"), ("procurement.item_vendor", "")):
        assert not await db_session.scalar(
            text(f"SELECT count(*) FROM {table} WHERE tenant_id=:tenant {condition}"),
            {"tenant": world["tenant_id"]},
        )
