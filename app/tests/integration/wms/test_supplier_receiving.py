"""Supplier packages are evidence of expected goods only. Receipt posting owns inventory."""

from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import text

from app.modules.item_master.service import ItemMasterService
from app.modules.procurement.errors import InvalidStateTransition, NotFound, QuantityExceedsOrder, ValidationFailed
from app.modules.procurement.service import ProcurementService
from app.modules.traceability_numbered.service import NumberedService
from app.tests.integration.wms.conftest import TENANT_ID, balance_on_hand, idem, seed_flag

pytestmark = pytest.mark.integration


async def _po(db_session, seeded, *, lines=None, submit=True):
    procurement = ProcurementService(db_session, seeded["tenant_id"])
    po = await procurement.create_purchase_order(
        {
            "vendor_id": seeded["vendor_id"],
            "ship_to_location_id": seeded["location_id"],
            "lines": lines or [{"item_id": seeded["item_id"], "qty_ordered": 100, "unit_price": "3.5"}],
        },
        actor_id=seeded["app_user_id"],
    )
    if submit:
        decision = await procurement.submit_purchase_order(po["id"], actor_id=seeded["app_user_id"])
        assert decision["status"] == "APPROVED"
    return po


async def _post(client, path, payload=None, expected=200):
    response = await client.post("/api/v1/" + path, json=payload, headers=idem())
    assert response.status_code == expected, response.text
    return response.json()


async def _count(client, shipment_id, qty, *, deferred=False):
    order = await _post(
        client, "receiving-orders", {"inbound_shipment_id": str(shipment_id), "deferred_posting": deferred}, 201
    )
    return await _post(
        client,
        f"receiving-orders/{order['id']}/complete",
        {"lines": [{"line_number": 1, "qty_received": qty}], "generate_putaway": False},
    )


def _plan(seeded, po, package_id, qty):
    from app.modules.procurement.supplier_receiving import InboundPlan

    return InboundPlan.model_validate(
        {
            "location_id": seeded["location_id"],
            "package_id": package_id,
            "carrier_code": "UPS",
            "tracking_number": "ONE-WAYBILL",
            "in_transit": True,
            "lines": [{"purchase_order_line_id": po["lines"][0]["id"], "qty_expected": qty}],
        }
    )


async def test_split_packages_count_post_replay_reverse(client, db_session, seeded, wms_app):
    from app.api.deps import get_current_principal, token_service
    from app.api.routers.procurement import router
    from app.modules.procurement.supplier_receiving import Fulfillment, fulfillment, prepare_inbound

    po = await _po(db_session, seeded)
    args = (db_session, seeded["tenant_id"], po["id"])
    actor = seeded["app_user_id"]
    base = f"/api/v1/supplier-integrations/purchase-orders/{po['id']}"
    wms_app.include_router(router)
    del wms_app.dependency_overrides[get_current_principal]

    def login(*scopes):
        token, _ = token_service().issue_access_token(
            identity_id=seeded["identity_id"],
            app_user_id=actor,
            tenant_id=seeded["tenant_id"],
            token_version=0,
            scopes=frozenset({"procurement.po.read", "procurement.receipt.read", *scopes}),
        )
        client.headers["Authorization"] = f"Bearer {token}"

    async def read_view():
        response = await client.get(base + "/fulfillment")
        assert response.status_code == 200, response.text
        return Fulfillment.model_validate(response.json())

    plan = _plan(seeded, po, "BOARD-1", 60).model_dump(mode="json")
    login()
    assert (await client.post(base + "/packages", json=plan, headers=idem())).status_code == 403
    login("wms.receive", "wms.read", "procurement.receipt.post")
    # An ordinary WMS request cannot impersonate a verified supplier package.
    await _post(
        client,
        "inbound-shipments",
        {
            "purchase_order_id": po["id"],
            "location_id": seeded["location_id"],
            "shipment_number": "SI:PHYSICAL:BOARD-1",
            "lines": [
                {"purchase_order_line_id": po["lines"][0]["id"], "item_id": seeded["item_id"], "qty_expected": 120}
            ],
        },
        422,
    )
    key = idem()
    response = await client.post(base + "/packages", json=plan, headers=key)
    assert response.status_code == 201, response.text
    first = response.json()
    assert first["package_id"] == "BOARD-1"
    second = await _post(
        client,
        f"supplier-integrations/purchase-orders/{po['id']}/packages",
        _plan(seeded, po, "BOARD-2", 40).model_dump(mode="json"),
        201,
    )
    await _post(client, f"inbound-shipments/{first['id']}/arrive")
    assert Decimal(await balance_on_hand(db_session, seeded["item_id"])) == 0

    count = await _count(client, first["id"], 58, deferred=True)
    view = await read_view()
    assert len(view.packages) == 2
    line = view.lines[0]
    assert (line.ordered, line.counted_deferred, line.posted, line.short, line.in_transit) == (100, 58, 0, 2, 40)
    assert (line.open, line.remaining_to_count) == (100, 42)
    assert view.receipts[0].status == "PENDING_POSTING"
    assert Decimal(await balance_on_hand(db_session, seeded["item_id"])) == 0

    with pytest.raises(QuantityExceedsOrder):
        async with db_session.begin_nested():
            await prepare_inbound(*args, _plan(seeded, po, "BOARD-3", 3), actor, uuid4().hex)
    await _post(client, f"item-receipts/{count['item_receipt']['id']}/post", {})
    line = (await read_view()).lines[0]
    assert (line.posted, line.counted_deferred, line.open, line.remaining_to_count) == (58, 0, 42, 42)
    await _count(client, second["id"], 40)
    replay = await client.post(base + "/packages", json=plan, headers=key)
    assert replay.status_code == 201 and replay.json() == first
    view = await read_view()
    assert len(view.packages) == len(view.receipts) == 2
    assert (view.lines[0].posted, view.lines[0].open, view.lines[0].short) == (98, 2, 2)
    assert Decimal(await balance_on_hand(db_session, seeded["item_id"])) == 98

    await _post(client, f"receiving-orders/{count['id']}/reverse-receipt", {"reason": "mistaken count"})
    view = await read_view()
    assert {receipt.status for receipt in view.receipts} == {"POSTED", "REVERSED"}
    assert (view.lines[0].posted, view.lines[0].open, view.lines[0].remaining_to_count) == (40, 60, 60)
    assert Decimal(await balance_on_hand(db_session, seeded["item_id"])) == 40
    with pytest.raises(NotFound):
        await fulfillment(db_session, str(uuid4()), po["id"])


async def test_manual_packages_require_approved_matching_destination_and_unique_package(db_session, seeded):
    from app.modules.procurement.supplier_receiving import prepare_inbound

    po = await _po(db_session, seeded, submit=False)
    plan = _plan(seeded, po, "BOX", 12)
    args = (db_session, seeded["tenant_id"], po["id"])
    actor = seeded["app_user_id"]
    with pytest.raises(InvalidStateTransition):
        async with db_session.begin_nested():
            await prepare_inbound(*args, plan, actor, uuid4().hex)
    await ProcurementService(db_session, seeded["tenant_id"]).submit_purchase_order(po["id"], actor_id=actor)
    with pytest.raises(ValidationFailed):
        async with db_session.begin_nested():
            await prepare_inbound(*args, plan.model_copy(update={"location_id": uuid4()}), actor, uuid4().hex)
    await prepare_inbound(*args, plan, actor, uuid4().hex)
    with pytest.raises(InvalidStateTransition):
        async with db_session.begin_nested():
            await prepare_inbound(*args, _plan(seeded, po, "BOX", 20), actor, uuid4().hex)


async def test_non_wms_pending_receipt_reserves_po_capacity(db_session, seeded):
    await db_session.execute(text("UPDATE wms.warehouse SET is_wms_enabled=false WHERE tenant_id=:t"), {"t": TENANT_ID})
    po = await _po(db_session, seeded)
    procurement = ProcurementService(db_session, seeded["tenant_id"])
    payload = {
        "purchase_order_id": po["id"],
        "deferred_posting": True,
        "lines": [
            {
                "item_id": seeded["item_id"],
                "purchase_order_line_id": po["lines"][0]["id"],
                "qty_received": 60,
                "unit_cost": "3.5",
                "details": [{"bin_id": seeded["receiving_bin"]}],
            }
        ],
    }
    receipt = await procurement.create_receipt(payload)
    with pytest.raises(QuantityExceedsOrder):
        async with db_session.begin_nested():
            await procurement.create_receipt(payload)
    from app.modules.procurement.supplier_receiving import fulfillment, prepare_inbound

    args = (db_session, seeded["tenant_id"], po["id"])
    with pytest.raises(InvalidStateTransition):
        async with db_session.begin_nested():
            await prepare_inbound(*args, _plan(seeded, po, "BOX", 10), seeded["app_user_id"], uuid4().hex)
    assert (await fulfillment(*args)).lines[0].remaining_to_count == 40
    await procurement.post_receipt(receipt["id"])
    view = await fulfillment(*args)
    assert not view.packages
    assert (view.lines[0].posted, view.lines[0].open) == (60, 40)
    assert Decimal(await balance_on_hand(db_session, seeded["item_id"])) == 60


async def test_partial_wms_count_preserves_original_line_and_serials(client, db_session, seeded):
    await seed_flag(db_session, TENANT_ID, "inventory.numbered.enabled")
    item = await ItemMasterService(db_session, TENANT_ID).create_item(
        {"item_number": "TRACKED-BOARD", "item_type_code": "SERIALIZED"}
    )
    numbered = NumberedService(db_session)
    serials = [
        str((await numbered.register_serial(tenant_id=TENANT_ID, item_id=item["id"], serial_number=sn))["id"])
        for sn in ("BOARD-0001", "BOARD-0002")
    ]
    po = await _po(
        db_session,
        seeded,
        lines=[
            {"item_id": seeded["item_id"], "qty_ordered": 4, "unit_price": 1},
            {"item_id": item["id"], "qty_ordered": 2, "unit_price": 4, "uom_id": item["base_uom_id"]},
        ],
    )
    shipment = await _post(
        client,
        "inbound-shipments",
        {
            "purchase_order_id": po["id"],
            "location_id": seeded["location_id"],
            "vendor_id": seeded["vendor_id"],
            "lines": [
                {
                    "purchase_order_line_id": line["id"],
                    "item_id": line["item_id"],
                    "uom_id": line["uom_id"],
                    "qty_expected": line["qty_ordered"],
                    "unit_cost": line["unit_price"],
                }
                for line in po["lines"]
            ],
        },
        201,
    )
    order = await _post(client, "receiving-orders", {"inbound_shipment_id": shipment["id"]}, 201)
    complete = f"receiving-orders/{order['id']}/complete"
    await _post(client, complete, {"lines": [{"line_number": 2, "qty_received": 2}], "generate_putaway": False}, 422)
    counted = await _post(
        client,
        complete,
        {
            "lines": [{"line_number": 2, "qty_received": 2, "serial_ids": serials}],
            "generate_putaway": False,
        },
    )
    assert [Decimal(line["qty_received"]) for line in counted["lines"]] == [0, 2]
    receipt = await ProcurementService(db_session, TENANT_ID).get_receipt(counted["item_receipt"]["id"])
    assert receipt["lines"][0]["uom_id"] == item["base_uom_id"]
    assert {detail["serial_id"] for detail in receipt["lines"][0]["details"]} == set(serials)
    assert Decimal(await balance_on_hand(db_session, item["id"])) == 2


async def test_component_custody_never_becomes_local_inbound(client, db_session, seeded):
    po = await _po(db_session, seeded)
    connection = uuid4()
    await db_session.execute(
        text("""
        INSERT INTO procurement.supplier_connection (id, tenant_id, vendor_id, provider, account_ref, credential_ref)
        VALUES (:id, :tenant, :vendor, 'JLCPCB', 'test', 'opaque')
    """),
        {"id": connection, "tenant": TENANT_ID, "vendor": seeded["vendor_id"]},
    )
    await db_session.execute(
        text("""
        INSERT INTO procurement.supplier_order (id, tenant_id, connection_id, purchase_order_id, selection)
        VALUES (:id, :tenant, :connection, :po, '{}')
    """),
        {"id": uuid4(), "tenant": TENANT_ID, "connection": connection, "po": po["id"]},
    )
    line = {"purchase_order_line_id": po["lines"][0]["id"], "item_id": seeded["item_id"]}
    header = {"purchase_order_id": po["id"], "location_id": seeded["location_id"], "vendor_id": seeded["vendor_id"]}
    await _post(client, "inbound-shipments", {**header, "lines": [{**line, "qty_expected": 100}]}, 409)
    with pytest.raises(InvalidStateTransition):
        await ProcurementService(db_session, TENANT_ID).create_receipt(
            {**header, "lines": [{**line, "qty_received": 100}]},
        )
    from app.modules.procurement.supplier_receiving import fulfillment

    view = await fulfillment(db_session, seeded["tenant_id"], po["id"])
    assert view.external_custody and not view.packages and not view.receipts
    assert view.lines[0].remaining_to_count == 0
    assert Decimal(await balance_on_hand(db_session, seeded["item_id"])) == 0


async def test_second_count_for_same_package_rejected_even_if_po_has_room(client, seeded, db_session):
    from app.modules.procurement.supplier_receiving import prepare_inbound

    po = await _po(db_session, seeded)
    shipment = await prepare_inbound(
        db_session, seeded["tenant_id"], po["id"], _plan(seeded, po, "BOX", 20), seeded["app_user_id"], uuid4().hex
    )
    await _count(client, shipment.id, 20, deferred=True)
    await _post(client, "receiving-orders", {"inbound_shipment_id": str(shipment.id)}, 409)
    assert Decimal(await balance_on_hand(db_session, seeded["item_id"])) == 0
    with pytest.raises(InvalidStateTransition):
        async with db_session.begin_nested():
            await ProcurementService(db_session, TENANT_ID).create_receipt(
                {
                    "purchase_order_id": po["id"],
                    "receipt_type": "INBOUND_SHIPMENT",
                    "lines": [
                        {
                            "purchase_order_line_id": po["lines"][0]["id"],
                            "item_id": seeded["item_id"],
                            "qty_received": 20,
                        }
                    ],
                }
            )


async def test_held_lot_is_visible_without_calling_it_available(client, seeded, db_session):
    from app.modules.procurement.supplier_receiving import fulfillment, prepare_inbound

    await seed_flag(db_session, TENANT_ID, "inventory.numbered.enabled")
    item = await ItemMasterService(db_session, TENANT_ID).create_item(
        {"item_number": "LOT-BOARD", "item_type_code": "LOT_NUMBERED"}
    )
    po = await _po(db_session, seeded, lines=[{"item_id": item["id"], "qty_ordered": 5, "unit_price": 3}])
    args = (db_session, seeded["tenant_id"], po["id"])
    package = await prepare_inbound(*args, _plan(seeded, po, "LOT-BOX", 5), seeded["app_user_id"], uuid4().hex)
    order = await _post(client, "receiving-orders", {"inbound_shipment_id": str(package.id)}, 201)
    lot = await NumberedService(db_session).register_lot(tenant_id=TENANT_ID, item_id=item["id"], lot_number="L-1")
    await _post(
        client,
        f"receiving-orders/{order['id']}/complete",
        {
            "lines": [
                {
                    "line_number": 1,
                    "qty_received": 5,
                    "lot_id": str(lot["id"]),
                    "inventory_status_id": seeded["status_hold"],
                }
            ],
            "generate_putaway": False,
        },
    )
    view = await fulfillment(*args)
    assert view.receipts[0].inventory_status == "HOLD"
    assert view.lines[0].posted_by_status == {"HOLD": 5}
    receipt = await ProcurementService(db_session, TENANT_ID).get_receipt(view.receipts[0].item_receipt_id)
    assert receipt["lines"][0]["details"][0]["lot_id"] == lot["id"]


async def test_legacy_inbound_keeps_its_receiving_path(client, db_session, seeded):
    from app.modules.procurement.supplier_receiving import prepare_inbound

    po = await _po(db_session, seeded)
    legacy = await _post(
        client,
        "inbound-shipments",
        {
            "purchase_order_id": po["id"],
            "location_id": seeded["location_id"],
            "vendor_id": seeded["vendor_id"],
            "lines": [
                {"purchase_order_line_id": po["lines"][0]["id"], "item_id": seeded["item_id"], "qty_expected": 25}
            ],
        },
        201,
    )
    with pytest.raises(InvalidStateTransition):
        async with db_session.begin_nested():
            await prepare_inbound(
                db_session,
                seeded["tenant_id"],
                po["id"],
                _plan(seeded, po, "BOX", 25),
                seeded["app_user_id"],
                uuid4().hex,
            )
    await _count(client, legacy["id"], 25)
    assert Decimal(await balance_on_hand(db_session, seeded["item_id"])) == 25


async def test_package_cannot_change_vendor_at_completion(client, seeded, db_session):
    from app.modules.procurement.supplier_receiving import fulfillment, prepare_inbound

    po = await _po(db_session, seeded)
    args = (db_session, seeded["tenant_id"], po["id"])
    actor = seeded["app_user_id"]
    other = await ProcurementService(db_session, TENANT_ID).create_vendor(
        {"vendor_number": "ALT-1", "name": "Other parts"}, actor_id=actor
    )
    package = await prepare_inbound(*args, _plan(seeded, po, "VENDOR", 5), actor, uuid4().hex)
    order = await _post(client, "receiving-orders", {"inbound_shipment_id": str(package.id)}, 201)
    route = f"receiving-orders/{order['id']}/complete"
    body = {"lines": [{"line_number": 1, "qty_received": 5}], "generate_putaway": False}
    await _post(client, route, {**body, "vendor_id": str(other["id"])}, 422)
    assert not (await fulfillment(*args)).receipts
    assert Decimal(await balance_on_hand(db_session, seeded["item_id"])) == 0
    posted = await _post(client, route, body)
    receipt = await ProcurementService(db_session, TENANT_ID).get_receipt(posted["item_receipt"]["id"])
    assert str(receipt["vendor_id"]) == str(seeded["vendor_id"])
