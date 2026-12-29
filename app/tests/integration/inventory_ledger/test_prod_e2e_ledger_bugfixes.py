"""Regression tests for production E2E bug fixes in the inventory ledger."""

from __future__ import annotations

from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select, text

from app.modules.inventory_ledger import tables as ledger
from app.tests.integration.inventory_ledger.conftest import _insert_location

pytestmark = pytest.mark.integration


def _headers(world: dict[str, Any]) -> dict[str, str]:
    return {**world["headers"], "Idempotency-Key": uuid4().hex}


def _movement(world: dict[str, Any], qty: str, **overrides: Any) -> dict[str, Any]:
    movement = {
        "item_id": str(world["item_id"]), "location_id": str(world["location_id"]),
        "inventory_status_id": str(world["status_id"]), "qty": qty,
        "movement_type": "ADJUSTMENT", "source_line_ref": "1",
    }
    movement.update(overrides)
    return movement


async def _post(client: Any, world: dict[str, Any], movements: list[dict[str, Any]], *, key: str, posting_type: str = "T-07") -> Any:
    return await client.post(
        "/api/v1/inventory-transactions",
        json={"posting_type": posting_type, "transaction_date": "2026-10-23", "movements": movements},
        headers=world["headers"] | {"Idempotency-Key": key},
    )


async def test_adjustment_zero_qty_create_is_422_no_document(ledger_client: Any, world: dict[str, Any], db_session: Any) -> None:
    """BUG-036: a zero qty_delta adjustment line is rejected at create with 422 (not 500)."""
    response = await ledger_client.post(
        "/api/v1/inventory-adjustments",
        json={
            "transaction_date": "2026-10-23",
            "memo": "zero delta",
            "lines": [{
                "item_id": str(world["item_id"]),
                "location_id": str(world["location_id"]),
                "inventory_status_id": str(world["status_id"]),
                "qty_delta": "0",
                "unit_cost": "2",
            }],
        },
        headers=_headers(world),
    )
    assert response.status_code == 422, response.text
    assert response.json()["code"] == "VALIDATION_FAILED"
    count = await db_session.scalar(
        select(func.count()).select_from(ledger.inventory_adjustment).where(
            ledger.inventory_adjustment.c.tenant_id == world["tenant_id"]
        )
    )
    assert count == 0

    # A non-zero line is still accepted as a DRAFT.
    ok = await ledger_client.post(
        "/api/v1/inventory-adjustments",
        json={
            "transaction_date": "2026-10-23",
            "memo": "valid delta",
            "lines": [{
                "item_id": str(world["item_id"]),
                "location_id": str(world["location_id"]),
                "inventory_status_id": str(world["status_id"]),
                "qty_delta": "1",
                "unit_cost": "2",
            }],
        },
        headers=_headers(world),
    )
    assert ok.status_code == 201, ok.text
    assert ok.json()["status"] == "DRAFT"


async def test_worksheet_negative_new_qty_is_422_draft_unchanged(
    ledger_client: Any, world: dict[str, Any], db_session: Any
) -> None:
    """BUG-036: negative worksheet new_qty is rejected 422 with no document created."""
    bad = await ledger_client.post(
        "/api/v1/inventory-worksheets",
        json={
            "transaction_date": "2026-10-23",
            "worksheet_type": "ABSOLUTE",
            "lines": [{
                "item_id": str(world["item_id"]),
                "location_id": str(world["location_id"]),
                "inventory_status_id": str(world["status_id"]),
                "new_qty": "-5",
            }],
        },
        headers=_headers(world),
    )
    assert bad.status_code == 422, bad.text
    assert bad.json()["code"] == "VALIDATION_FAILED"
    count = await db_session.scalar(
        select(func.count()).select_from(ledger.inventory_worksheet).where(
            ledger.inventory_worksheet.c.tenant_id == world["tenant_id"]
        )
    )
    assert count == 0

    good = await ledger_client.post(
        "/api/v1/inventory-worksheets",
        json={
            "transaction_date": "2026-10-23",
            "worksheet_type": "ABSOLUTE",
            "lines": [{
                "item_id": str(world["item_id"]),
                "location_id": str(world["location_id"]),
                "inventory_status_id": str(world["status_id"]),
                "new_qty": "0",
            }],
        },
        headers=_headers(world),
    )
    assert good.status_code == 201, good.text
    assert good.json()["status"] == "DRAFT"


async def test_commitment_invalid_source_type_is_422_no_row(
    ledger_client: Any, world: dict[str, Any], db_session: Any
) -> None:
    """BUG-036: invalid commitment source_type is 422 VALIDATION_FAILED and creates no row."""
    response = await ledger_client.post(
        "/api/v1/inventory/commitments",
        json={
            "source_type": "BOGUS",
            "source_line_ref": "SO-BAD-1",
            "item_id": str(world["item_id"]),
            "location_id": str(world["location_id"]),
            "inventory_status_id": str(world["status_id"]),
            "qty": "1",
            "commit_mode": "NONE",
        },
        headers=_headers(world),
    )
    assert response.status_code == 422, response.text
    assert response.json()["code"] == "VALIDATION_FAILED"
    count = await db_session.scalar(
        select(func.count()).select_from(ledger.inventory_commitment).where(
            ledger.inventory_commitment.c.tenant_id == world["tenant_id"]
        )
    )
    assert count == 0


async def test_repeat_reverse_is_idempotent_for_adjustment_transfer_and_worksheet(
    ledger_client: Any, world: dict[str, Any], db_session: Any
) -> None:
    """BUG-020: repeating reverse on a REVERSED document replays its reversal instead of 500."""
    # Seed stock for adjustment and transfer.
    seeded = await _post(ledger_client, world, [_movement(world, "12")], key=f"seed-{uuid4().hex}")
    assert seeded.status_code == 201, seeded.text

    # --- adjustment ---
    created = await ledger_client.post(
        "/api/v1/inventory-adjustments",
        json={
            "transaction_date": "2026-10-23", "memo": "reverse twice",
            "lines": [{
                "item_id": str(world["item_id"]), "location_id": str(world["location_id"]),
                "inventory_status_id": str(world["status_id"]), "qty_delta": "2", "unit_cost": "2",
            }],
        },
        headers=_headers(world),
    )
    assert created.status_code == 201, created.text
    adjustment_id = created.json()["id"]
    assert (await ledger_client.post(f"/api/v1/inventory-adjustments/{adjustment_id}/submit", headers=_headers(world))).status_code == 200
    posted = await ledger_client.post(f"/api/v1/inventory-adjustments/{adjustment_id}/post", headers=_headers(world))
    assert posted.status_code == 200, posted.text
    first = await ledger_client.post(
        f"/api/v1/inventory-adjustments/{adjustment_id}/reverse", json={"reason": "undo"},
        headers=_headers(world),
    )
    assert first.status_code == 200, first.text
    second = await ledger_client.post(
        f"/api/v1/inventory-adjustments/{adjustment_id}/reverse", json={"reason": "undo again"},
        headers=_headers(world),
    )
    assert second.status_code == 200, second.text
    assert second.json()["reversal_transaction_id"] == first.json()["reversal_transaction_id"]
    assert second.json()["replayed"] is True
    detail = await ledger_client.get(f"/api/v1/inventory-adjustments/{adjustment_id}", headers=world["headers"])
    assert detail.json()["status"] == "REVERSED"
    reversal_rows = await db_session.scalar(
        select(func.count()).select_from(ledger.inventory_transaction).where(
            ledger.inventory_transaction.c.tenant_id == world["tenant_id"],
            ledger.inventory_transaction.c.reversal_of_transaction_id == posted.json()["transaction_id"],
        )
    )
    assert reversal_rows == 1

    # --- transfer ---
    destination = await _insert_location(db_session, world["tenant_id"], code=f"DEST-{uuid4().hex[:5]}")
    transfer = await ledger_client.post(
        "/api/v1/inventory-transfers",
        json={
            "transaction_date": "2026-10-23", "memo": "transfer reverse twice",
            "from_location_id": str(world["location_id"]), "to_location_id": str(destination),
            "lines": [{
                "item_id": str(world["item_id"]), "inventory_status_id": str(world["status_id"]),
                "qty": "3", "unit_cost": "2",
            }],
        },
        headers=_headers(world),
    )
    assert transfer.status_code == 201, transfer.text
    transfer_id = transfer.json()["id"]
    assert (await ledger_client.post(f"/api/v1/inventory-transfers/{transfer_id}/submit", headers=_headers(world))).status_code == 200
    tposted = await ledger_client.post(f"/api/v1/inventory-transfers/{transfer_id}/post", headers=_headers(world))
    assert tposted.status_code == 200, tposted.text
    tfirst = await ledger_client.post(
        f"/api/v1/inventory-transfers/{transfer_id}/reverse", json={"reason": "undo"}, headers=_headers(world)
    )
    assert tfirst.status_code == 200, tfirst.text
    tsecond = await ledger_client.post(
        f"/api/v1/inventory-transfers/{transfer_id}/reverse", json={"reason": "undo again"}, headers=_headers(world)
    )
    assert tsecond.status_code == 200, tsecond.text
    assert tsecond.json()["reversal_transaction_id"] == tfirst.json()["reversal_transaction_id"]
    assert tsecond.json()["replayed"] is True

    # --- worksheet (approval disabled for this tenant to post directly) ---
    await db_session.execute(
        text(
            "INSERT INTO platform.tenant_setting (id, tenant_id, namespace, key, value, value_type, is_default, version) "
            "VALUES (:id, :t, 'inventory', 'inventory.worksheet.require_approval', 'false'::jsonb, 'boolean', false, 1) "
            "ON CONFLICT (tenant_id, namespace, key) DO UPDATE SET value = 'false'::jsonb"
        ),
        {"id": uuid4(), "t": world["tenant_id"]},
    )
    worksheet = await ledger_client.post(
        "/api/v1/inventory-worksheets",
        json={
            "transaction_date": "2026-10-23", "worksheet_type": "ABSOLUTE",
            "lines": [{
                "item_id": str(world["item_id"]), "location_id": str(world["location_id"]),
                "inventory_status_id": str(world["status_id"]), "new_qty": "11",
            }],
        },
        headers=_headers(world),
    )
    assert worksheet.status_code == 201, worksheet.text
    worksheet_id = worksheet.json()["id"]
    assert (await ledger_client.post(f"/api/v1/inventory-worksheets/{worksheet_id}/submit", headers=_headers(world))).status_code == 200
    wposted = await ledger_client.post(f"/api/v1/inventory-worksheets/{worksheet_id}/post", headers=_headers(world))
    assert wposted.status_code == 200, wposted.text
    wfirst = await ledger_client.post(
        f"/api/v1/inventory-worksheets/{worksheet_id}/reverse", json={"reason": "undo"}, headers=_headers(world)
    )
    assert wfirst.status_code == 200, wfirst.text
    wsecond = await ledger_client.post(
        f"/api/v1/inventory-worksheets/{worksheet_id}/reverse", json={"reason": "undo again"}, headers=_headers(world)
    )
    assert wsecond.status_code == 200, wsecond.text
    assert wsecond.json()["reversal_transaction_id"] == wfirst.json()["reversal_transaction_id"]
    assert wsecond.json()["replayed"] is True


async def test_negative_and_zero_return_qty_rejected_without_ledger_write(
    ledger_client: Any, world: dict[str, Any], db_session: Any
) -> None:
    """BUG-025: T-13 return receipts require qty > 0; negative qty must not write stock out."""
    before = await ledger_client.get(
        "/api/v1/inventory/balances",
        params={"item_id": str(world["item_id"]), "location_id": str(world["location_id"])},
        headers=world["headers"],
    )
    assert before.status_code == 200
    for bad_qty in ("-1", "0"):
        response = await ledger_client.post(
            "/api/v1/returns",
            json={
                "return_type": "CUSTOMER", "location_id": str(world["location_id"]),
                "transaction_date": "2026-10-23",
                "lines": [{
                    "item_id": str(world["item_id"]), "location_id": str(world["location_id"]),
                    "inventory_status_id": str(world["status_id"]), "qty": bad_qty,
                }],
            },
            headers=_headers(world),
        )
        assert response.status_code == 422, (bad_qty, response.text)
        assert response.json()["code"] == "VALIDATION_FAILED"
    txn_count = await db_session.scalar(
        select(func.count()).select_from(ledger.inventory_transaction).where(
            ledger.inventory_transaction.c.tenant_id == world["tenant_id"],
            ledger.inventory_transaction.c.transaction_type == "T-13",
        )
    )
    assert txn_count == 0
    after = await ledger_client.get(
        "/api/v1/inventory/balances",
        params={"item_id": str(world["item_id"]), "location_id": str(world["location_id"])},
        headers=world["headers"],
    )
    assert after.json()["items"] == before.json()["items"]


async def test_availability_honours_status_flags_and_include_non_available(
    ledger_client: Any, world: dict[str, Any], db_session: Any
) -> None:
    """BUG-023: non-committable HOLD is excluded from available; include_non_available opts back in."""
    hold_status = uuid4()
    committable_nonavail = uuid4()
    for status_id, code, allocatable, committable in (
        (hold_status, "HOLD", False, False),
        (committable_nonavail, "NONAVAIL_COMMIT", False, True),
    ):
        await db_session.execute(
            text(
                "INSERT INTO traceability.inventory_status "
                "(id, tenant_id, code, name, is_available_for_allocation, is_committable, is_sellable, "
                " is_consigned, is_default, is_system, is_active, created_at, updated_at, version) "
                "VALUES (:id, :t, :code, :code, :alloc, :commit, :commit, false, false, false, true, now(), now(), 1)"
            ),
            {"id": status_id, "t": world["tenant_id"], "code": code, "alloc": allocatable, "commit": committable},
        )
    for status_id, qty in ((world["status_id"], "8"), (hold_status, "3"), (committable_nonavail, "2")):
        await db_session.execute(
            text(
                "INSERT INTO inventory_ledger.inventory_balance "
                "(id, tenant_id, item_id, location_id, inventory_status_id, ownership, qty_class, qty_on_hand, "
                " qty_committed, qty_on_order, qty_backordered, value_base, last_ledger_sequence, created_at, updated_at, version) "
                "VALUES (:id, :t, :i, :l, :s, 'OWNED', 'ON_HAND', :qty, 0, 0, 0, 0, 1, now(), now(), 1)"
            ),
            {"id": uuid4(), "t": world["tenant_id"], "i": world["item_id"], "l": world["location_id"],
             "s": status_id, "qty": qty},
        )
    await db_session.flush()
    base_params = {"item_id": str(world["item_id"]), "location_id": str(world["location_id"])}

    default = await ledger_client.get("/api/v1/inventory/availability", params=base_params, headers=world["headers"])
    assert default.status_code == 200, default.text
    assert float(default.json()["on_hand"]) == 13.0
    # Only AVAILABLE (is_available_for_allocation=true) counts: 8 (HOLD 3 and non-available 2 excluded).
    assert float(default.json()["available"]) == 8.0

    hold_filter = await ledger_client.get(
        "/api/v1/inventory/availability", params={**base_params, "inventory_status_id": str(hold_status)},
        headers=world["headers"],
    )
    assert hold_filter.status_code == 200, hold_filter.text
    assert float(hold_filter.json()["on_hand"]) == 3.0
    assert float(hold_filter.json()["available"]) == 0.0

    available_filter = await ledger_client.get(
        "/api/v1/inventory/availability", params={**base_params, "inventory_status_id": str(world["status_id"])},
        headers=world["headers"],
    )
    assert available_filter.status_code == 200, available_filter.text
    assert float(available_filter.json()["available"]) == 8.0

    included = await ledger_client.get(
        "/api/v1/inventory/availability", params={**base_params, "include_non_available": "true"},
        headers=world["headers"],
    )
    assert included.status_code == 200, included.text
    assert float(included.json()["on_hand"]) == 13.0
    assert float(included.json()["available"]) == 13.0

    # Location allow_commit_from_non_available=true includes only committable non-available stock
    # (NONAVAIL_COMMIT +2; HOLD stays excluded because is_committable=false).
    await db_session.execute(
        text("UPDATE traceability.location SET allow_commit_from_non_available = true WHERE tenant_id = :t AND id = :l"),
        {"t": world["tenant_id"], "l": world["location_id"]},
    )
    await db_session.flush()
    allowed = await ledger_client.get("/api/v1/inventory/availability", params=base_params, headers=world["headers"])
    assert allowed.status_code == 200, allowed.text
    assert float(allowed.json()["on_hand"]) == 13.0
    assert float(allowed.json()["available"]) == 10.0


async def test_standard_cost_item_receipt_and_revaluation_use_active_standard(
    ledger_client: Any, world: dict[str, Any], db_session: Any
) -> None:
    """BUG-009/F2/F1: STANDARD inbound values at standard, records PPV, T-24 revalues, T-02 reverses."""
    from app.modules.costing.service import CostingService
    from app.modules.inventory_ledger.facade import PostingPort
    from app.modules.item_master.service import ItemMasterService

    tenant_id = world["tenant_id"]
    item = await ItemMasterService(db_session, tenant_id).create_item(
        {
            "item_number": f"STD-{uuid4().hex[:6]}",
            "display_name": "Standard Cost Item",
            "item_type_code": "INVENTORY",
            "inventory": {"initial_cost": "4", "costing_method": "STANDARD"},
        }
    )
    item_id = str(item["id"])
    item_uuid = UUID(item_id)
    costing = CostingService(db_session, tenant_id)
    category = await costing.create_category(
        {"code": f"MAT-{uuid4().hex[:5]}", "name": "Material", "category_type": "MATERIAL"}
    )
    v1 = await costing.create_version(
        {"code": f"STDV1-{uuid4().hex[:5]}", "name": "Standard V1", "effective_from": "2026-01-01"}
    )
    await costing.upsert_planned_standards(
        v1["id"], {"lines": [{"item_id": item_id, "cost_category_id": category["id"], "unit_cost": "4"}]}
    )
    await costing.approve_version(v1["id"], {})
    await costing.activate_version(v1["id"])

    port = PostingPort(db_session, tenant_id)
    receipt = await port.post_receipt(
        transaction_date=__import__("datetime").date(2026, 10, 23),
        source_doc_type="ITEM_RECEIPT",
        source_doc_id=uuid4(),
        idempotency_key=f"std-receipt-{uuid4().hex}",
        movements=[
            {
                "item_id": item_id,
                "location_id": str(world["location_id"]),
                "inventory_status_id": str(world["status_id"]),
                "qty": "10",
                "movement_type": "RECEIPT",
                "source_line_ref": "1",
                "unit_cost": "5",
            }
        ],
    )
    assert receipt.get("transaction_id")
    cost_row = (
        await db_session.execute(
            text(
                "SELECT qty_on_hand, value_base, avg_cost FROM costing.item_cost "
                "WHERE tenant_id = :t AND item_id = :i AND location_id = :loc"
            ),
            {"t": tenant_id, "i": item_uuid, "loc": world["location_id"]},
        )
    ).mappings().one()
    assert cost_row["qty_on_hand"] == 10
    assert cost_row["value_base"] == 40
    assert cost_row["avg_cost"] == 4
    # F2: actual 5 vs standard 4 -> PURCHASE_PRICE variance +10 cost entry + OPEN cost_variance row.
    receipt_txn = receipt["transaction_id"]
    receipt_entries = (
        await db_session.execute(
            text(
                "SELECT movement_type, qty_delta, unit_cost, value_delta FROM costing.cost_ledger_entry "
                "WHERE tenant_id = :t AND inventory_transaction_id = :txn ORDER BY entry_seq"
            ),
            {"t": tenant_id, "txn": receipt_txn},
        )
    ).mappings().all()
    ppv_entries = [row for row in receipt_entries if row["movement_type"] == "VARIANCE"]
    assert len(ppv_entries) == 1
    assert ppv_entries[0]["value_delta"] == 10
    variance_rows = (
        await db_session.execute(
            text(
                "SELECT id, variance_type, amount_base, status, account_ref FROM costing.cost_variance "
                "WHERE tenant_id = :t AND inventory_transaction_id = :txn"
            ),
            {"t": tenant_id, "txn": receipt_txn},
        )
    ).mappings().all()
    assert len(variance_rows) == 1
    assert variance_rows[0]["variance_type"] == "PURCHASE_PRICE"
    assert variance_rows[0]["amount_base"] == 10
    assert variance_rows[0]["status"] == "OPEN"

    # Activating a new standard (6) revalues the on-hand 10 @4 -> 10 @6 via T-24 (+20).
    v2 = await costing.create_version(
        {"code": f"STDV2-{uuid4().hex[:5]}", "name": "Standard V2", "effective_from": "2026-01-01"}
    )
    await costing.upsert_planned_standards(
        v2["id"], {"lines": [{"item_id": item_id, "cost_category_id": category["id"], "unit_cost": "6"}]}
    )
    await costing.approve_version(v2["id"], {})
    activated = await costing.activate_version(v2["id"])
    assert activated.get("revaluation_id")
    reval_txn = activated.get("revaluation_transaction_id")
    assert reval_txn
    txn_row = (
        await db_session.execute(
            text(
                "SELECT transaction_type, total_value_base FROM inventory_ledger.inventory_transaction "
                "WHERE tenant_id = :t AND id = :id"
            ),
            {"t": tenant_id, "id": reval_txn},
        )
    ).mappings().one()
    assert txn_row["transaction_type"] == "T-24"
    assert txn_row["total_value_base"] == 20
    revalued = (
        await db_session.execute(
            text(
                "SELECT qty_on_hand, value_base, avg_cost FROM costing.item_cost "
                "WHERE tenant_id = :t AND item_id = :i AND location_id = :loc"
            ),
            {"t": tenant_id, "i": item_uuid, "loc": world["location_id"]},
        )
    ).mappings().one()
    assert revalued["qty_on_hand"] == 10
    assert revalued["value_base"] == 60
    assert revalued["avg_cost"] == 6
    # F1: T-02 reversal after T-24 succeeds, removes the carrying value (10 @ current standard 6)
    # and reverses PPV, leaving qty 0/value 0; the original PPV row is CLOSED.
    reversed_response = await ledger_client.post(
        f"/api/v1/inventory-transactions/{receipt_txn}/reverse",
        json={"reason": "reverse after revaluation"},
        headers=_headers(world),
    )
    assert reversed_response.status_code == 200, reversed_response.text
    reversal_txn = reversed_response.json()["transaction_id"]
    after = (
        await db_session.execute(
            text(
                "SELECT qty_on_hand, value_base FROM costing.item_cost "
                "WHERE tenant_id = :t AND item_id = :i AND location_id = :loc"
            ),
            {"t": tenant_id, "i": item_uuid, "loc": world["location_id"]},
        )
    ).mappings().one()
    assert after["qty_on_hand"] == 0
    assert after["value_base"] == 0
    reversal_entries = (
        await db_session.execute(
            text(
                "SELECT movement_type, qty_delta, value_delta FROM costing.cost_ledger_entry "
                "WHERE tenant_id = :t AND inventory_transaction_id = :txn ORDER BY entry_seq"
            ),
            {"t": tenant_id, "txn": reversal_txn},
        )
    ).mappings().all()
    assert {(row["movement_type"], row["value_delta"]) for row in reversal_entries} == {
        ("OUT", -60),
        ("VARIANCE", -10),
    }
    net_value = (
        await db_session.execute(
            text(
                "SELECT COALESCE(SUM(value_delta), 0) FROM costing.cost_ledger_entry "
                "WHERE tenant_id = :t AND inventory_transaction_line_id IN ("
                "  SELECT id FROM inventory_ledger.inventory_transaction_line "
                "  WHERE tenant_id = :t AND item_id = :i)"
            ),
            {"t": tenant_id, "i": item_uuid},
        )
    ).scalar_one()
    assert net_value == 0  # IN 40 + VARIANCE 10 + REVALUE 20 + OUT -60 + VARIANCE -10
    closed_variances = (
        await db_session.execute(
            text(
                "SELECT status, detail FROM costing.cost_variance "
                "WHERE tenant_id = :t AND inventory_transaction_id = :txn"
            ),
            {"t": tenant_id, "txn": receipt_txn},
        )
    ).mappings().all()
    assert len(closed_variances) == 1
    assert closed_variances[0]["status"] == "CLOSED"
    assert closed_variances[0]["detail"]["reversal_transaction_id"] == reversal_txn


async def test_standard_receipt_reversal_inside_superseded_window_uses_current_active_standard(
    ledger_client: Any, world: dict[str, Any], db_session: Any
) -> None:
    """F1 edge: original receipt date lies inside the now-SUPERSEDED standard window.

    Receipt day N under V1 (std 4, actual 5 → PPV +10), T-24 activates V2 (std 6) on a later day,
    then T-02 reverses the receipt (R-06 reversal date = original receipt date). The reversal must
    be valued at the *current ACTIVE* standard (6), not the as-of-window V1 standard (4), so the
    cost object returns to qty 0/value 0 and the original PPV is reversed/CLOSED.
    """
    from datetime import UTC, datetime, timedelta

    from app.modules.costing.service import CostingService
    from app.modules.inventory_ledger.facade import PostingPort
    from app.modules.item_master.service import ItemMasterService

    tenant_id = world["tenant_id"]
    today = datetime.now(UTC).date()
    receipt_date = today - timedelta(days=5)
    old_window_start = today - timedelta(days=10)
    item = await ItemMasterService(db_session, tenant_id).create_item(
        {
            "item_number": f"STDOLD-{uuid4().hex[:6]}",
            "display_name": "Standard Cost Item (old window reversal)",
            "item_type_code": "INVENTORY",
            "inventory": {"initial_cost": "4", "costing_method": "STANDARD"},
        }
    )
    item_id = str(item["id"])
    item_uuid = UUID(item_id)
    costing = CostingService(db_session, tenant_id)
    category = await costing.create_category(
        {"code": f"MAT-{uuid4().hex[:5]}", "name": "Material", "category_type": "MATERIAL"}
    )
    v1 = await costing.create_version(
        {"code": f"STDOLD1-{uuid4().hex[:5]}", "name": "Standard V1", "effective_from": old_window_start.isoformat()}
    )
    await costing.upsert_planned_standards(
        v1["id"], {"lines": [{"item_id": item_id, "cost_category_id": category["id"], "unit_cost": "4"}]}
    )
    await costing.approve_version(v1["id"], {})
    await costing.activate_version(v1["id"])
    # Activation stamps standard_cost.effective_from = today; backdate V1's window so the original
    # receipt date genuinely falls inside the historical (soon-to-be-superseded) V1 window.
    await db_session.execute(
        text(
            "UPDATE costing.standard_cost SET effective_from = :start, effective_to = NULL "
            "WHERE tenant_id = :t AND item_id = :i AND cost_version_id = :v"
        ),
        {"start": old_window_start, "t": tenant_id, "i": item_uuid, "v": UUID(str(v1["id"]))},
    )
    port = PostingPort(db_session, tenant_id)
    receipt = await port.post_receipt(
        transaction_date=receipt_date,
        source_doc_type="ITEM_RECEIPT",
        source_doc_id=uuid4(),
        idempotency_key=f"std-old-receipt-{uuid4().hex}",
        movements=[
            {
                "item_id": item_id,
                "location_id": str(world["location_id"]),
                "inventory_status_id": str(world["status_id"]),
                "qty": "10",
                "movement_type": "RECEIPT",
                "source_line_ref": "1",
                "unit_cost": "5",
            }
        ],
    )
    receipt_txn = receipt["transaction_id"]
    assert receipt_txn
    # T-24: activate V2 std 6 today → revalues on-hand 10 @4 -> 10 @6 (+20); V1 window closes yesterday.
    v2 = await costing.create_version(
        {"code": f"STDOLD2-{uuid4().hex[:5]}", "name": "Standard V2", "effective_from": today.isoformat()}
    )
    await costing.upsert_planned_standards(
        v2["id"], {"lines": [{"item_id": item_id, "cost_category_id": category["id"], "unit_cost": "6"}]}
    )
    await costing.approve_version(v2["id"], {})
    activated = await costing.activate_version(v2["id"])
    assert activated.get("revaluation_id")
    windows = (
        await db_session.execute(
            text(
                "SELECT sc.unit_cost, sc.effective_from, sc.effective_to, cv.status "
                "FROM costing.standard_cost sc "
                "JOIN costing.cost_version cv ON cv.tenant_id = sc.tenant_id AND cv.id = sc.cost_version_id "
                "WHERE sc.tenant_id = :t AND sc.item_id = :i ORDER BY sc.effective_from"
            ),
            {"t": tenant_id, "i": item_uuid},
        )
    ).mappings().all()
    old_window = next(row for row in windows if row["unit_cost"] == 4)
    new_window = next(row for row in windows if row["unit_cost"] == 6)
    assert old_window["status"] == "SUPERSEDED"
    assert old_window["effective_from"] <= receipt_date <= old_window["effective_to"]
    assert new_window["status"] == "ACTIVE"
    revalued = (
        await db_session.execute(
            text(
                "SELECT qty_on_hand, value_base, avg_cost FROM costing.item_cost "
                "WHERE tenant_id = :t AND item_id = :i AND location_id = :loc"
            ),
            {"t": tenant_id, "i": item_uuid, "loc": world["location_id"]},
        )
    ).mappings().one()
    assert revalued["qty_on_hand"] == 10
    assert revalued["value_base"] == 60
    assert revalued["avg_cost"] == 6

    reversed_response = await ledger_client.post(
        f"/api/v1/inventory-transactions/{receipt_txn}/reverse",
        json={"reason": "reverse after revaluation (receipt date inside old window)"},
        headers=_headers(world),
    )
    assert reversed_response.status_code == 200, reversed_response.text
    reversal_txn = reversed_response.json()["transaction_id"]
    after = (
        await db_session.execute(
            text(
                "SELECT qty_on_hand, value_base FROM costing.item_cost "
                "WHERE tenant_id = :t AND item_id = :i AND location_id = :loc"
            ),
            {"t": tenant_id, "i": item_uuid, "loc": world["location_id"]},
        )
    ).mappings().one()
    assert after["qty_on_hand"] == 0
    assert after["value_base"] == 0
    reversal_entries = (
        await db_session.execute(
            text(
                "SELECT movement_type, qty_delta, value_delta FROM costing.cost_ledger_entry "
                "WHERE tenant_id = :t AND inventory_transaction_id = :txn ORDER BY entry_seq"
            ),
            {"t": tenant_id, "txn": reversal_txn},
        )
    ).mappings().all()
    assert {(row["movement_type"], row["value_delta"]) for row in reversal_entries} == {
        ("OUT", -60),
        ("VARIANCE", -10),
    }
    net_value = (
        await db_session.execute(
            text(
                "SELECT COALESCE(SUM(value_delta), 0) FROM costing.cost_ledger_entry "
                "WHERE tenant_id = :t AND inventory_transaction_line_id IN ("
                "  SELECT id FROM inventory_ledger.inventory_transaction_line "
                "  WHERE tenant_id = :t AND item_id = :i)"
            ),
            {"t": tenant_id, "i": item_uuid},
        )
    ).scalar_one()
    assert net_value == 0  # IN 40 + VARIANCE 10 + REVALUE 20 + OUT -60 + VARIANCE -10
    closed_variances = (
        await db_session.execute(
            text(
                "SELECT status, detail FROM costing.cost_variance "
                "WHERE tenant_id = :t AND inventory_transaction_id = :txn"
            ),
            {"t": tenant_id, "txn": receipt_txn},
        )
    ).mappings().all()
    assert len(closed_variances) == 1
    assert closed_variances[0]["status"] == "CLOSED"
    assert closed_variances[0]["detail"]["reversal_transaction_id"] == reversal_txn


async def test_posting_void_transfer_is_409_invalid_state_no_side_effects(
    ledger_client: Any, world: dict[str, Any], db_session: Any
) -> None:
    """BUG-036 / m2: posting a VOID transfer is an explicit 409 INVALID_STATE_TRANSITION (no txn)."""
    destination = await _insert_location(db_session, world["tenant_id"], code=f"VOID-DEST-{uuid4().hex[:5]}")
    created = await ledger_client.post(
        "/api/v1/inventory-transfers",
        json={
            "transaction_date": "2026-10-23",
            "from_location_id": str(world["location_id"]),
            "to_location_id": str(destination),
            "lines": [
                {
                    "item_id": str(world["item_id"]),
                    "qty": "5",
                    "inventory_status_id": str(world["status_id"]),
                }
            ],
        },
        headers=_headers(world),
    )
    assert created.status_code == 201, created.text
    transfer_id = created.json()["id"]
    voided = await ledger_client.post(
        f"/api/v1/inventory-transfers/{transfer_id}/void", json={"reason": "cancelled"}, headers=_headers(world)
    )
    assert voided.status_code == 200, voided.text
    assert voided.json()["status"] == "VOID"

    before = await db_session.scalar(
        select(func.count()).select_from(ledger.inventory_transaction).where(
            ledger.inventory_transaction.c.tenant_id == world["tenant_id"]
        )
    )
    posted = await ledger_client.post(
        f"/api/v1/inventory-transfers/{transfer_id}/post", headers=_headers(world)
    )
    assert posted.status_code == 409, posted.text
    assert posted.json()["code"] == "INVALID_STATE_TRANSITION"
    after = await db_session.scalar(
        select(func.count()).select_from(ledger.inventory_transaction).where(
            ledger.inventory_transaction.c.tenant_id == world["tenant_id"]
        )
    )
    assert after == before
    read_back = await ledger_client.get(f"/api/v1/inventory-transfers/{transfer_id}", headers=world["headers"])
    assert read_back.json()["status"] == "VOID"
    assert read_back.json().get("posted_transaction_id") is None


async def test_average_receipt_reversal_matrix_restores_zero_value(
    ledger_client: Any, world: dict[str, Any], db_session: Any
) -> None:
    """BUG-007 matrix (AVERAGE): receipt 10 @5 -> T-02 removes exact receipt value, qty/value 0."""
    from app.modules.inventory_ledger.facade import PostingPort

    port = PostingPort(db_session, world["tenant_id"])
    receipt = await port.post_receipt(
        transaction_date=__import__("datetime").date(2026, 10, 23),
        source_doc_type="ITEM_RECEIPT",
        source_doc_id=uuid4(),
        idempotency_key=f"avg-receipt-{uuid4().hex}",
        movements=[
            {
                "item_id": str(world["item_id"]),
                "location_id": str(world["location_id"]),
                "inventory_status_id": str(world["status_id"]),
                "qty": "10",
                "movement_type": "RECEIPT",
                "source_line_ref": "1",
                "unit_cost": "5",
            }
        ],
    )
    reversed_response = await ledger_client.post(
        f"/api/v1/inventory-transactions/{receipt['transaction_id']}/reverse",
        json={"reason": "average reversal"},
        headers=_headers(world),
    )
    assert reversed_response.status_code == 200, reversed_response.text
    cost_row = (
        await db_session.execute(
            text(
                "SELECT qty_on_hand, value_base FROM costing.item_cost "
                "WHERE tenant_id = :t AND item_id = :i AND location_id = :loc"
            ),
            {"t": world["tenant_id"], "i": world["item_id"], "loc": world["location_id"]},
        )
    ).mappings().one()
    assert cost_row["qty_on_hand"] == 0
    assert cost_row["value_base"] == 0
    reversal_entries = (
        await db_session.execute(
            text(
                "SELECT movement_type, value_delta FROM costing.cost_ledger_entry "
                "WHERE tenant_id = :t AND inventory_transaction_id = :txn ORDER BY entry_seq"
            ),
            {"t": world["tenant_id"], "txn": reversed_response.json()["transaction_id"]},
        )
    ).mappings().all()
    assert [(row["movement_type"], row["value_delta"]) for row in reversal_entries] == [("OUT", -50)]
