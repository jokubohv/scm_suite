"""Regression tests for production E2E bug fixes in procurement (BUG-005/006/007/008/034/036/039)."""

from __future__ import annotations

from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text

pytestmark = pytest.mark.integration


def _headers(world: dict[str, Any]) -> dict[str, str]:
    return {**world["headers"], "Idempotency-Key": uuid4().hex}


def _po_payload(world: dict[str, Any], *, qty: int = 10, price: str = "10") -> dict[str, Any]:
    return {
        "vendor_id": str(world["vendor_id"]), "po_type": "STANDARD", "currency_code": "USD",
        "transaction_date": "2026-10-23", "ship_to_location_id": str(world["location_id"]),
        "lines": [{
            "item_id": str(world["item_id"]), "qty_ordered": qty, "unit_price": price,
            "expected_receipt_date": "2026-11-01",
        }],
    }


async def _create_submit_po(client: Any, world: dict[str, Any], *, qty: int = 10, price: str = "10") -> dict[str, Any]:
    created = await client.post("/api/v1/purchase-orders", json=_po_payload(world, qty=qty, price=price), headers=_headers(world))
    assert created.status_code == 201, created.text
    po_id = created.json()["id"]
    submitted = await client.post(f"/api/v1/purchase-orders/{po_id}/submit", headers=_headers(world))
    assert submitted.status_code == 200, submitted.text
    if submitted.json()["status"] != "APPROVED":
        approved = await client.post(f"/api/v1/purchase-orders/{po_id}/approve", json={}, headers=_headers(world))
        assert approved.status_code == 200, approved.text
    detail = await client.get(f"/api/v1/purchase-orders/{po_id}", headers=world["headers"])
    assert detail.status_code == 200 and detail.json()["status"] == "APPROVED", detail.text
    return detail.json()


async def _receive(client: Any, world: dict[str, Any], po: dict[str, Any], qty: int, unit_cost: str) -> dict[str, Any]:
    line = po["lines"][0]
    payload = {
        "purchase_order_id": po["id"], "vendor_id": str(world["vendor_id"]),
        "receipt_type": "PO", "received_at": "2026-10-23T10:00:00Z",
        "location_id": str(world["location_id"]),
        "lines": [{
            "purchase_order_line_id": line["id"], "item_id": str(world["item_id"]),
            "qty_received": qty, "unit_cost": unit_cost,
            "location_id": str(world["location_id"]), "inventory_status_id": str(world["status_id"]),
            "details": [{"qty_received": qty, "inventory_status_id": str(world["status_id"]), "ownership": "OWNED"}],
        }],
    }
    created = await client.post("/api/v1/item-receipts", json=payload, headers=_headers(world))
    assert created.status_code == 201, created.text
    receipt = created.json()
    posted = await client.post(f"/api/v1/item-receipts/{receipt['id']}/post", json={}, headers=_headers(world))
    assert posted.status_code == 200, posted.text
    return {**receipt, **posted.json()}


async def _bill(
    client: Any, world: dict[str, Any], po: dict[str, Any], receipt: dict[str, Any], qty: int, unit_price: str
) -> dict[str, Any]:
    payload = {
        "vendor_id": str(world["vendor_id"]), "vendor_bill_number": f"BILL-{uuid4().hex[:10]}",
        "purchase_order_id": po["id"], "item_receipt_id": receipt["id"],
        "currency_code": "USD", "transaction_date": "2026-10-23",
        "lines": [{
            "item_id": str(world["item_id"]), "qty": qty, "unit_price": unit_price,
            "purchase_order_line_id": po["lines"][0]["id"],
            "item_receipt_line_id": receipt["lines"][0]["id"],
        }],
    }
    created = await client.post("/api/v1/vendor-bills", json=payload, headers=_headers(world))
    assert created.status_code == 201, created.text
    return created.json()


async def _balance_row(db_session: Any, world: dict[str, Any]) -> dict[str, Any]:
    row = (
        await db_session.execute(
            text(
                "SELECT qty_on_hand, value_base FROM inventory_ledger.inventory_balance "
                "WHERE tenant_id = :t AND item_id = :i AND location_id = :l AND qty_class = 'ON_HAND'"
            ),
            {"t": world["tenant_id"], "i": world["item_id"], "l": world["location_id"]},
        )
    ).mappings().one()
    return dict(row)


async def test_vendor_patch_duplicate_name_is_409_with_no_write(client: Any, world: dict[str, Any]) -> None:
    """BUG-036: renaming a vendor to an existing name returns 409 DUPLICATE_DOCUMENT (no 500)."""
    original = await client.get(f"/api/v1/vendors/{world['vendor_id']}", headers=world["headers"])
    assert original.status_code == 200, original.text
    original_name = original.json()["name"]
    original_version = original.json()["version"]

    second = await client.post(
        "/api/v1/vendors",
        json={
            "vendor_number": f"V2-{uuid4().hex[:8].upper()}",
            "name": f"Second Vendor {uuid4().hex[:8]}",
            "currency_code": "USD",
        },
        headers=_headers(world),
    )
    assert second.status_code == 201, second.text
    second_name = second.json()["name"]

    duplicate = await client.patch(
        f"/api/v1/vendors/{world['vendor_id']}",
        json={"name": second_name},
        headers=_headers(world),
    )
    assert duplicate.status_code == 409, duplicate.text
    assert duplicate.json()["code"] == "DUPLICATE_DOCUMENT"

    unchanged = await client.get(f"/api/v1/vendors/{world['vendor_id']}", headers=world["headers"])
    assert unchanged.status_code == 200
    assert unchanged.json()["name"] == original_name
    assert unchanged.json()["version"] == original_version

    # A distinct rename still succeeds and bumps the version.
    updated = await client.patch(
        f"/api/v1/vendors/{world['vendor_id']}",
        json={"name": f"Renamed Vendor {uuid4().hex[:8]}"},
        headers=_headers(world),
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["version"] == original_version + 1


async def test_bill_match_exception_override_post_and_auto_approved_po_history(
    client: Any, world: dict[str, Any], db_session: Any
) -> None:
    """BUG-005 + BUG-006 + BUG-034: variance match shape, override, post, auto-approve audit, history."""
    po = await _create_submit_po(client, world, qty=10, price="10")
    # BUG-034: auto-approved submit records po.approved audit + outbox event.
    audits = (
        await db_session.execute(
            text(
                "SELECT action FROM platform.audit_event WHERE tenant_id = :t "
                "AND resource_type = 'procurement.purchase_order' AND resource_id = :id ORDER BY occurred_at"
            ),
            {"t": world["tenant_id"], "id": po["id"]},
        )
    ).scalars().all()
    assert "po.submitted" in audits
    assert "po.approved" in audits
    events = (
        await db_session.execute(
            text(
                "SELECT event_type FROM platform.outbox_event WHERE tenant_id = :t "
                "AND aggregate_type = 'purchase_order' AND aggregate_id = :id"
            ),
            {"t": world["tenant_id"], "id": po["id"]},
        )
    ).scalars().all()
    assert "po.approved" in events

    receipt = await _receive(client, world, po, 10, "10")
    bill = await _bill(client, world, po, receipt, 10, "12")  # 20% price variance > 1% tolerance
    matched = await client.post(f"/api/v1/vendor-bills/{bill['id']}/match", json={}, headers=_headers(world))
    assert matched.status_code == 200, matched.text
    body = matched.json()
    assert body["match_status"] == "EXCEPTION"
    assert "PRICE_DIFF_GT_TOL" in body["exception_codes"]
    assert body["requires_override"] is True
    assert len(body["variances"]) == 1
    variance = body["variances"][0]
    assert variance["variance_type"] == "PRICE"
    assert variance["variance_amount"] == "20.000000000000"
    assert variance["vendor_bill_line_id"] == bill["lines"][0]["id"]

    read_back = await client.get(f"/api/v1/vendor-bills/{bill['id']}", headers=world["headers"])
    assert read_back.json()["match"]["match_status"] == "EXCEPTION"
    assert "PRICE_DIFF_GT_TOL" in read_back.json()["match"]["exception_codes"]
    persisted_variances = (
        await db_session.execute(
            text(
                "SELECT v.variance_type, v.variance_amount FROM procurement.vendor_bill_variance v "
                "JOIN procurement.vendor_bill_line l ON l.tenant_id = v.tenant_id AND l.id = v.vendor_bill_line_id "
                "WHERE v.tenant_id = :t AND l.vendor_bill_id = :bill"
            ),
            {"t": world["tenant_id"], "bill": bill["id"]},
        )
    ).mappings().all()
    assert len(persisted_variances) == 1
    assert persisted_variances[0]["variance_type"] == "PRICE"
    assert round(float(persisted_variances[0]["variance_amount"]), 2) == 20.0

    overridden = await client.post(
        f"/api/v1/vendor-bills/{bill['id']}/match",
        json={"override": True, "override_reason": "price increase approved"},
        headers=_headers(world),
    )
    assert overridden.status_code == 200, overridden.text
    assert overridden.json()["match_status"] == "OVERRIDDEN"
    assert overridden.json()["requires_override"] is False
    override_back = await client.get(f"/api/v1/vendor-bills/{bill['id']}", headers=world["headers"])
    assert override_back.json()["match"]["match_status"] == "OVERRIDDEN"
    assert override_back.json()["match"]["notes"] == "price increase approved"

    posted = await client.post(f"/api/v1/vendor-bills/{bill['id']}/post", json={}, headers=_headers(world))
    assert posted.status_code == 200, posted.text
    assert posted.json()["status"] == "OPEN"

    # BUG-006: PO history is usable and includes lifecycle audit actions.
    history = await client.get(f"/api/v1/purchase-orders/{po['id']}/history", headers=world["headers"])
    assert history.status_code == 200, history.text
    actions = [row["action"] for row in history.json()["audit"]]
    assert {"po.created", "po.submitted", "po.approved"} <= set(actions)
    assert [row["id"] for row in history.json()["receipts"]] == [receipt["id"]]
    assert [row["id"] for row in history.json()["bills"]] == [bill["id"]]


async def test_po_status_open_for_billing_clamped_after_return(client: Any, world: dict[str, Any]) -> None:
    """BUG-039: open_for_billing is clamped at zero after received/billed then returned."""
    po = await _create_submit_po(client, world, qty=10, price="10")
    receipt = await _receive(client, world, po, 10, "10")
    bill = await _bill(client, world, po, receipt, 10, "10")
    assert (await client.post(f"/api/v1/vendor-bills/{bill['id']}/match", json={}, headers=_headers(world))).status_code == 200
    assert (await client.post(f"/api/v1/vendor-bills/{bill['id']}/post", json={}, headers=_headers(world))).status_code == 200

    ret = await client.post(
        "/api/v1/vendor-returns",
        json={
            "vendor_id": str(world["vendor_id"]), "purchase_order_id": po["id"], "reason_code": "DAMAGED",
            "transaction_date": "2026-10-23",
            "lines": [{
                "item_id": str(world["item_id"]), "purchase_order_line_id": po["lines"][0]["id"],
                "item_receipt_line_id": receipt["lines"][0]["id"], "qty_authorized": 2, "unit_cost": "10",
                "location_id": str(world["location_id"]), "inventory_status_id": str(world["status_id"]),
            }],
        },
        headers=_headers(world),
    )
    assert ret.status_code == 201, ret.text
    return_id = ret.json()["id"]
    assert (await client.post(f"/api/v1/vendor-returns/{return_id}/approve", headers=_headers(world))).status_code == 200
    assert (await client.post(f"/api/v1/vendor-returns/{return_id}/ship", json={}, headers=_headers(world))).status_code == 200

    status = await client.get(f"/api/v1/purchase-orders/{po['id']}/status", headers=world["headers"])
    assert status.status_code == 200, status.text
    line = status.json()["lines"][0]
    assert float(line["qty_returned"]) == 2.0
    assert float(line["open_for_billing"]) == 0.0
    assert status.json()["billed_fully"] is True


async def test_vendor_credit_t05_posts_at_linked_return_location(
    client: Any, world: dict[str, Any], db_session: Any
) -> None:
    """BUG-008: T-05 value-only credit posts at the linked return/receipt location, not UNALLOCATED."""
    po = await _create_submit_po(client, world, qty=4, price="5")
    receipt = await _receive(client, world, po, 4, "5")
    ret = await client.post(
        "/api/v1/vendor-returns",
        json={
            "vendor_id": str(world["vendor_id"]), "purchase_order_id": po["id"], "reason_code": "DAMAGED",
            "transaction_date": "2026-10-23",
            "lines": [{
                "item_id": str(world["item_id"]), "purchase_order_line_id": po["lines"][0]["id"],
                "item_receipt_line_id": receipt["lines"][0]["id"], "qty_authorized": 2, "unit_cost": "5",
                "location_id": str(world["location_id"]), "inventory_status_id": str(world["status_id"]),
            }],
        },
        headers=_headers(world),
    )
    assert ret.status_code == 201, ret.text
    return_id = ret.json()["id"]
    return_location = ret.json()["lines"][0]["location_id"]
    assert return_location == str(world["location_id"])
    assert (await client.post(f"/api/v1/vendor-returns/{return_id}/approve", headers=_headers(world))).status_code == 200
    assert (await client.post(f"/api/v1/vendor-returns/{return_id}/ship", json={}, headers=_headers(world))).status_code == 200

    credit = await client.post(
        "/api/v1/vendor-credits",
        json={
            "vendor_id": str(world["vendor_id"]), "vendor_return_id": return_id, "transaction_date": "2026-10-23",
            "lines": [{"item_id": str(world["item_id"]), "qty": 2, "unit_price": "5"}],
        },
        headers=_headers(world),
    )
    assert credit.status_code == 201, credit.text
    credit_id = credit.json()["id"]
    posted_credit = await client.post(f"/api/v1/vendor-credits/{credit_id}/post", json={}, headers=_headers(world))
    assert posted_credit.status_code == 200, posted_credit.text
    txn_id = posted_credit.json()["posted_transaction_id"]
    assert txn_id
    t05_rows = (
        await db_session.execute(
            text(
                "SELECT l.location_id, l.qty_base, l.value_base, t.transaction_type "
                "FROM inventory_ledger.inventory_transaction_line l "
                "JOIN inventory_ledger.inventory_transaction t "
                "  ON t.tenant_id = l.tenant_id AND t.id = l.inventory_transaction_id "
                "WHERE l.tenant_id = :t AND l.inventory_transaction_id = :txn"
            ),
            {"t": world["tenant_id"], "txn": txn_id},
        )
    ).mappings().all()
    assert len(t05_rows) == 1
    t05 = t05_rows[0]
    assert t05["transaction_type"] == "T-05"
    assert str(t05["location_id"]) == return_location
    assert float(t05["qty_base"]) == 0.0
    assert float(t05["value_base"]) == 10.0


async def test_unlinked_vendor_credit_prefers_non_unallocated_location(
    client: Any, world: dict[str, Any], db_session: Any
) -> None:
    """F6: standalone item credit does not silently post T-05 at the older UNALLOCATED sentinel."""
    from app.modules.procurement.testing import _insert_location as insert_location

    sentinel = await insert_location(db_session, world["tenant_id"], code=f"UNALLOC-{uuid4().hex[:5]}")
    await db_session.execute(
        text(
            "UPDATE traceability.location SET is_unallocated = true, location_type = 'UNALLOCATED', "
            "created_at = now() - interval '2 days' "
            "WHERE tenant_id = :t AND id = :id"
        ),
        {"t": world["tenant_id"], "id": sentinel},
    )
    credit = await client.post(
        "/api/v1/vendor-credits",
        json={
            "vendor_id": str(world["vendor_id"]),
            "transaction_date": "2026-10-23",
            "lines": [{"item_id": str(world["item_id"]), "qty": 1, "unit_price": "5"}],
        },
        headers=_headers(world),
    )
    assert credit.status_code == 201, credit.text
    posted = await client.post(f"/api/v1/vendor-credits/{credit.json()['id']}/post", json={}, headers=_headers(world))
    if posted.status_code == 422:
        # Bootstrap tenant with only an UNALLOCATED location: explicit validation, never a silent sentinel post.
        assert posted.json()["code"] == "VALIDATION_FAILED"
        return
    assert posted.status_code == 200, posted.text
    txn_id = posted.json()["posted_transaction_id"]
    row = (
        await db_session.execute(
            text(
                "SELECT l.location_id, t.transaction_type FROM inventory_ledger.inventory_transaction_line l "
                "JOIN inventory_ledger.inventory_transaction t "
                "  ON t.tenant_id = l.tenant_id AND t.id = l.inventory_transaction_id "
                "WHERE l.tenant_id = :t AND l.inventory_transaction_id = :txn"
            ),
            {"t": world["tenant_id"], "txn": txn_id},
        )
    ).mappings().one()
    assert row["transaction_type"] == "T-05"
    assert UUID(str(row["location_id"])) == UUID(str(world["location_id"]))
    assert UUID(str(row["location_id"])) != sentinel


@pytest.mark.parametrize("method", ["FIFO", "LIFO"])
async def test_receipt_reversal_t02_restores_original_value_and_layers(
    client: Any, world: dict[str, Any], db_session: Any, method: str
) -> None:
    """BUG-007: T-02 reverses the original receipt cost (value_reverse), not current average."""
    from app.modules.item_master.service import ItemMasterService

    item_service = ItemMasterService(db_session, world["tenant_id"])
    new_item = await item_service.create_item(
        {
            "item_number": f"{method}-ITEM-{uuid4().hex[:6]}",
            "display_name": f"{method} Item",
            "item_type_code": "INVENTORY",
            "inventory": {"initial_cost": "5", "costing_method": method},
            "purchasing": {"purchase_price": "5", "purchase_price_currency": "USD"},
        }
    )
    world = {**world, "item_id": UUID(str(new_item["id"]))}
    # receipt F: 4 @ 10; receipt G: 2 @ 30. Value 100, qty 6, avg 16.6667.
    po_f = await _create_submit_po(client, world, qty=4, price="10")
    receipt_f = await _receive(client, world, po_f, 4, "10")
    po_g = await _create_submit_po(client, world, qty=2, price="30")
    await _receive(client, world, po_g, 2, "30")
    before = await _balance_row(db_session, world)
    assert str(before["qty_on_hand"]).startswith("6")
    assert str(before["value_base"]).startswith("100")

    reversed_response = await client.post(
        f"/api/v1/item-receipts/{receipt_f['id']}/reverse",
        json={"reason": "price correction"},
        headers=_headers(world),
    )
    assert reversed_response.status_code == 200, reversed_response.text
    assert reversed_response.json()["status"] == "REVERSED"
    reversal_txn = reversed_response.json()["reversal_transaction_id"]

    after = await _balance_row(db_session, world)
    assert str(after["qty_on_hand"]).startswith("2")
    # Exact original receipt cost removed (qty 2 @ 30 = 60 value remains), not 2 @ avg 16.6667.
    assert str(after["value_base"]).startswith("60")
    t02_lines = (
        await db_session.execute(
            text(
                "SELECT t.transaction_type, l.qty_base, l.value_base "
                "FROM inventory_ledger.inventory_transaction_line l "
                "JOIN inventory_ledger.inventory_transaction t "
                "  ON t.tenant_id = l.tenant_id AND t.id = l.inventory_transaction_id "
                "WHERE l.tenant_id = :t AND l.inventory_transaction_id = :txn"
            ),
            {"t": world["tenant_id"], "txn": reversal_txn},
        )
    ).mappings().all()
    assert len(t02_lines) == 1
    assert t02_lines[0]["transaction_type"] == "T-02"
    assert str(t02_lines[0]["qty_base"]).startswith("-4")
    assert str(t02_lines[0]["value_base"]).startswith("-40")

    cost_rows = (
        await db_session.execute(
            text(
                "SELECT entry_seq, qty_delta, value_delta FROM costing.cost_ledger_entry "
                "WHERE tenant_id = :t AND item_cost_id IN (SELECT id FROM costing.item_cost "
                "WHERE tenant_id = :t AND item_id = :i) ORDER BY entry_seq"
            ),
            {"t": world["tenant_id"], "i": world["item_id"]},
        )
    ).mappings().all()
    reversal_entry = cost_rows[-1]
    assert str(reversal_entry["qty_delta"]).startswith("-4")
    assert str(reversal_entry["value_delta"]).startswith("-40")

    # INV-10: sum of cost entries == item_cost state (qty 2 / value 60).
    total_qty = sum(float(row["qty_delta"]) for row in cost_rows)
    total_value = sum(float(row["value_delta"]) for row in cost_rows)
    assert round(total_qty, 9) == 2.0
    assert round(total_value, 9) == 60.0
    item_cost = (
        await db_session.execute(
            text(
                "SELECT qty_on_hand, value_base FROM costing.item_cost "
                "WHERE tenant_id = :t AND item_id = :i"
            ),
            {"t": world["tenant_id"], "i": world["item_id"]},
        )
    ).mappings().one()
    assert str(item_cost["qty_on_hand"]).startswith("2")
    assert str(item_cost["value_base"]).startswith("60")
    # DM-COST-02: layer projection matches the item_cost state after the reversal.
    layer_sum = (
        await db_session.execute(
            text(
                "SELECT coalesce(sum(qty_remaining),0) AS q, coalesce(sum(value_remaining),0) AS v "
                "FROM costing.cost_layer WHERE tenant_id = :t AND item_cost_id IN "
                "(SELECT id FROM costing.item_cost WHERE tenant_id = :t AND item_id = :i)"
            ),
            {"t": world["tenant_id"], "i": world["item_id"]},
        )
    ).mappings().one()
    assert round(float(layer_sum["q"]), 6) == 2.0
    assert round(float(layer_sum["v"]), 6) == 60.0
