"""Exercise scheduled and interrupted supplier reads on the live procurement schema."""

from datetime import timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.modules.procurement import supplier_catalog, tables
from app.modules.procurement.supplier_store import SupplierStore, connection, now, offer, order, sync

pytestmark = pytest.mark.integration


@pytest.fixture()
async def linked(world, db_session):
    store = SupplierStore(db_session, str(world["tenant_id"]), str(world["app_user_id"]))
    vendor = world["vendor_id"]
    account = await store.add(
        connection,
        vendor_id=vendor,
        provider="JLCPCB",
        account_ref="one",
        credential_ref="test",
        status="ENABLED",
        tested_at=now(),
        sync_minutes=15,
        next_sync_at=now() - timedelta(minutes=1),
    )
    link = await store.add(tables.item_vendor, vendor_id=vendor, item_id=world["item_id"])
    part = await store.add(
        offer,
        connection_id=account["id"],
        item_vendor_id=link["id"],
        code="C1",
        snapshot={"code": "C1", "model": "MCU", "package": "QFP", "stock": "1"},
        observed_at=now(),
    )
    factory = async_sessionmaker(db_session.bind, expire_on_commit=False, join_transaction_mode="create_savepoint")
    await db_session.commit()
    return store, account, part, factory


async def test_due_sync_reads_linked_offer_and_paginated_holdings_without_stock_effects(linked, monkeypatch):
    from app.modules.procurement.supplier_sync import sync_once

    store, account, part, factory = linked
    calls = []

    class ReadOnly:
        async def parts(self, codes):
            assert not store.db.bind.in_nested_transaction()
            calls.append(codes)
            return [{**part["snapshot"], "stock": "30"}]

        async def balances(self, page, page_size):
            assert not store.db.bind.in_nested_transaction()
            calls.append(page)
            if page == 1:
                return {"items": [{"code": f"C{i + 10}"} for i in range(page_size)], "next_page": 2}
            return {"items": [{"code": "C1", "quantity": "5", "usable": None}], "next_page": None}

    monkeypatch.setattr(supplier_catalog, "adapter", lambda account: ReadOnly())
    assert await sync_once(str(store.tenant), factory)
    assert not await sync_once(str(store.tenant), factory)
    assert calls == [["C1"], 1, 2]
    current = await store.require(connection, account["id"])
    assert current["next_sync_at"] > now() and current["version"] == account["version"]
    refreshed = await store.require(offer, part["id"])
    assert refreshed["snapshot"]["stock"] == "30"
    assert refreshed["private_balance"]["quantity"] == "5"
    assert refreshed["balance_at"] and refreshed["private_balance"]["usable"] is None
    assert (await store.lookup(sync, connection_id=account["id"]))["status"] == "SUCCEEDED"
    for relation in (
        "procurement.purchase_order",
        "procurement.item_receipt",
        "inventory_ledger.inventory_transaction",
    ):
        assert not await store.db.scalar(
            text(f"SELECT count(*) FROM {relation} WHERE tenant_id=:id"), {"id": store.tenant}
        )


@pytest.mark.parametrize("changed", [{"package": "BGA"}, {"brand": "another"}])
async def test_stale_claim_rechecks_identity_and_preserves_linked_snapshot(linked, monkeypatch, changed):
    from app.modules.procurement.supplier_sync import sync_once

    store, account, part, factory = linked
    await store.change(connection, account, next_sync_at=None)
    job = await store.add(
        sync, connection_id=account["id"], operation="OFFERS", status="RUNNING", updated_at=now() - timedelta(hours=1)
    )
    await store.db.commit()

    class Changed:
        async def parts(self, codes):
            return [{**part["snapshot"], **changed, "stock": "999"}]

    monkeypatch.setattr(supplier_catalog, "adapter", lambda account: Changed())
    assert await sync_once(str(store.tenant), factory)
    assert not await sync_once(str(store.tenant), factory)
    failed = await store.require(sync, job["id"])
    assert failed["status"] == "FAILED" and failed["details"]["error"] == "SUPPLIER_IDENTITY_CHANGED"
    assert await store.require(offer, part["id"]) == part


async def test_manual_sync_coalesces_and_honors_pause_during_read(linked, monkeypatch):
    from app.modules.procurement.supplier_sync import queue_sync, sync_once

    store, account, part, factory = linked
    account = await store.change(connection, account, next_sync_at=None)
    job = await queue_sync(store, account["id"], "OFFERS")
    assert (await queue_sync(store, account["id"], "OFFERS"))["id"] == job["id"]
    await store.db.commit()

    class Paused:
        async def parts(self, codes):
            await store.change(connection, account, status="PAUSED")
            await store.db.commit()
            return [{**part["snapshot"], "stock": "999"}]

    monkeypatch.setattr(supplier_catalog, "adapter", lambda account: Paused())
    assert await sync_once(str(store.tenant), factory)
    assert (await store.require(sync, job["id"]))["status"] == "FAILED"
    assert await store.require(offer, part["id"]) == part


async def test_refresh_surfaces_cancelled_or_mismatched_orders_and_keeps_unknown_evidence(linked, monkeypatch):
    from app.modules.procurement.supplier_sync import sync_once

    store, account, _, factory = linked
    await store.change(connection, account, next_sync_at=None)
    await store.add(sync, connection_id=account["id"], operation="ORDERS")
    intents = []
    for number in ("CANCEL", "PRICE", "UNKNOWN"):
        po = await store.add(
            tables.purchase_order,
            vendor_id=account["vendor_id"],
            document_number=number,
            transaction_date=now().date(),
            status="APPROVED",
        )
        intents.append(
            await store.add(
                order,
                connection_id=account["id"],
                purchase_order_id=po["id"],
                batch_number=number,
                status="UNKNOWN" if number == "UNKNOWN" else "ACKNOWLEDGED",
                selection={"lines": [{"code": "C1", "quantity": 5, "unit_price": "2.00"}]},
                outcome={"error": "LOST"} if number == "UNKNOWN" else {"status": "CREATING"},
            )
        )
    await store.db.commit()

    class Orders:
        async def order(self, batch_number):
            assert batch_number != "UNKNOWN"
            return {
                "batch_number": batch_number,
                "status": "CANCELLED" if batch_number == "CANCEL" else "PROCESSING",
                "lines": [
                    {
                        "code": "C1",
                        "quantity": "5",
                        "unit_price": "3.00",
                        "status": "CONFIRMED",
                        "order_status": "CREATED",
                        "order_number": "A1",
                    }
                ],
            }

    monkeypatch.setattr(supplier_catalog, "adapter", lambda account: Orders())
    assert await sync_once(str(store.tenant), factory)
    cancelled, mismatch, unknown = [await store.require(order, row["id"]) for row in intents]
    assert cancelled["status"] == "PARTIAL" and cancelled["outcome"]["status"] == "CANCELLED"
    assert mismatch["status"] == "PARTIAL" and mismatch["outcome"]["error"]
    assert unknown == intents[-1]


async def test_long_sync_checkpoints_between_polls_and_excludes_other_workers(linked, monkeypatch):
    from app.modules.procurement.supplier_sync import queue_sync, sync_once

    store, account, part, factory = linked
    await store.change(connection, account, next_sync_at=None)
    job = await queue_sync(store, account["id"], "BALANCES")
    await store.db.commit()
    pages = []

    class Holdings:
        async def balances(self, page, page_size):
            pages.append(page)
            if page == 1:
                assert not await sync_once(str(store.tenant), factory)
            if page < 10:
                return {
                    "items": [{"code": f"C{page * page_size + i}"} for i in range(page_size)],
                    "next_page": page + 1,
                }
            return {"items": [{"code": "C1", "quantity": "18"}], "next_page": None}

    monkeypatch.setattr(supplier_catalog, "adapter", lambda account: Holdings())
    assert await sync_once(str(store.tenant), factory)
    checkpoint = await store.require(sync, job["id"])
    assert checkpoint["status"] == "PENDING"
    assert checkpoint["details"]["page"] == len(pages) + 1
    await store.db.commit()
    assert await sync_once(str(store.tenant), factory)
    assert pages == list(range(1, 11))
    assert (await store.require(sync, job["id"]))["status"] == "SUCCEEDED"
    assert (await store.require(offer, part["id"]))["private_balance"]["quantity"] == "18"
