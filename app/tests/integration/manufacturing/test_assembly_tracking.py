"""Physical assembly output follows the same numbering policy as a purchased unit."""

from uuid import uuid4

import pytest
from sqlalchemy import text

from app.modules.item_master.service import ItemMasterService
from app.modules.traceability_numbered.service import NumberedService
from app.tests.integration.manufacturing.test_assembly_posting_provenance import _activate_bom
from app.tests.integration.manufacturing.test_wip_close_real_ledger import _live, _seed_component_stock

pytestmark = pytest.mark.integration


async def _setup(live, mode, *, outsourced=False):
    db, world = live.db_session, live.world
    tenant = world["tenant_id"]
    for flag in ("inventory.numbered.enabled", "procurement.p2p.enabled"):
        await db.execute(
            text(
                "INSERT INTO platform.feature_flag(id,tenant_id,flag_key,is_enabled,source) "
                "VALUES(:id,:tenant,:flag,true,'TEST')"
            ),
            {"id": uuid4(), "tenant": tenant, "flag": flag},
        )
    items = ItemMasterService(db, tenant)
    item = await items.create_item(
        {
            "item_number": "SERVER",
            "display_name": "Server",
            "item_type_code": "OUTSOURCED" if outsourced else "ASSEMBLY",
            "inventory": {"assembly_tracking_mode": mode},
        }
    )
    assembly = await live.service.create_assembly_item(
        {
            "item_id": item["id"],
            "assembly_type": "OUTSOURCED" if outsourced else "STANDARD",
            "is_outsourced": outsourced,
        }
    )
    world["assembly_item_id"] = assembly["id"]
    await _activate_bom(live)
    await _seed_component_stock(live, qty="4")
    return item


@pytest.mark.parametrize("mode", ["SERIAL", "LOT", "BOTH"])
async def test_tracked_build_output_and_reversal(db_session, mode):
    async with await _live(db_session) as live:
        item = await _setup(live, mode)
        tenant = live.world["tenant_id"]
        numbered = NumberedService(db_session)
        refs = {"tenant_id": tenant, "item_id": item["id"]}
        lot = await numbered.register_lot(**refs, lot_number="BATCH") if mode != "SERIAL" else None
        serials = (
            []
            if mode == "LOT"
            else [(await numbered.register_serial(**refs, serial_number=code))["id"] for code in ("SN1", "SN2")]
        )
        payload = {
            "assembly_item_id": live.world["assembly_item_id"],
            "qty_built": "2",
            "lot_id": lot["id"] if lot else None,
            "serial_ids": serials,
        }
        build = await live.service.create_build(payload)
        posted = await live.client.post(f"/api/v1/assembly-builds/{build['id']}/post", headers=live.headers)
        assert posted.status_code == 200, posted.text
        rows = (
            await db_session.execute(
                text(
                    "SELECT serial_id, lot_id, qty_on_hand FROM inventory_ledger.inventory_balance "
                    "WHERE tenant_id=:tenant_id AND item_id=:item_id"
                ),
                refs,
            )
        ).all()
        assert sum(row.qty_on_hand for row in rows) == 2
        assert {str(row.serial_id) for row in rows} == (set(map(str, serials)) or {"None"})
        assert {str(row.lot_id) for row in rows} == {str(payload["lot_id"])}
        reversed_build = await live.service.reverse_build(build["id"])
        assert reversed_build["status"] == "REVERSED"
        assert not await db_session.scalar(
            text(
                "SELECT sum(abs(qty_on_hand)) FROM inventory_ledger.inventory_balance "
                "WHERE tenant_id=:tenant_id AND item_id=:item_id"
            ),
            refs,
        )
        for serial in serials:
            history = await numbered.serial_history(tenant, serial)
            assert [h["event"] for h in history] == ["RETURNED", "RECEIVED"]


@pytest.mark.parametrize("consolidated", [False, True])
async def test_outsourced_operation_validates_charge_and_posts_once(db_session, consolidated):
    async with await _live(db_session) as live:
        item = await _setup(live, "SERIAL", outsourced=True)
        world = live.world
        tenant = world["tenant_id"]
        procurement = live.service.procurement.service
        vendor = await procurement.create_vendor(
            {"vendor_number": "CONTRACT", "name": "Factory", "currency_code": "USD"}
        )
        operation = await live.service.create_outsourced_operation(
            {
                "vendor_id": vendor["id"],
                "operation_code": "EXT",
                "assembly_item_id": world["assembly_item_id"],
                "component_location_id": world["location_id"],
                "qty_ordered": 1,
            }
        )
        path = f"/api/v1/outsourced-operations/{operation['id']}"
        rejected = await live.client.post(
            path + "/create-po", json={"charge_item_id": item["id"]}, headers=live.headers
        )
        assert rejected.status_code == 422, rejected.text
        charge = await ItemMasterService(db_session, tenant).create_item(
            {"item_type_code": "SERVICE", "item_number": "BUILD", "display_name": "Build service"}
        )
        purchase = {"charge_item_id": charge["id"], "unit_price": "2"}
        if consolidated:
            await live.service.create_outsourced_operation(
                {
                    "vendor_id": vendor["id"],
                    "operation_code": "EXT2",
                    "assembly_item_id": world["assembly_item_id"],
                    "component_location_id": world["location_id"],
                    "qty_ordered": 2,
                }
            )
            po = await live.service.consolidate_outsourced_operations({**purchase, "vendor_id": vendor["id"]})
            assert po["consolidated_operations"] == 2
        else:
            po = await live.service.create_outsourced_po(operation["id"], purchase)
        await procurement.approve_purchase_order(
            po["purchase_order"]["purchase_order_id"], actor_id=str(world["app_user_id"])
        )
        from app.modules.procurement.errors import InvalidStateTransition

        with pytest.raises(InvalidStateTransition, match="manufacturing operation"):
            await procurement.create_receipt(
                {
                    "purchase_order_id": po["purchase_order"]["purchase_order_id"],
                    "lines": [{"item_id": item["id"], "qty_received": "1"}],
                }
            )
        serial = await NumberedService(db_session).register_serial(
            tenant_id=tenant, item_id=item["id"], serial_number="OUT"
        )
        body = {"qty_received": "1", "serial_ids": [serial["id"]]}
        posted = await live.client.post(path + "/receive", json=body, headers=live.headers)
        assert posted.status_code == 200, posted.text
        retry = await live.client.post(path + "/receive", json=body, headers=live.headers)
        assert retry.status_code in (409, 422), retry.text
        assert (
            await db_session.scalar(
                text(
                    "SELECT sum(qty_on_hand) FROM inventory_ledger.inventory_balance WHERE tenant_id=:tenant "
                    "AND item_id=:item AND serial_id=:serial"
                ),
                {"tenant": tenant, "item": item["id"], "serial": serial["id"]},
            )
            == 1
        )
        assert (
            await db_session.scalar(
                text(
                    "SELECT sum(qty_on_hand) FROM inventory_ledger.inventory_balance WHERE tenant_id=:tenant "
                    "AND item_id=:item"
                ),
                {"tenant": tenant, "item": world["component_item_id"]},
            )
            == 3
        )


async def test_tracked_assembly_rejects_incomplete_and_repeated_identities(db_session):
    from app.modules.inventory_ledger.errors import ValidationFailed
    from app.modules.inventory_ledger.facade import PostingPort
    from app.modules.item_master.errors import ItemMasterError

    async with await _live(db_session) as live:
        item = await _setup(live, "BOTH")
        world = live.world
        tenant = world["tenant_id"]
        numbered = NumberedService(db_session)
        serial = await numbered.register_serial(tenant_id=tenant, item_id=item["id"], serial_number="ONE")
        lot = await numbered.register_lot(tenant_id=tenant, item_id=item["id"], lot_number="A")
        posting = PostingPort(db_session, tenant)
        movement = {
            "item_id": item["id"],
            "movement_type": "RECEIPT",
            "location_id": world["location_id"],
            "inventory_status_id": world["status_id"],
            "qty": 1,
            "serial_id": serial["id"],
        }

        async def receive(*lines):
            return await posting.post_receipt(
                source_doc_type="ITEM_RECEIPT",
                source_doc_id=uuid4(),
                idempotency_key=str(uuid4()),
                transaction_date="2026-01-15",
                movements=list(lines),
            )

        with pytest.raises(ValidationFailed):
            await receive(movement)
        movement["lot_id"] = lot["id"]
        with pytest.raises(ValidationFailed):
            await receive({**movement, "item_id": world["component_item_id"]})
        with pytest.raises(ValidationFailed):
            await receive(movement, movement)
        await receive(movement)
        with pytest.raises(ValidationFailed):
            await receive(movement)
        with pytest.raises(ItemMasterError, match="fixed on creation"):
            await ItemMasterService(db_session, tenant).upsert_extension(
                item["id"], "inventory", {"assembly_tracking_mode": "LOT"}
            )


async def test_preexisting_untracked_operation_keeps_local_po_and_receives_without_charge_link(db_session):
    async with await _live(db_session) as live:
        item = await _setup(live, "NONE", outsourced=True)
        service, world = live.service, live.world
        procurement = service.procurement.service
        vendor = await procurement.create_vendor({"vendor_number": "OLD", "name": "Legacy", "currency_code": "USD"})
        po = await service.procurement.create_draft_po(
            [{"item_id": world["component_item_id"], "qty_ordered": "1", "unit_price": "1"}],
            vendor["id"],
        )
        po_id = po["purchase_order_id"]
        await procurement.approve_purchase_order(po_id, actor_id=str(world["app_user_id"]))
        # A 0050 row has no manufacturing.operation_charge_line.
        operation = uuid4()
        await db_session.execute(
            text(
                "INSERT INTO manufacturing.outsourced_operation "
                "(id,tenant_id,assembly_item_id,vendor_id,component_location_id,operation_code,qty_ordered,status,purchase_order_id) "
                "VALUES (:id,:tenant,:assembly,:vendor,:location,'OLD',1,'IN_PROCESS',:po)"
            ),
            {
                "id": operation,
                "tenant": world["tenant_id"],
                "assembly": world["assembly_item_id"],
                "vendor": vendor["id"],
                "location": world["location_id"],
                "po": po_id,
            },
        )
        assert (await procurement.require_receivable_po(po_id))["status"] == "APPROVED"
        result = await service.receive_outsourced_operation(operation, {"qty_received": "1"})
        assert result["build"]["status"] == "POSTED"
        assert (
            await db_session.scalar(
                text(
                    "SELECT sum(qty_on_hand) FROM inventory_ledger.inventory_balance WHERE tenant_id=:tenant AND item_id=:item"
                ),
                {"tenant": world["tenant_id"], "item": item["id"]},
            )
            == 1
        )


async def test_untracked_service_orders_keep_legacy_charge_choices_unless_opted_in(db_session):
    from app.modules.manufacturing.errors import PolicyViolation

    async with await _live(db_session) as live:
        await _setup(live, "NONE", outsourced=True)
        service, world = live.service, live.world
        vendor = await service.procurement.service.create_vendor(
            {"vendor_number": "LEGACY", "name": "Legacy", "currency_code": "USD"}
        )
        base = {
            "vendor_id": vendor["id"],
            "component_location_id": world["location_id"],
            "qty_ordered": 1,
            "assembly_item_id": world["assembly_item_id"],
        }
        operation = await service.create_outsourced_operation({**base, "operation_code": "SINGLE"})
        stock_charge = {"charge_item_id": world["component_item_id"]}
        po = await service.create_outsourced_po(operation["id"], stock_charge)
        assert (await service.procurement.get_po(po["purchase_order"]["purchase_order_id"]))["status"] == "DRAFT"
        await service.create_outsourced_operation({**base, "operation_code": "BATCH", "status": "ORDERED"})
        args = {**stock_charge, "vendor_id": vendor["id"]}
        batch = await service.consolidate_outsourced_operations(args)
        assert batch["consolidated_operations"] == 1
        assert not await db_session.scalar(
            text("SELECT 1 FROM manufacturing.operation_charge_line WHERE tenant_id=:tenant"),
            {"tenant": world["tenant_id"]},
        )
        tracked = await ItemMasterService(db_session, world["tenant_id"]).create_item(
            {"item_number": "TRACKED", "item_type_code": "OUTSOURCED", "inventory": {"assembly_tracking_mode": "LOT"}}
        )
        extension = await service.create_assembly_item(
            {"item_id": tracked["id"], "assembly_type": "OUTSOURCED", "is_outsourced": True}
        )
        await service.create_outsourced_operation({**base, "operation_code": "OLD"})
        await service.create_outsourced_operation(
            {**base, "operation_code": "NEW", "assembly_item_id": extension["id"]}
        )
        with pytest.raises(PolicyViolation, match="separately"):
            await service.consolidate_outsourced_operations(args)
