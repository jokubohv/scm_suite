"""Controlled physical receipts through both public entry points, on migrated PostgreSQL."""

from decimal import Decimal

import pytest

from app.api.deps import get_current_principal, token_service
from app.api.routers.procurement import router
from app.modules.item_master.service import ItemMasterService
from app.modules.procurement.supplier_receiving import fulfillment
from app.modules.traceability_numbered.service import NumberedService
from app.tests.integration.wms.conftest import TENANT_ID, WMS_SCOPES, balance_on_hand, bin_on_hand, idem, seed_flag
from app.tests.integration.wms.test_supplier_receiving import _plan, _po, _post

pytestmark = pytest.mark.integration


@pytest.fixture()
def login(wms_app, seeded, client):
    wms_app.include_router(router)
    del wms_app.dependency_overrides[get_current_principal]

    def as_user(*scopes):
        token, _ = token_service().issue_access_token(
            identity_id=seeded["identity_id"],
            app_user_id=seeded["app_user_id"],
            tenant_id=seeded["tenant_id"],
            token_version=0,
            scopes=frozenset(scopes),
        )
        client.headers["Authorization"] = f"Bearer {token}"

    as_user("procurement.receiving.manage", "manufacturing.compat.manage")
    return as_user


async def _publish(client, item_id):
    path = f"items/{item_id}/receiving-requirements"
    body = {"revision": 0, "checks": [{"key": "weight", "scope": "LINE", "minimum": "10", "unit": "kg"}]}
    preview = await _post(client, path + "/preview", body)
    await _post(client, path + "/publish", {**body, "preview": preview["preview"]})


@pytest.mark.parametrize("via_wms", [False, True], ids=["direct", "wms"])
async def test_count_void_recount_putaway_and_reversal(login, client, db_session, seeded, via_wms):
    await seed_flag(db_session, TENANT_ID, "inventory.numbered.enabled")
    parent = await ItemMasterService(db_session, TENANT_ID).create_item(
        {
            "item_number": "COUNTED-ASSY",
            "item_type_code": "ASSEMBLY",
            "inventory": {"assembly_tracking_mode": "BOTH"},
        }
    )
    seeded["item_id"] = parent["id"]
    numbered = NumberedService(db_session)
    refs = {"tenant_id": TENANT_ID, "item_id": parent["id"]}
    lot = await numbered.register_lot(**refs, lot_number="B1")
    serials = [str((await numbered.register_serial(**refs, serial_number=f"S{i}"))["id"]) for i in range(3)]
    await _publish(client, parent["id"])
    po = await _po(db_session, seeded)
    args = db_session, seeded["tenant_id"], po["id"]
    login(*WMS_SCOPES, "procurement.po.read", "procurement.receipt.read")
    package = await _post(
        client,
        f"supplier-integrations/purchase-orders/{po['id']}/packages",
        _plan(seeded, po, "PACK-1", 3).model_dump(mode="json"),
        201,
    )

    async def count(qty):
        order = await _post(client, "receiving-orders", {"inbound_shipment_id": package["id"]}, 201)
        counted = await _post(
            client,
            f"receiving-orders/{order['id']}/complete",
            {
                "lines": [
                    {"line_number": 1, "qty_received": qty, "serial_ids": serials[:qty], "lot_id": str(lot["id"])}
                ],
                "defer_posting": False,
            },
        )
        assert counted["item_receipt"]["status"] == "PENDING_POSTING"
        assert not counted["putaway_task_ids"]
        return counted

    first = await count(3)
    await _post(client, "putaway-tasks/generate", {"receiving_order_id": first["id"]}, 409)
    login("procurement.receipt.post", "procurement.receipt.write", "procurement.receipt.reverse")
    first_path = f"item-receipts/{first['item_receipt_id']}"
    await _post(client, first_path + "/post", {}, 409)
    assert Decimal(await balance_on_hand(db_session, seeded["item_id"])) == 0
    assert (await fulfillment(*args)).lines[0].counted_deferred == 3
    assert (await _post(client, first_path + "/void", {"reason": "One damaged on arrival"}))["status"] == "VOID"
    await _post(client, first_path + "/post", {}, 409)
    released = await fulfillment(*args)
    assert released.lines[0].counted_deferred == 0
    assert released.packages[0].status == "ARRIVED"
    login(*WMS_SCOPES)
    second = await count(2)
    receipt = second["item_receipt"]
    path = f"item-receipts/{receipt['id']}"
    await _post(client, path + "/post", {}, 403)
    login("procurement.receipt.write", "procurement.receipt.post")
    await _post(
        client,
        path + "/checks",
        {
            "version": receipt["version"],
            "line_id": receipt["lines"][0]["id"],
            "observations": [{"key": "weight", "value": "11", "unit": "kg"}],
        },
    )
    key = idem()
    posted = await client.post(f"/api/v1/{path}/post", json={}, headers=key)
    assert posted.status_code == 200, posted.text
    replay = await client.post(f"/api/v1/{path}/post", json={}, headers=key)
    assert replay.status_code == 200 and replay.json() == posted.json()
    assert Decimal(await balance_on_hand(db_session, seeded["item_id"])) == 2
    login(*WMS_SCOPES)
    assert (await _post(client, "putaway-tasks/generate", {"receiving_order_id": second["id"]}, 201))["created"] == 0
    tasks = (await client.get("/api/v1/putaway-tasks?status=PENDING")).json()["items"]
    assert len(tasks) == 1
    task = f"putaway-tasks/{tasks[0]['id']}"
    await _post(client, task + "/assign", {"assigned_user_id": seeded["app_user_id"]})
    await _post(client, task + "/start")
    await _post(client, task + "/complete", {})
    assert Decimal(await bin_on_hand(db_session, seeded["storage_bin"])) == 2
    for serial in serials[:2]:
        latest = (await numbered.serial_history(TENANT_ID, serial))[0]
        assert str(latest["to_bin_id"]) == seeded["storage_bin"]
    reason = {"reason": "Incorrect package"}
    await _post(client, f"receiving-orders/{second['id']}/reverse-receipt", reason, 403)
    if via_wms:
        login(*WMS_SCOPES, "procurement.receipt.reverse")
        reverse_path = f"/api/v1/receiving-orders/{second['id']}/reverse-receipt"
    else:
        login("procurement.receipt.reverse")
        reverse_path = f"/api/v1/{path}/reverse"
    # A client key is scoped to a route. It must never replay the receipt itself as its reversal.
    reversed_receipt = await client.post(reverse_path, json=reason, headers=key)
    assert reversed_receipt.status_code == 200, reversed_receipt.text
    login(*WMS_SCOPES)
    revoked = await client.post(reverse_path, json=reason, headers=key)
    assert revoked.status_code == 403, revoked.text
    for serial in serials[:2]:
        snapshot = await numbered.get_serial(TENANT_ID, serial, include_history=True)
        assert snapshot["state"] == "SCRAPPED" and snapshot["current_bin_id"] is None
        assert str(snapshot["history"][0]["from_bin_id"]) == seeded["receiving_bin"]
    assert Decimal(await bin_on_hand(db_session, seeded["receiving_bin"])) == 0
    assert Decimal(await bin_on_hand(db_session, seeded["storage_bin"])) == 0
    assert (await fulfillment(*args)).lines[0].open == 100


async def test_direct_controlled_count_reserves_the_serial_and_requires_po_line(login, client, db_session, seeded):
    await seed_flag(db_session, TENANT_ID, "inventory.numbered.enabled")
    item = await ItemMasterService(db_session, TENANT_ID).create_item(
        {"item_number": "CONTROLLED-SERIAL", "item_type_code": "SERIALIZED"}
    )
    serial = await NumberedService(db_session).register_serial(
        tenant_id=TENANT_ID, item_id=item["id"], serial_number="A01"
    )
    await _publish(client, item["id"])
    lines = [{"item_id": item["id"], "qty_ordered": 2, "unit_price": 4}]
    po = await _po(db_session, seeded, lines=lines)
    login("procurement.receipt.write")
    detail = {"bin_id": seeded["receiving_bin"], "serial_id": str(serial["id"]), "qty_received": 1}
    line = {"item_id": str(item["id"]), "qty_received": 1, "details": [detail]}
    await _post(client, "item-receipts", {"vendor_id": seeded["vendor_id"], "lines": [line]}, 422)
    body = {"purchase_order_id": po["id"], "lines": [line]}
    await _post(client, "item-receipts", body, 422)
    line["purchase_order_line_id"] = po["lines"][0]["id"]
    invalid = {**line, "details": [detail, detail], "qty_received": 2}
    await _post(client, "item-receipts", {**body, "lines": [invalid]}, 422)
    receipt = await _post(client, "item-receipts", body, 201)
    assert receipt["status"] == "PENDING_POSTING"
    await _post(client, "item-receipts", body, 409)
    assert Decimal(await balance_on_hand(db_session, item["id"])) == 0


@pytest.mark.parametrize("case", ["consigned", "numbering_off_count", "numbering_off_post"])
async def test_controlled_serial_custody_and_numbering(login, client, db_session, seeded, case):
    from sqlalchemy import text

    await seed_flag(db_session, TENANT_ID, "inventory.numbered.enabled")
    item = await ItemMasterService(db_session, TENANT_ID).create_item(
        {"item_number": "TRACKED-PO", "item_type_code": "SERIALIZED"}
    )
    serial = await NumberedService(db_session).register_serial(
        tenant_id=TENANT_ID,
        item_id=item["id"],
        serial_number="A01",
        ownership="CONSIGNED" if case == "consigned" else "OWNED",
    )
    await _publish(client, item["id"])
    po = await _po(db_session, seeded, lines=[{"item_id": item["id"], "qty_ordered": 1, "unit_price": 4}])
    login("procurement.receipt.write", "procurement.receipt.post")
    detail = {"bin_id": seeded["receiving_bin"], "serial_id": str(serial["id"]), "qty_received": 1}
    line = {
        "item_id": str(item["id"]),
        "purchase_order_line_id": po["lines"][0]["id"],
        "qty_received": 1,
        "details": [detail],
    }
    body = {"purchase_order_id": po["id"], "lines": [line]}
    if case == "consigned":
        await _post(client, "item-receipts", body, 422)
    else:
        if case == "numbering_off_post":
            receipt = await _post(client, "item-receipts", body, 201)
            path = f"item-receipts/{receipt['id']}"
            await _post(
                client,
                path + "/checks",
                {
                    "version": receipt["version"],
                    "line_id": receipt["lines"][0]["id"],
                    "observations": [{"key": "weight", "value": "11", "unit": "kg"}],
                },
            )
        await db_session.execute(
            text(
                "UPDATE platform.feature_flag SET is_enabled=false WHERE tenant_id=:tenant "
                "AND flag_key='inventory.numbered.enabled'"
            ),
            {"tenant": TENANT_ID},
        )
        if case == "numbering_off_post":
            result = await _post(client, path + "/post", {}, 409)
        else:
            result = await _post(client, "item-receipts", body, 409)
        assert result["code"] == "NUMBERING_DISABLED"
    assert Decimal(await balance_on_hand(db_session, item["id"])) == 0
