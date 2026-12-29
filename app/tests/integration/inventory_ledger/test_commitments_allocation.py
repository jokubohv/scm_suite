"""Phase 3 (D-03 / M-10 / G-09 / G-10): commitment source of truth, allocation writer, derived balance.

Covers: allocation rows written on commit; ``inventory_balance.qty_committed`` derived from outstanding
commitments; release arithmetic uses the remaining qty and never over-releases or reopens a terminal
commitment; fulfilment consumes commitments and retires allocations; COMPLETE mode backorders the
uncovered remainder; ``reallocate`` actually moves allocations in priority order; serial allocations
are distinct while active; C-06/C-07 bounds hold on the fixtures.
"""

from __future__ import annotations

import uuid
from decimal import Decimal

import pytest
from sqlalchemy import text

pytestmark = pytest.mark.integration


def _seed_movement(world, qty: str = "10", unit_cost: str = "4") -> dict:
    return {
        "item_id": str(world["item_id"]),
        "location_id": str(world["location_id"]),
        "inventory_status_id": str(world["status_id"]),
        "qty": qty,
        "movement_type": "ADJUSTMENT",
        "unit_cost": unit_cost,
        "source_line_ref": "1",
    }


async def _post(ledger_client, world, movements, *, key: str | None = None, posting_type: str = "T-07"):
    response = await ledger_client.post(
        "/api/v1/inventory-transactions",
        json={"posting_type": posting_type, "transaction_date": "2026-10-23", "movements": movements},
        headers=world["headers"] | {"Idempotency-Key": key or f"p3-{uuid.uuid4().hex}"},
    )
    assert response.status_code == 201, response.text
    return response.json()


async def _balance(ledger_client, world) -> dict:
    response = await ledger_client.get(
        "/api/v1/inventory/balances",
        headers=world["headers"],
        params={
            "item_id": str(world["item_id"]),
            "location_id": str(world["location_id"]),
            "qty_class": "ON_HAND",
        },
    )
    assert response.status_code == 200, response.text
    aggregate = [
        row
        for row in response.json()["items"]
        if row["lot_id"] is None and row["serial_id"] is None
    ]
    assert len(aggregate) == 1, aggregate
    return aggregate[0]


async def _availability(ledger_client, world) -> dict:
    response = await ledger_client.get(
        "/api/v1/inventory/availability",
        headers=world["headers"],
        params={"item_id": str(world["item_id"]), "location_id": str(world["location_id"])},
    )
    assert response.status_code == 200, response.text
    return response.json()


async def _commit(ledger_client, world, *, qty: str, ref: str, key: str | None = None, **extra):
    payload = {
        "source_type": "SALES_ORDER",
        "source_line_ref": ref,
        "item_id": str(world["item_id"]),
        "location_id": str(world["location_id"]),
        "inventory_status_id": str(world["status_id"]),
        "qty": qty,
    }
    payload.update(extra)
    return await ledger_client.post(
        "/api/v1/inventory/commitments",
        json=payload,
        headers=world["headers"] | {"Idempotency-Key": key or f"commit-{uuid.uuid4().hex}"},
    )


async def _commitment(ledger_client, world, commitment_id: str) -> dict:
    response = await ledger_client.get(
        f"/api/v1/inventory/commitments/{commitment_id}", headers=world["headers"]
    )
    assert response.status_code == 200, response.text
    return response.json()


async def _fulfil(ledger_client, world, lines, *, key: str | None = None):
    return await ledger_client.post(
        "/api/v1/fulfillments",
        json={"transaction_date": "2026-10-23", "lines": lines},
        headers=world["headers"] | {"Idempotency-Key": key or f"fulfil-{uuid.uuid4().hex}"},
    )


def _active_allocations(commitment: dict) -> list[dict]:
    return [row for row in commitment["allocations"] if row["released_at"] is None]


async def test_commit_writes_allocation_and_derives_balance(ledger_client, world, db_session) -> None:
    await _post(ledger_client, world, [_seed_movement(world, "10")])

    first = await _commit(ledger_client, world, qty="4", ref="SO-1")
    assert first.status_code == 201, first.text
    first_body = first.json()
    assert first_body["status"] == "ACTIVE"
    assert Decimal(first_body["qty_committed"]) == Decimal("4")
    assert Decimal(first_body["qty_allocated"]) == Decimal("4")
    assert Decimal(first_body["qty_backordered"]) == Decimal("0")
    commitment_id = first_body["commitment_id"]

    # G-09: the writer created a real allocation row against the free on-hand position.
    detail = await _commitment(ledger_client, world, commitment_id)
    active = _active_allocations(detail)
    assert len(active) == 1 and Decimal(active[0]["qty"]) == Decimal("4")
    assert active[0]["allocation_seq"] == 1
    assert active[0]["lot_id"] is None and active[0]["serial_id"] is None
    assert detail["qty_backordered"] == "0"

    balance = await _balance(ledger_client, world)
    assert Decimal(balance["qty_on_hand"]) == Decimal("10")
    assert Decimal(balance["qty_committed"]) == Decimal("4")
    assert Decimal(balance["qty_available"]) == Decimal("6")

    # A second commitment allocates from the remaining free qty; balance committed is the sum.
    second = await _commit(ledger_client, world, qty="3", ref="SO-2")
    assert second.status_code == 201, second.text
    balance = await _balance(ledger_client, world)
    assert Decimal(balance["qty_committed"]) == Decimal("7")
    assert Decimal(balance["qty_available"]) == Decimal("3")

    # C-06 target: balance.qty_committed == Σ(qty_committed − qty_fulfilled − released_qty)
    # over ACTIVE/PARTIALLY_FULFILLED commitments at the key.
    row = (
        await db_session.execute(
            text(
                """
                SELECT b.qty_committed,
                       (SELECT coalesce(sum(greatest(c.qty_committed - c.qty_fulfilled - c.released_qty, 0)), 0)
                          FROM inventory_ledger.inventory_commitment c
                         WHERE c.tenant_id = b.tenant_id AND c.item_id = b.item_id
                           AND c.location_id = b.location_id
                           AND c.inventory_status_id = b.inventory_status_id
                           AND c.ownership = b.ownership
                           AND c.status IN ('ACTIVE','PARTIALLY_FULFILLED')) AS outstanding
                  FROM inventory_ledger.inventory_balance b
                 WHERE b.tenant_id = :tenant AND b.item_id = :item AND b.location_id = :location
                   AND b.qty_class = 'ON_HAND' AND b.lot_id IS NULL AND b.serial_id IS NULL
                """
            ),
            {"tenant": world["tenant_id"], "item": world["item_id"], "location": world["location_id"]},
        )
    ).mappings().one()
    assert Decimal(row["qty_committed"]) == Decimal(row["outstanding"]) == Decimal("7")

    # The commitment list endpoint filters by command-line source ref.
    listed = await ledger_client.get(
        "/api/v1/inventory/commitments",
        headers=world["headers"],
        params={"source_line_ref": "SO-2"},
    )
    assert listed.status_code == 200, listed.text
    assert [item["id"] for item in listed.json()["items"]] == [second.json()["commitment_id"]]

    # Default AVAILABLE commit mode still rejects more than available (status not weakened).
    over = await _commit(ledger_client, world, qty="4", ref="SO-3")
    assert over.status_code == 409, over.text
    balance = await _balance(ledger_client, world)
    assert Decimal(balance["qty_committed"]) == Decimal("7")
    assert Decimal(balance["qty_available"]) == Decimal("3")


async def test_release_uses_remaining_and_never_over_releases(ledger_client, world) -> None:
    await _post(ledger_client, world, [_seed_movement(world, "10")])
    created = await _commit(ledger_client, world, qty="4", ref="SO-REL-1")
    commitment_id = created.json()["commitment_id"]

    first = await ledger_client.post(
        f"/api/v1/inventory/commitments/{commitment_id}/release",
        json={"qty": "3"},
        headers=world["headers"] | {"Idempotency-Key": "rel-1"},
    )
    assert first.status_code == 200, first.text
    assert first.json()["released_qty"] == "3"
    assert first.json()["released_total"] == "3"
    assert first.json()["qty_outstanding"] == "1"
    assert first.json()["status"] == "ACTIVE"
    detail = await _commitment(ledger_client, world, commitment_id)
    assert detail["status"] == "ACTIVE" and detail["released_qty"] == "3"
    assert Decimal(detail["released_qty"]) <= Decimal(detail["qty_committed"])
    # The active allocation was shrunk from 4 to 1 rather than over-released.
    active = _active_allocations(detail)
    assert sum(Decimal(row["qty"]) for row in active) == Decimal("1")
    balance = await _balance(ledger_client, world)
    assert Decimal(balance["qty_committed"]) == Decimal("1")
    assert Decimal(balance["qty_available"]) == Decimal("9")
    assert Decimal(balance["qty_available"]) >= 0

    # G-10: releasing more than remains is a validation error and changes nothing.
    over = await ledger_client.post(
        f"/api/v1/inventory/commitments/{commitment_id}/release",
        json={"qty": "2"},
        headers=world["headers"] | {"Idempotency-Key": "rel-over"},
    )
    assert over.status_code == 422, over.text
    assert (await _commitment(ledger_client, world, commitment_id))["released_qty"] == "3"
    assert Decimal((await _balance(ledger_client, world))["qty_committed"]) == Decimal("1")

    # Releasing the remaining qty reaches RELEASED and retires the allocation.
    rest = await ledger_client.post(
        f"/api/v1/inventory/commitments/{commitment_id}/release",
        json={},
        headers=world["headers"] | {"Idempotency-Key": "rel-rest"},
    )
    assert rest.status_code == 200, rest.text
    assert rest.json()["status"] == "RELEASED"
    assert rest.json()["released_qty"] == "1"
    assert rest.json()["released_total"] == "4"
    assert rest.json()["qty_outstanding"] == "0"
    detail = await _commitment(ledger_client, world, commitment_id)
    assert detail["status"] == "RELEASED" and detail["released_at"] is not None
    assert _active_allocations(detail) == []
    balance = await _balance(ledger_client, world)
    assert Decimal(balance["qty_committed"]) == Decimal("0")
    assert Decimal(balance["qty_available"]) == Decimal("10")

    # Repeated release is an idempotent no-op: it never over-releases and never reopens the state.
    repeat = await ledger_client.post(
        f"/api/v1/inventory/commitments/{commitment_id}/release",
        json={"qty": "4"},
        headers=world["headers"] | {"Idempotency-Key": "rel-repeat"},
    )
    assert repeat.status_code == 200, repeat.text
    assert repeat.json()["status"] == "RELEASED"
    assert repeat.json()["released_qty"] == "0"
    assert repeat.json()["released_total"] == "4"
    assert repeat.json().get("replayed") is True
    detail = await _commitment(ledger_client, world, commitment_id)
    assert Decimal(detail["released_qty"]) == Decimal("4")
    assert detail["status"] == "RELEASED"
    balance = await _balance(ledger_client, world)
    assert Decimal(balance["qty_committed"]) == Decimal("0")
    assert Decimal(balance["qty_on_hand"]) == Decimal("10")


async def test_fulfilment_consumes_commitment_and_retires_allocations(ledger_client, world) -> None:
    await _post(ledger_client, world, [_seed_movement(world, "10")])
    created = await _commit(ledger_client, world, qty="6", ref="SO-FUL-1")
    commitment_id = created.json()["commitment_id"]

    line = {
        "item_id": str(world["item_id"]),
        "location_id": str(world["location_id"]),
        "inventory_status_id": str(world["status_id"]),
        "qty": "2",
        "commitment_id": commitment_id,
    }
    first = await _fulfil(ledger_client, world, [line], key="fulfil-1")
    assert first.status_code == 201, first.text
    assert first.json()["transaction_id"]
    assert Decimal(first.json()["backordered_qty"]) == Decimal("0")

    detail = await _commitment(ledger_client, world, commitment_id)
    assert detail["status"] == "PARTIALLY_FULFILLED"
    assert Decimal(detail["qty_fulfilled"]) == Decimal("2")
    assert Decimal(detail["qty_backordered"]) == Decimal("0")
    active = _active_allocations(detail)
    assert sum(Decimal(row["qty"]) for row in active) == Decimal("4")
    balance = await _balance(ledger_client, world)
    assert Decimal(balance["qty_on_hand"]) == Decimal("8")
    # D-03: the balance committed is derived from outstanding (6 - 2 = 4), not left at 6.
    assert Decimal(balance["qty_committed"]) == Decimal("4")
    assert Decimal(balance["qty_available"]) == Decimal("4")

    # Over-fulfilment is rejected before posting anything.
    over_line = dict(line, qty="5")
    over = await _fulfil(ledger_client, world, [over_line], key="fulfil-over")
    assert over.status_code == 422, over.text
    detail = await _commitment(ledger_client, world, commitment_id)
    assert Decimal(detail["qty_fulfilled"]) == Decimal("2")
    balance = await _balance(ledger_client, world)
    assert Decimal(balance["qty_on_hand"]) == Decimal("8")
    assert Decimal(balance["qty_committed"]) == Decimal("4")

    # Consuming the rest reaches FULFILLED, releases the last allocation and clears committed.
    rest = await _fulfil(ledger_client, world, [dict(line, qty="4")], key="fulfil-2")
    assert rest.status_code == 201, rest.text
    detail = await _commitment(ledger_client, world, commitment_id)
    assert detail["status"] == "FULFILLED"
    assert Decimal(detail["qty_fulfilled"]) == Decimal("6")
    assert _active_allocations(detail) == []
    balance = await _balance(ledger_client, world)
    assert Decimal(balance["qty_on_hand"]) == Decimal("4")
    assert Decimal(balance["qty_committed"]) == Decimal("0")
    assert Decimal(balance["qty_available"]) == Decimal("4")

    # Completing a terminal commitment is an invalid state transition, not a second fulfilment.
    again = await _fulfil(ledger_client, world, [dict(line, qty="1")], key="fulfil-terminal")
    assert again.status_code == 409, again.text
    assert Decimal((await _balance(ledger_client, world))["qty_on_hand"]) == Decimal("4")


async def test_fulfilment_idempotent_replay_does_not_double_consume(ledger_client, world) -> None:
    await _post(ledger_client, world, [_seed_movement(world, "10")])
    created = await _commit(ledger_client, world, qty="6", ref="SO-IDEM-1")
    commitment_id = created.json()["commitment_id"]
    line = {
        "item_id": str(world["item_id"]),
        "location_id": str(world["location_id"]),
        "inventory_status_id": str(world["status_id"]),
        "qty": "2",
        "commitment_id": commitment_id,
    }
    first = await _fulfil(ledger_client, world, [line], key="idem-fulfil-1")
    assert first.status_code == 201, first.text
    replay = await _fulfil(ledger_client, world, [line], key="idem-fulfil-1")
    assert replay.status_code == 201, replay.text
    assert replay.json()["transaction_id"] == first.json()["transaction_id"]

    detail = await _commitment(ledger_client, world, commitment_id)
    assert Decimal(detail["qty_fulfilled"]) == Decimal("2")  # not 4: the replay consumed nothing
    assert detail["status"] == "PARTIALLY_FULFILLED"
    assert sum(Decimal(row["qty"]) for row in _active_allocations(detail)) == Decimal("4")
    balance = await _balance(ledger_client, world)
    assert Decimal(balance["qty_on_hand"]) == Decimal("8")
    assert Decimal(balance["qty_committed"]) == Decimal("4")

    # A replayed retry of the completing fulfilment also returns the original T-12 (the commitment
    # is terminal, but replay is resolved from the idempotency key before any state validation).
    rest = await _fulfil(ledger_client, world, [dict(line, qty="4")], key="idem-fulfil-2")
    assert rest.status_code == 201, rest.text
    rest_replay = await _fulfil(ledger_client, world, [dict(line, qty="4")], key="idem-fulfil-2")
    assert rest_replay.status_code == 201, rest_replay.text
    assert rest_replay.json()["transaction_id"] == rest.json()["transaction_id"]
    detail = await _commitment(ledger_client, world, commitment_id)
    assert detail["status"] == "FULFILLED"
    assert Decimal(detail["qty_fulfilled"]) == Decimal("6")
    assert Decimal((await _balance(ledger_client, world))["qty_on_hand"]) == Decimal("4")


async def test_complete_mode_backorders_and_reallocate_moves_allocations(ledger_client, world, db_session) -> None:
    await _post(ledger_client, world, [_seed_movement(world, "5")])

    # Highest priority is committed last, so a priority re-run must move stock to it.
    low = await _commit(ledger_client, world, qty="4", ref="REL-A", priority=100)
    assert low.status_code == 201, low.text
    assert Decimal(low.json()["qty_allocated"]) == Decimal("4")
    assert Decimal(low.json()["qty_backordered"]) == Decimal("0")

    high = await _commit(
        ledger_client, world, qty="4", ref="REL-B", priority=1, commit_mode="COMPLETE"
    )
    assert high.status_code == 201, high.text
    high_body = high.json()
    assert high_body["status"] == "ACTIVE"
    assert Decimal(high_body["qty_committed"]) == Decimal("4")
    assert Decimal(high_body["qty_allocated"]) == Decimal("1")
    assert Decimal(high_body["qty_backordered"]) == Decimal("3")

    low_id, high_id = low.json()["commitment_id"], high_body["commitment_id"]
    balance = await _balance(ledger_client, world)
    assert Decimal(balance["qty_on_hand"]) == Decimal("5")
    # Outstanding commitments are the source of truth: 4 + 4 = 8 even though only 5 are on hand.
    assert Decimal(balance["qty_committed"]) == Decimal("8")
    assert Decimal(balance["qty_available"]) == Decimal("0")
    # Review 11 MAJOR-3 / M-08: the balance + availability backordered projection mirrors the
    # outstanding commitment backorder (high: 1 allocated of 4 -> 3 backordered), not a 0 placeholder.
    assert Decimal(balance["qty_backordered"]) == Decimal("3")
    availability = await _availability(ledger_client, world)
    assert Decimal(availability["backordered"]) == Decimal("3")

    # C-06 bounds on the backordered commitment: fulfilled + released + backordered <= committed.
    rows = (
        await db_session.execute(
            text(
                "SELECT qty_committed, qty_fulfilled, released_qty, qty_backordered "
                "FROM inventory_ledger.inventory_commitment WHERE tenant_id = :tenant"
            ),
            {"tenant": world["tenant_id"]},
        )
    ).mappings().all()
    for row in rows:
        assert Decimal(row["released_qty"]) <= Decimal(row["qty_committed"])
        assert (
            Decimal(row["qty_fulfilled"]) + Decimal(row["released_qty"]) + Decimal(row["qty_backordered"])
            <= Decimal(row["qty_committed"])
        )

    reallocate = await ledger_client.post(
        "/api/v1/inventory/commitments/reallocate",
        json={"item_id": str(world["item_id"]), "location_id": str(world["location_id"])},
        headers=world["headers"] | {"Idempotency-Key": "realloc-1"},
    )
    assert reallocate.status_code == 200, reallocate.text
    body = reallocate.json()
    assert body["status"] == "OK"
    assert set(body["moved"]) == {low_id, high_id}
    assert Decimal(body["allocated_qty"]) == Decimal("5")
    assert Decimal(body["backordered_qty"]) == Decimal("3")

    # Priority order now covers the high-priority commitment in full; the low one is short.
    low_detail = await _commitment(ledger_client, world, low_id)
    high_detail = await _commitment(ledger_client, world, high_id)
    assert sum(Decimal(row["qty"]) for row in _active_allocations(high_detail)) == Decimal("4")
    assert Decimal(high_detail["qty_backordered"]) == Decimal("0")
    assert sum(Decimal(row["qty"]) for row in _active_allocations(low_detail)) == Decimal("1")
    assert Decimal(low_detail["qty_backordered"]) == Decimal("3")
    assert Decimal((await _balance(ledger_client, world))["qty_committed"]) == Decimal("8")
    # After reallocation the projected backorder follows the commitments (low: 3, high: 0).
    balance = await _balance(ledger_client, world)
    assert Decimal(balance["qty_backordered"]) == Decimal("3")
    assert Decimal((await _availability(ledger_client, world))["backordered"]) == Decimal("3")

    # New stock arrives; reallocate covers the backorder (allocation sum == outstanding).
    await _post(ledger_client, world, [_seed_movement(world, "3")])
    assert Decimal((await _balance(ledger_client, world))["qty_on_hand"]) == Decimal("8")
    # Without an explicit reallocate the commitment backorder is unchanged, so the projection is too.
    assert Decimal((await _balance(ledger_client, world))["qty_backordered"]) == Decimal("3")
    assert Decimal((await _availability(ledger_client, world))["backordered"]) == Decimal("3")
    again = await ledger_client.post(
        "/api/v1/inventory/commitments/reallocate",
        json={"item_id": str(world["item_id"]), "location_id": str(world["location_id"])},
        headers=world["headers"] | {"Idempotency-Key": "realloc-2"},
    )
    assert again.status_code == 200, again.text
    assert Decimal(again.json()["backordered_qty"]) == Decimal("0")
    assert Decimal(again.json()["allocated_qty"]) == Decimal("8")
    low_detail = await _commitment(ledger_client, world, low_id)
    assert Decimal(low_detail["qty_backordered"]) == Decimal("0")
    assert sum(Decimal(row["qty"]) for row in _active_allocations(low_detail)) == Decimal("4")
    balance = await _balance(ledger_client, world)
    assert Decimal(balance["qty_backordered"]) == Decimal("0")
    assert Decimal((await _availability(ledger_client, world))["backordered"]) == Decimal("0")

    # The high-priority commitment can now be fulfilled in full (4); the low one stays reserved.
    fulfil = await _fulfil(
        ledger_client,
        world,
        [
            {
                "item_id": str(world["item_id"]),
                "location_id": str(world["location_id"]),
                "inventory_status_id": str(world["status_id"]),
                "qty": "4",
                "commitment_id": high_id,
            }
        ],
        key="fulfil-high",
    )
    assert fulfil.status_code == 201, fulfil.text
    assert (await _commitment(ledger_client, world, high_id))["status"] == "FULFILLED"
    balance = await _balance(ledger_client, world)
    assert Decimal(balance["qty_on_hand"]) == Decimal("4")
    assert Decimal(balance["qty_committed"]) == Decimal("4")
    assert Decimal(balance["qty_available"]) == Decimal("0")
    assert Decimal(balance["qty_backordered"]) == Decimal("0")
    assert Decimal((await _availability(ledger_client, world))["backordered"]) == Decimal("0")


async def test_backordered_commitment_fulfilled_after_restock_without_reallocate(ledger_client, world) -> None:
    """Review 11 MAJOR-1: restock then fulfil a COMPLETE commitment without an explicit reallocate."""
    await _post(ledger_client, world, [_seed_movement(world, "5", "4")])

    low = await _commit(ledger_client, world, qty="4", ref="BO-LOW", priority=100)
    assert low.status_code == 201, low.text
    high = await _commit(
        ledger_client, world, qty="4", ref="BO-HIGH", priority=1, commit_mode="COMPLETE"
    )
    assert high.status_code == 201, high.text
    assert Decimal(high.json()["qty_allocated"]) == Decimal("1")
    assert Decimal(high.json()["qty_backordered"]) == Decimal("3")
    high_id = high.json()["commitment_id"]

    balance = await _balance(ledger_client, world)
    assert Decimal(balance["qty_on_hand"]) == Decimal("5")
    assert Decimal(balance["qty_committed"]) == Decimal("8")
    assert Decimal(balance["qty_available"]) == Decimal("0")
    assert Decimal(balance["qty_backordered"]) == Decimal("3")

    # Stock arrives. No reallocate call: the backordered commitment is still 1 allocated / 3 backordered.
    await _post(ledger_client, world, [_seed_movement(world, "3", "4")])
    balance = await _balance(ledger_client, world)
    assert Decimal(balance["qty_on_hand"]) == Decimal("8")
    assert Decimal(balance["qty_committed"]) == Decimal("8")
    assert Decimal(balance["qty_backordered"]) == Decimal("3")
    high_detail = await _commitment(ledger_client, world, high_id)
    assert Decimal(high_detail["qty_backordered"]) == Decimal("3")
    assert sum(Decimal(row["qty"]) for row in _active_allocations(high_detail)) == Decimal("1")

    # Fulfilling the backordered commitment must succeed (previously 409 "allocation is short by 3"):
    # the top-up runs against the pre-posting on-hand, then the T-12 issues the stock.
    fulfil = await _fulfil(
        ledger_client,
        world,
        [
            {
                "item_id": str(world["item_id"]),
                "location_id": str(world["location_id"]),
                "inventory_status_id": str(world["status_id"]),
                "qty": "4",
                "commitment_id": high_id,
            }
        ],
        key="fulfil-backorder-restock",
    )
    assert fulfil.status_code == 201, fulfil.text
    assert fulfil.json()["transaction_id"]
    assert Decimal(fulfil.json()["backordered_qty"]) == Decimal("0")

    high_detail = await _commitment(ledger_client, world, high_id)
    assert high_detail["status"] == "FULFILLED"
    assert Decimal(high_detail["qty_fulfilled"]) == Decimal("4")
    assert Decimal(high_detail["qty_backordered"]) == Decimal("0")
    assert _active_allocations(high_detail) == []
    low_detail = await _commitment(ledger_client, world, low.json()["commitment_id"])
    assert low_detail["status"] == "ACTIVE"
    assert sum(Decimal(row["qty"]) for row in _active_allocations(low_detail)) == Decimal("4")

    balance = await _balance(ledger_client, world)
    assert Decimal(balance["qty_on_hand"]) == Decimal("4")
    assert Decimal(balance["qty_committed"]) == Decimal("4")  # only the low-priority commitment remains
    assert Decimal(balance["qty_available"]) == Decimal("0")
    assert Decimal(balance["qty_backordered"]) == Decimal("0")
    availability = await _availability(ledger_client, world)
    assert Decimal(availability["on_hand"]) == Decimal("4")
    assert Decimal(availability["committed"]) == Decimal("4")
    assert Decimal(availability["backordered"]) == Decimal("0")

    # The completed commitment is terminal: a second fulfilment is rejected, stock untouched.
    again = await _fulfil(
        ledger_client,
        world,
        [
            {
                "item_id": str(world["item_id"]),
                "location_id": str(world["location_id"]),
                "inventory_status_id": str(world["status_id"]),
                "qty": "1",
                "commitment_id": high_id,
            }
        ],
        key="fulfil-backorder-again",
    )
    assert again.status_code == 409, again.text
    assert Decimal((await _balance(ledger_client, world))["qty_on_hand"]) == Decimal("4")


async def test_partially_released_backordered_commitment_fulfils_after_restock(ledger_client, world) -> None:
    """Review 11 MAJOR-1 follow-up: partial release + backorder + restock, then fulfil without reallocate."""
    await _post(ledger_client, world, [_seed_movement(world, "5", "4")])
    low = await _commit(ledger_client, world, qty="4", ref="PR-LOW", priority=100)
    assert low.status_code == 201, low.text
    high = await _commit(
        ledger_client, world, qty="4", ref="PR-HIGH", priority=1, commit_mode="COMPLETE"
    )
    assert high.status_code == 201, high.text
    high_id = high.json()["commitment_id"]
    assert Decimal(high.json()["qty_allocated"]) == Decimal("1")
    assert Decimal(high.json()["qty_backordered"]) == Decimal("3")

    # Release 1 of the high-priority commitment: outstanding 3, its only allocation is retired -> 3 backordered.
    released = await ledger_client.post(
        f"/api/v1/inventory/commitments/{high_id}/release",
        json={"qty": "1"},
        headers=world["headers"] | {"Idempotency-Key": "pr-release-1"},
    )
    assert released.status_code == 200, released.text
    assert released.json()["status"] == "ACTIVE"
    assert released.json()["qty_outstanding"] == "3"
    high_detail = await _commitment(ledger_client, world, high_id)
    assert Decimal(high_detail["released_qty"]) == Decimal("1")
    assert Decimal(high_detail["qty_backordered"]) == Decimal("3")
    assert _active_allocations(high_detail) == []

    balance = await _balance(ledger_client, world)
    assert Decimal(balance["qty_committed"]) == Decimal("7")  # low 4 + high 3
    assert Decimal(balance["qty_backordered"]) == Decimal("3")
    assert Decimal((await _availability(ledger_client, world))["backordered"]) == Decimal("3")

    # Restock 3; fulfil the remaining 3 of the partially-released, backordered commitment directly.
    await _post(ledger_client, world, [_seed_movement(world, "3", "4")])
    assert Decimal((await _balance(ledger_client, world))["qty_on_hand"]) == Decimal("8")
    fulfil = await _fulfil(
        ledger_client,
        world,
        [
            {
                "item_id": str(world["item_id"]),
                "location_id": str(world["location_id"]),
                "inventory_status_id": str(world["status_id"]),
                "qty": "3",
                "commitment_id": high_id,
            }
        ],
        key="pr-fulfil-high",
    )
    assert fulfil.status_code == 201, fulfil.text
    high_detail = await _commitment(ledger_client, world, high_id)
    # 1 of 4 was released and the remaining 3 fulfilled: the terminal state is RELEASED (not all
    # committed qty was fulfilled); outstanding is 0 either way and the balance excludes it.
    assert high_detail["status"] == "RELEASED"
    assert Decimal(high_detail["qty_fulfilled"]) == Decimal("3")
    assert Decimal(high_detail["released_qty"]) == Decimal("1")
    assert Decimal(high_detail["qty_backordered"]) == Decimal("0")
    assert _active_allocations(high_detail) == []

    balance = await _balance(ledger_client, world)
    assert Decimal(balance["qty_on_hand"]) == Decimal("5")
    assert Decimal(balance["qty_committed"]) == Decimal("4")  # low only
    assert Decimal(balance["qty_available"]) == Decimal("1")
    assert Decimal(balance["qty_backordered"]) == Decimal("0")
    low_detail = await _commitment(ledger_client, world, low.json()["commitment_id"])
    assert sum(Decimal(row["qty"]) for row in _active_allocations(low_detail)) == Decimal("4")


async def test_commit_mode_none_creates_no_reservation(ledger_client, world, db_session) -> None:
    await _post(ledger_client, world, [_seed_movement(world, "5")])
    skipped = await _commit(ledger_client, world, qty="2", ref="SO-NONE", commit_mode="NONE")
    assert skipped.status_code == 201, skipped.text
    body = skipped.json()
    assert body["status"] == "NOT_COMMITTED"
    assert body["commitment_id"] is None
    assert Decimal(body["qty_committed"]) == Decimal("0")
    count = (
        await db_session.execute(
            text(
                "SELECT count(*) FROM inventory_ledger.inventory_commitment "
                "WHERE tenant_id = :tenant AND source_line_ref = 'SO-NONE'"
            ),
            {"tenant": world["tenant_id"]},
        )
    ).scalar_one()
    assert int(count) == 0
    balance = await _balance(ledger_client, world)
    assert Decimal(balance["qty_committed"]) == Decimal("0")
    assert Decimal(balance["qty_available"]) == Decimal("5")


async def test_serial_allocations_are_distinct_while_active(ledger_client, world, db_session) -> None:
    serial_ids = []
    for _ in range(2):
        serial_id = uuid.uuid4()
        await db_session.execute(
            text(
                "INSERT INTO traceability.serial_number (id, tenant_id, item_id, serial_number, state, ownership) "
                "VALUES (:id, :tenant, :item, :number, 'AVAILABLE', 'OWNED')"
            ),
            {
                "id": serial_id,
                "tenant": world["tenant_id"],
                "item": world["item_id"],
                "number": f"SN-{uuid.uuid4().hex[:10]}",
            },
        )
        serial_ids.append(str(serial_id))
    receipt = await ledger_client.post(
        "/api/v1/inventory-transactions",
        json={
            "posting_type": "T-01",
            "transaction_date": "2026-10-23",
            "movements": [
                {
                    "item_id": str(world["item_id"]),
                    "location_id": str(world["location_id"]),
                    "inventory_status_id": str(world["status_id"]),
                    "qty": "2",
                    "movement_type": "RECEIPT",
                    "source_line_ref": "1",
                    "details": [
                        {
                            "serial_id": serial_id,
                            "qty": "1",
                            "inventory_status_id": str(world["status_id"]),
                            "ownership": "OWNED",
                        }
                        for serial_id in serial_ids
                    ],
                }
            ],
        },
        headers=world["headers"] | {"Idempotency-Key": "serial-alloc-recv"},
    )
    assert receipt.status_code == 201, receipt.text

    first = await _commit(ledger_client, world, qty="1", ref="SN-SO-1")
    assert first.status_code == 201, first.text
    second = await _commit(ledger_client, world, qty="1", ref="SN-SO-2")
    assert second.status_code == 201, second.text

    first_detail = await _commitment(ledger_client, world, first.json()["commitment_id"])
    second_detail = await _commitment(ledger_client, world, second.json()["commitment_id"])
    first_allocs = _active_allocations(first_detail)
    second_allocs = _active_allocations(second_detail)
    assert len(first_allocs) == 1 and len(second_allocs) == 1
    assert first_allocs[0]["serial_id"] in serial_ids
    assert second_allocs[0]["serial_id"] in serial_ids
    # C-07: a serial is reserved at most once while its allocation is active.
    assert first_allocs[0]["serial_id"] != second_allocs[0]["serial_id"]
    active_serials = (
        await db_session.execute(
            text(
                "SELECT count(*) AS n, count(DISTINCT serial_id) AS distinct_serials "
                "FROM inventory_ledger.inventory_commitment_allocation "
                "WHERE tenant_id = :tenant AND serial_id IS NOT NULL AND released_at IS NULL"
            ),
            {"tenant": world["tenant_id"]},
        )
    ).mappings().one()
    assert int(active_serials["n"]) == 2 and int(active_serials["distinct_serials"]) == 2

    # The partial unique index backing the rule is installed (uq_alloc_active_serial).
    indexdef = (
        await db_session.execute(
            text(
                "SELECT indexdef FROM pg_indexes WHERE schemaname = 'inventory_ledger' "
                "AND indexname = 'uq_alloc_active_serial'"
            )
        )
    ).scalar_one()
    assert "UNIQUE" in indexdef and "serial_id IS NOT NULL" in indexdef and "released_at IS NULL" in indexdef

    # Third commit cannot be backed (no free serial/qty) in AVAILABLE mode.
    third = await _commit(ledger_client, world, qty="1", ref="SN-SO-3")
    assert third.status_code == 409, third.text


async def test_under_restock_backorder_fulfilment_reallocates_remaining_commitments(ledger_client, world) -> None:
    """R1: fulfilling a backorder from an under-restocked key must not leave commitments > on-hand.

    Scenario: 5 on-hand; low AVAILABLE commit 4; high COMPLETE commit 4 (1 allocated / 3 backordered);
    restock 1 (on-hand 6); fulfil high 4. The high fulfilment uses stock that was allocated to the low
    commitment; the low commitment's allocation must be rebuilt (2 allocated / 2 backordered) so that
    total committed (4) does not exceed on-hand (2) without a backorder.
    """
    await _post(ledger_client, world, [_seed_movement(world, "5", "4")])
    low = await _commit(ledger_client, world, qty="4", ref="R1-LOW", priority=100)
    assert low.status_code == 201, low.text
    high = await _commit(ledger_client, world, qty="4", ref="R1-HIGH", priority=1, commit_mode="COMPLETE")
    assert high.status_code == 201, high.text
    assert Decimal(high.json()["qty_allocated"]) == Decimal("1")
    assert Decimal(high.json()["qty_backordered"]) == Decimal("3")
    high_id = high.json()["commitment_id"]
    low_id = low.json()["commitment_id"]

    # Under-restock: only 1 arrives (on-hand 6), then the backordered commitment is fulfilled for 4.
    await _post(ledger_client, world, [_seed_movement(world, "1", "4")])
    fulfil = await _fulfil(
        ledger_client,
        world,
        [
            {
                "item_id": str(world["item_id"]),
                "location_id": str(world["location_id"]),
                "inventory_status_id": str(world["status_id"]),
                "qty": "4",
                "commitment_id": high_id,
            }
        ],
        key="r1-under-restock",
    )
    assert fulfil.status_code == 201, fulfil.text
    assert Decimal(fulfil.json()["backordered_qty"]) == Decimal("0")

    high_detail = await _commitment(ledger_client, world, high_id)
    assert high_detail["status"] == "FULFILLED" and _active_allocations(high_detail) == []

    low_detail = await _commitment(ledger_client, world, low_id)
    assert low_detail["status"] == "ACTIVE"
    low_alloc = sum(Decimal(row["qty"]) for row in _active_allocations(low_detail))
    assert low_alloc == Decimal("2"), low_detail
    assert Decimal(low_detail["qty_backordered"]) == Decimal("2")

    balance = await _balance(ledger_client, world)
    assert Decimal(balance["qty_on_hand"]) == Decimal("2")
    assert Decimal(balance["qty_committed"]) == Decimal("4")
    assert Decimal(balance["qty_available"]) == Decimal("0")
    assert Decimal(balance["qty_backordered"]) == Decimal("2")
    # Committed may exceed on-hand only because a backordered commitment exists (C-06 policy).
    assert Decimal(balance["qty_committed"]) <= Decimal(balance["qty_on_hand"]) or Decimal(balance["qty_backordered"]) > 0
    availability = await _availability(ledger_client, world)
    assert Decimal(availability["on_hand"]) == Decimal("2")
    assert Decimal(availability["committed"]) == Decimal("4")
    assert Decimal(availability["backordered"]) == Decimal("2")
