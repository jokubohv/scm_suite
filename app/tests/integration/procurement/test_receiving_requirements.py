"""A configured item gets the version approved for its PO. Unconfigured orders stay unchanged."""

from uuid import uuid4

import pytest

from app.api.deps import token_service
from app.tests.integration.procurement.test_p2p_flow import _create_po, _receipt, _submit_and_approve

pytestmark = pytest.mark.integration


def manager(world):
    token, _ = token_service().issue_access_token(
        identity_id=str(world["identity_id"]),
        app_user_id=str(world["app_user_id"]),
        tenant_id=str(world["tenant_id"]),
        token_version=0,
        scopes=[*world["scopes"], "procurement.receiving.manage", "manufacturing.compat.manage"],
    )
    return {"Authorization": f"Bearer {token}", "Idempotency-Key": str(uuid4())}


async def publish(client, world, requirements, revision=0):
    path = f"/api/v1/items/{world['item_id']}/receiving-requirements"
    body = {"revision": revision, **requirements}
    preview = await client.post(path + "/preview", json=body, headers=manager(world))
    assert preview.status_code == 200, preview.text
    body["preview"] = preview.json()["preview"]
    res = await client.post(path + "/publish", json=body, headers=manager(world))
    assert res.status_code == 200, res.text
    return res.json()


async def approved(client, world, auto=True):
    po = await _create_po(client, world, qty=3)
    if auto:
        return await _submit_and_approve(client, world, po["id"])
    path = f"/api/v1/purchase-orders/{po['id']}"
    result = await client.post(path + "/approve", headers=world["headers"], json={})
    assert result.status_code == 200, result.text
    return (await client.get(path, headers=world["headers"])).json()


async def test_policy_is_opt_in_and_frozen_on_both_approval_paths(client, world):
    legacy = await approved(client, world)
    path = f"/api/v1/items/{world['item_id']}/receiving-requirements"
    rules = {"checks": [{"key": "power", "unit": "W", "minimum": "475", "maximum": "525"}]}
    denied = await client.post(path + "/preview", headers=world["headers"], json={"revision": 0, **rules})
    assert denied.status_code == 403, denied.text
    first = await publish(client, world, rules)
    assert first["revision"] == 1
    auto = await approved(client, world)
    manual = await approved(client, world, False)
    rules["checks"][0]["maximum"] = "520"
    assert (await publish(client, world, rules, 1))["revision"] == 2
    stale = await client.post(path + "/preview", headers=manager(world), json={"revision": 1, **rules})
    assert stale.status_code == 409
    later = await approved(client, world)
    for po, version, upper in [(auto, 1, "525"), (manual, 1, "525"), (later, 2, "520")]:
        result = await client.get(
            f"/api/v1/purchase-orders/{po['id']}/receiving-requirements", headers=world["headers"]
        )
        assert result.status_code == 200, result.text
        snapshot = result.json()["lines"][po["lines"][0]["id"]]
        assert snapshot["revision"] == version
        assert snapshot["checks"][0]["maximum"] == upper
    assert (await _receipt(client, world, legacy, 1))["status"] == "POSTED"


async def test_raw_ledger_cannot_bypass_receiving(client, procurement_app, world):
    from app.api.routers.inventory_ledger import router as ledger
    from app.tests.integration.inventory_ledger.test_ledger_api import _movement, _post

    procurement_app.include_router(ledger)
    await publish(client, world, {"checks": [{"key": "color", "expected": "blue"}]})
    token, _ = token_service().issue_access_token(
        identity_id=str(world["identity_id"]),
        app_user_id=str(world["app_user_id"]),
        tenant_id=str(world["tenant_id"]),
        token_version=0,
        scopes=["inventory.transaction.post", "inventory.transaction.reverse"],
    )
    raw = {**world, "headers": {"Authorization": f"Bearer {token}"}}
    bypass = await _post(
        client, raw, [_movement(world, "1", movement_type="RECEIPT")], key=str(uuid4()), posting_type="T-01"
    )
    assert bypass.status_code == 409 and bypass.json()["code"] == "CONTROLLED_RECEIPT", bypass.text
    po = await approved(client, world)
    receipt = await _receipt(client, world, po, 1, post=False)
    path = f"/api/v1/item-receipts/{receipt['id']}"
    data = {
        "version": receipt["version"],
        "line_id": receipt["lines"][0]["id"],
        "observations": [{"key": "color", "value": "blue"}],
    }
    saved = await client.post(
        path + "/checks", json=data, headers={**world["headers"], "Idempotency-Key": str(uuid4())}
    )
    assert saved.status_code == 200, saved.text
    res = await client.post(path + "/post", json={}, headers=world["headers"])
    assert res.status_code == 200, res.text
    reverse = await client.post(
        f"/api/v1/inventory-transactions/{res.json()['posted_transaction_id']}/reverse",
        json={"reason": "bypass"},
        headers={**raw["headers"], "Idempotency-Key": str(uuid4())},
    )
    assert reverse.status_code == 409 and reverse.json()["code"] == "CONTROLLED_RECEIPT", reverse.text


async def test_inherited_spec_is_revalidated_then_frozen(client, procurement_app, world, db_session):
    from app.api.routers.manufacturing import router
    from app.modules.item_master.service import ItemMasterService
    from app.tests.integration.manufacturing.test_attribute_libraries import cpu, install
    from app.tests.integration.procurement.test_receiving_evidence import _enable

    procurement_app.include_router(router)
    world["scopes"] = world["scopes"] | {"manufacturing.read", "manufacturing.write"}
    await _enable(db_session, client, world, "manufacturing.enabled")
    catalog = ItemMasterService(db_session, world["tenant_id"])
    parent = await catalog.create_category({"code": "PROCESSORS"})
    child = await catalog.create_category({"code": "SERVER_CPU", "parent_id": parent["id"]})
    await catalog.patch_item(world["item_id"], {"item_category_id": child["id"]})
    await install(client, world, cpu(parent["id"]))

    async def save(socket):
        result = await client.put(
            f"/api/v1/items/{world['item_id']}/compat-attributes",
            json={"values": [{"attribute_code": "server_socket", "value": socket}]},
        )
        assert result.status_code == 200, result.text

    await save("SP5")
    published = await publish(client, world, {"attribute_codes": ["server_socket"]})
    assert published["policy"]["checks"][0]["expected"] == "SP5"
    order = await approved(client, world)
    await save("AM5")
    draft = await _create_po(client, world)
    stale = await client.post(f"/api/v1/purchase-orders/{draft['id']}/approve", json={})
    assert stale.status_code == 409 and stale.json()["code"] == "STALE_RECEIVING_POLICY", stale.text
    receipt = await _receipt(client, world, order, 1, post=False)
    state = await client.get(f"/api/v1/item-receipts/{receipt['id']}/checks")
    assert state.status_code == 200, state.text
    assert state.json()["checks"][0]["expected"]["expected"] == "SP5"


async def test_pending_standalone_count_survives_first_publication(client, world):
    body = {
        "vendor_id": str(world["vendor_id"]),
        "receipt_type": "STANDALONE",
        "deferred_posting": True,
        "location_id": str(world["location_id"]),
        "received_at": "2026-10-23T10:00:00Z",
        "lines": [
            {
                "item_id": str(world["item_id"]),
                "qty_received": 1,
                "unit_cost": "4",
                "inventory_status_id": str(world["status_id"]),
            }
        ],
    }
    path = "/api/v1/item-receipts"
    old = await client.post(path, headers=world["headers"], json=body)
    assert old.status_code == 201, old.text
    await publish(client, world, {"checks": [{"key": "color", "expected": "blue"}]})
    posted = await client.post(f"{path}/{old.json()['id']}/post", headers=world["headers"], json={})
    assert posted.status_code == 200, posted.text
    assert (await client.post(path, headers=world["headers"], json=body)).status_code == 422


async def test_special_order_receipt_has_same_controls(client, world):
    await publish(client, world, {"checks": [{"key": "color", "expected": "blue"}]})
    po = await _create_po(client, world, po_type="SPECIAL_ORDER", external="ORDER-40")
    approved_po = await _submit_and_approve(client, world, po["id"])
    receipt = await _receipt(client, world, approved_po, 1, post=False)
    post = await client.post(f"/api/v1/item-receipts/{receipt['id']}/post", headers=world["headers"], json={})
    assert post.status_code == 409 and post.json()["code"] == "RECEIPT_CHECKS_PENDING", post.text


async def test_raw_adjustment_cannot_claim_controlled_reversal(client, procurement_app, world):
    from app.api.routers.inventory_ledger import router as ledger
    from app.tests.integration.inventory_ledger.test_ledger_api import _movement, _post

    procurement_app.include_router(ledger)
    await publish(client, world, {"checks": [{"key": "color", "expected": "blue"}]})
    receipt = await _receipt(client, world, await approved(client, world), 1, post=False)
    path = f"/api/v1/item-receipts/{receipt['id']}"
    payload = {
        "line_id": receipt["lines"][0]["id"],
        "version": receipt["version"],
        "observations": [{"key": "color", "value": "blue"}],
    }
    checked = await client.post(path + "/checks", headers=world["headers"], json=payload)
    assert checked.status_code == 200, checked.text
    posted = await client.post(path + "/post", headers=world["headers"], json={})
    assert posted.status_code == 200, posted.text
    token, _ = token_service().issue_access_token(
        identity_id=str(world["identity_id"]),
        app_user_id=str(world["app_user_id"]),
        tenant_id=str(world["tenant_id"]),
        token_version=0,
        scopes=["inventory.transaction.post", "inventory.transaction.reverse"],
    )
    raw = {**world, "headers": {"Authorization": f"Bearer {token}"}}
    invalid = await client.post(
        "/api/v1/inventory-transactions/bad-id/reverse",
        headers={**raw["headers"], "Idempotency-Key": str(uuid4())},
        json={"reason": "invalid"},
    )
    assert invalid.status_code == 422, invalid.text
    target = posted.json()["posted_transaction_id"]
    forged = await _post(client, raw, [_movement(world, "-1")], key=str(uuid4()), reversal_of_transaction_id=target)
    assert forged.status_code == 409 and forged.json()["code"] == "CONTROLLED_RECEIPT", forged.text


@pytest.mark.parametrize(
    ("method", "path", "grant"),
    [
        ("GET", "items/{id}/receiving-requirements", "procurement.receiving.manage"),
        ("GET", "supplier-integrations/purchase-orders/{id}/fulfillment", "procurement.po.read"),
        ("POST", "supplier-integrations/purchase-orders/{id}/packages", "wms.receive"),
    ],
)
async def test_linked_records_require_their_own_grant(client, world, method, path, grant):
    token, _ = token_service().issue_access_token(
        identity_id=str(world["identity_id"]),
        app_user_id=str(world["app_user_id"]),
        tenant_id=str(world["tenant_id"]),
        token_version=0,
        scopes=[grant],
    )
    response = await client.request(
        method,
        "/api/v1/" + path.format(id=world["item_id"]),
        headers={"Authorization": f"Bearer {token}", "Idempotency-Key": str(uuid4())},
    )
    assert response.status_code == 403, response.text


@pytest.mark.parametrize("other_item", [False, True])
async def test_adjustment_cannot_claim_pending_receipt(client, procurement_app, world, db_session, other_item):
    from app.api.routers.inventory_ledger import router as ledger
    from app.modules.item_master.service import ItemMasterService
    from app.tests.integration.inventory_ledger.test_ledger_api import _movement, _post

    procurement_app.include_router(ledger)
    await publish(client, world, {"checks": [{"key": "color", "expected": "blue"}]})
    receipt = await _receipt(client, world, await approved(client, world), 1, post=False)
    token, _ = token_service().issue_access_token(
        identity_id=str(world["identity_id"]),
        app_user_id=str(world["app_user_id"]),
        tenant_id=str(world["tenant_id"]),
        token_version=0,
        scopes=["inventory.transaction.post"],
    )
    raw = {**world, "headers": {"Authorization": f"Bearer {token}"}}
    if other_item:
        item = await ItemMasterService(db_session, world["tenant_id"]).create_item(
            {"item_number": "OTHER", "item_type_code": "INVENTORY"}
        )
        raw["item_id"] = item["id"]
    forged = await _post(
        client,
        raw,
        [_movement(raw, "1")],
        key=str(uuid4()),
        source_doc_id=receipt["id"],
        source_doc_type=" ITEM_RECEIPT ",
    )
    assert forged.status_code == 409 and forged.json()["code"] == "CONTROLLED_RECEIPT", forged.text


async def test_mixed_destinations_require_separate_counts(client, world, db_session):
    from app.tests.integration.procurement.conftest import _insert_location
    from app.tests.integration.procurement.test_p2p_flow import _po_payload

    await publish(client, world, {"checks": [{"key": "color", "expected": "blue"}]})
    second = await _insert_location(db_session, world["tenant_id"], code="WH2")
    order = _po_payload(world, qty=1)
    order["lines"].append({**order["lines"][0], "ship_to_location_id": str(second)})
    po = await world["service"].create_purchase_order(order, actor_id=world["app_user_id"])
    po = await _submit_and_approve(client, world, po["id"])
    lines = [
        {"purchase_order_line_id": line["id"], "item_id": str(world["item_id"]), "qty_received": 1}
        for line in po["lines"]
    ]
    count = await client.post(
        "/api/v1/item-receipts", headers=world["headers"], json={"purchase_order_id": po["id"], "lines": lines}
    )
    assert count.status_code == 422 and count.json()["code"] == "MIXED_RECEIPT_DESTINATIONS", count.text
    for line in lines:
        result = await client.post(
            "/api/v1/item-receipts", headers=world["headers"], json={"purchase_order_id": po["id"], "lines": [line]}
        )
        assert result.status_code == 201, result.text
