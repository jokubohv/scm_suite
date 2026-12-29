"""Regression tests for production E2E bug fixes in WMS (BUG-002, BUG-022, BUG-033)."""

from __future__ import annotations

from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import insert, text

from app.modules.inventory_ledger.facade import PostingPort
from app.modules.wms import tables as wt
from app.tests.integration.wms.conftest import RECEIVING_BIN, STATUS_AVAILABLE, bin_on_hand, idem, seed_stock

pytestmark = pytest.mark.integration


async def _received_putaway_task(client: Any, seeded: dict[str, Any], qty: str = "1") -> dict[str, Any]:
    asn = await client.post(
        "/api/v1/inbound-shipments",
        json={
            "location_id": seeded["location_id"],
            "vendor_id": seeded["vendor_id"],
            "carrier_code": "UPS",
            "expected_arrival_date": "2026-10-23",
            "lines": [{"item_id": seeded["item_id"], "qty_expected": qty, "unit_cost": "3.5"}],
        },
        headers=idem(),
    )
    assert asn.status_code == 201, asn.text
    arrived = await client.post(f"/api/v1/inbound-shipments/{asn.json()['id']}/arrive", headers=idem())
    assert arrived.status_code == 200, arrived.text
    order = await client.post(
        "/api/v1/receiving-orders", json={"inbound_shipment_id": asn.json()["id"]}, headers=idem()
    )
    assert order.status_code == 201, order.text
    await client.post(f"/api/v1/receiving-orders/{order.json()['id']}/start", headers=idem())
    completed = await client.post(
        f"/api/v1/receiving-orders/{order.json()['id']}/complete",
        json={"lines": [{"line_number": 1, "qty_received": qty}]},
        headers=idem(),
    )
    assert completed.status_code == 200, completed.text
    tasks = await client.get("/api/v1/putaway-tasks?status=PENDING")
    assert tasks.status_code == 200
    task = tasks.json()["items"][0]
    assigned = await client.post(
        f"/api/v1/putaway-tasks/{task['id']}/assign",
        json={"assigned_user_id": seeded["app_user_id"]},
        headers=idem(),
    )
    assert assigned.status_code == 200, assigned.text
    started = await client.post(f"/api/v1/putaway-tasks/{task['id']}/start", headers=idem())
    assert started.status_code == 200, started.text
    return task


async def test_putaway_over_qty_rejected_without_bin_or_task_corruption(
    client: Any, db_session: Any, seeded: dict[str, Any]
) -> None:
    """BUG-002: completing a 1-unit putaway task with qty 999 must be rejected (no negative bins)."""
    task = await _received_putaway_task(client, seeded, qty="1")
    assert await bin_on_hand(db_session, seeded["receiving_bin"]) == "1.000000000000"
    assert await bin_on_hand(db_session, seeded["storage_bin"]) == "0.000000000000"

    over = await client.post(
        f"/api/v1/putaway-tasks/{task['id']}/complete",
        json={"lines": [{"line_number": 1, "qty": "999", "bin_id": seeded["storage_bin"]}]},
        headers=idem(),
    )
    assert over.status_code == 422, over.text
    assert over.json()["code"] == "VALIDATION_FAILED"

    # No T-29 posting, task still IN_PROGRESS, bins untouched.
    detail = await client.get(f"/api/v1/putaway-tasks/{task['id']}")
    assert detail.json()["status"] == "IN_PROGRESS"
    assert detail.json().get("posted_transaction_id") is None
    posted = await db_session.scalar(
        text(
            "SELECT count(*) FROM inventory_ledger.inventory_transaction "
            "WHERE tenant_id = :t AND source_doc_type = 'WMS_PUTAWAY_TASK' AND source_doc_id = :id"
        ),
        {"t": seeded["tenant_id"], "id": task["id"]},
    )
    assert posted == 0
    assert await bin_on_hand(db_session, seeded["receiving_bin"]) == "1.000000000000"
    assert await bin_on_hand(db_session, seeded["storage_bin"]) == "0.000000000000"

    # Negative / zero completion qty is also rejected without side effects.
    for bad_qty in ("0", "-1"):
        bad = await client.post(
            f"/api/v1/putaway-tasks/{task['id']}/complete",
            json={"lines": [{"line_number": 1, "qty": bad_qty, "bin_id": seeded["storage_bin"]}]},
            headers=idem(),
        )
        assert bad.status_code == 422, (bad_qty, bad.text)

    # A valid completion still works and moves exactly the task qty.
    ok = await client.post(
        f"/api/v1/putaway-tasks/{task['id']}/complete",
        json={"lines": [{"line_number": 1, "qty": "1", "bin_id": seeded["storage_bin"]}]},
        headers=idem(),
    )
    assert ok.status_code == 200, ok.text
    assert ok.json()["status"] == "COMPLETED"
    assert await bin_on_hand(db_session, seeded["receiving_bin"]) == "0.000000000000"
    assert await bin_on_hand(db_session, seeded["storage_bin"]) == "1.000000000000"


async def test_putaway_rejects_when_source_bin_lacks_stock_and_t29_guard_blocks_overdraw(
    client: Any, db_session: Any, seeded: dict[str, Any]
) -> None:
    """BUG-002: source-bin sufficiency is enforced in the task service and by the T-29 ledger guard."""
    # Seed 1 unit into the receiving bin, then create a 2-unit task (source bin has only 1).
    await seed_stock(db_session, item_id=seeded["item_id"], bin_id=RECEIVING_BIN, qty="1", unit_cost="5")
    task_id = uuid4()
    await db_session.execute(
        insert(wt.putaway_task).values(
            id=task_id, tenant_id=seeded["tenant_id"], task_number=f"PUT-{task_id.hex[:8].upper()}",
            item_id=seeded["item_id"], location_id=seeded["location_id"],
            source_bin_id=RECEIVING_BIN, suggested_bin_id=seeded["storage_bin"],
            qty="2", status="IN_PROGRESS", version=1,
        )
    )
    await db_session.execute(
        insert(wt.putaway_task_line).values(
            id=uuid4(), tenant_id=seeded["tenant_id"], putaway_task_id=task_id, line_number=1,
            bin_id=seeded["storage_bin"], qty="2", inventory_status_id=STATUS_AVAILABLE,
            ownership="OWNED", version=1,
        )
    )
    await db_session.flush()

    insufficient = await client.post(
        f"/api/v1/putaway-tasks/{task_id}/complete",
        json={"lines": [{"line_number": 1, "qty": "2", "bin_id": seeded["storage_bin"]}]},
        headers=idem(),
    )
    assert insufficient.status_code == 409, insufficient.text
    assert insufficient.json()["code"] == "INSUFFICIENT_STOCK"
    assert await bin_on_hand(db_session, seeded["receiving_bin"]) == "1.000000000000"
    assert await bin_on_hand(db_session, seeded["storage_bin"]) == "0.000000000000"
    still = await client.get(f"/api/v1/putaway-tasks/{task_id}")
    assert still.json()["status"] == "IN_PROGRESS"

    # Direct T-29 posting cannot overdraw the source bin either (net-zero location movement).
    port = PostingPort(db_session, seeded["tenant_id"])
    with pytest.raises(Exception) as excinfo:
        await port.post_bin_transfer(
            transaction_date="2026-10-23",
            source_doc_type="WMS_PUTAWAY_TASK",
            source_doc_id=task_id,
            idempotency_key=f"t29-overdraw-{uuid4().hex}",
            movements=[
                {
                    "item_id": seeded["item_id"], "location_id": seeded["location_id"],
                    "inventory_status_id": seeded["status_available"], "qty": "-5",
                    "bin_id": seeded["receiving_bin"], "movement_type": "BIN_TRANSFER",
                },
                {
                    "item_id": seeded["item_id"], "location_id": seeded["location_id"],
                    "inventory_status_id": seeded["status_available"], "qty": "5",
                    "bin_id": seeded["storage_bin"], "movement_type": "BIN_TRANSFER",
                },
            ],
        )
    assert getattr(excinfo.value, "code", None) == "INSUFFICIENT_STOCK"
    assert await bin_on_hand(db_session, seeded["receiving_bin"]) == "1.000000000000"
    assert await bin_on_hand(db_session, seeded["storage_bin"]) == "0.000000000000"
