"""M-18 / C-08 serial projection writers: bins, IN_TRANSIT, removal state, allocation events.

Drives the real posting API on Postgres and checks ``traceability.serial_number`` /
``serial_number_history`` plus the C-08 helper (``app.modules.traceability_numbered.serial_c08``):
receipt / fulfillment / return, negative+positive adjustment, bin transfer, status change,
transfer-order DAP + EXW in-transit holder (state IN_TRANSIT), destination receive, commitment
allocations (COMMITTED / RELEASED / reallocate / fulfillment), and C-08 positive + negative fixtures.
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import text

from app.modules.traceability_numbered.serial_c08 import c08_serial_projection
from app.tests.integration.inventory_ledger.conftest import _insert_location, _insert_status
from app.tests.integration.inventory_ledger.test_transfer_order_flow import (
    _approve,
    _fulfil,
    _receive,
    _to,
)

pytestmark = pytest.mark.integration


# --------------------------------------------------------------------------- helpers


async def _serial(db_session, world, number: str, *, state: str = "UNKNOWN") -> uuid.UUID:
    serial_id = uuid.uuid4()
    await db_session.execute(
        text(
            "INSERT INTO traceability.serial_number (id, tenant_id, item_id, serial_number, state, ownership) "
            "VALUES (:id, :tenant, :item, :number, :state, 'OWNED')"
        ),
        {"id": serial_id, "tenant": world["tenant_id"], "item": world["item_id"], "number": number, "state": state},
    )
    return serial_id


async def _bin(db_session, tenant_id, location_id, code: str) -> uuid.UUID:
    bin_id = uuid.uuid4()
    await db_session.execute(
        text(
            "INSERT INTO traceability.bin (id, tenant_id, location_id, code, name, bin_type) "
            "VALUES (:id, :tenant, :location, :code, :name, 'STORAGE')"
        ),
        {"id": bin_id, "tenant": tenant_id, "location": location_id, "code": code, "name": code},
    )
    return bin_id


def _detail(world, serial_id, qty: str, *, bin_id=None, status_id=None, ownership: str = "OWNED") -> dict:
    detail = {
        "serial_id": str(serial_id), "qty": qty,
        "inventory_status_id": str(status_id or world["status_id"]), "ownership": ownership,
    }
    if bin_id is not None:
        detail["bin_id"] = str(bin_id)
    return detail


def _movement(world, qty: str, *, details, movement_type: str, location_id=None, status_id=None, **extra) -> dict:
    movement = {
        "item_id": str(world["item_id"]),
        "location_id": str(location_id or world["location_id"]),
        "inventory_status_id": str(status_id or world["status_id"]),
        "qty": qty, "movement_type": movement_type, "source_line_ref": "1",
        "details": details,
    }
    movement.update(extra)
    return movement


async def _post(client, world, posting_type: str, movements, *, key: str | None = None, date: str = "2026-10-23"):
    response = await client.post(
        "/api/v1/inventory-transactions",
        json={"posting_type": posting_type, "transaction_date": date, "movements": movements},
        headers=world["headers"] | {"Idempotency-Key": key or f"serial-{uuid.uuid4().hex}"},
    )
    assert response.status_code == 201, response.text
    return response.json()


async def _receipt(client, world, serials, *, bin_id=None, unit_cost: str = "5"):
    details = [_detail(world, serial_id, "1", bin_id=bin_id) for serial_id in serials]
    return await _post(
        client, world, "T-01",
        [_movement(world, str(len(serials)), details=details, movement_type="RECEIPT", unit_cost=unit_cost)],
    )


async def _projection(db_session, serial_id) -> dict:
    row = (
        await db_session.execute(
            text("SELECT * FROM traceability.serial_number WHERE id = :id"), {"id": serial_id}
        )
    ).mappings().one()
    return dict(row)


async def _events(db_session, serial_id) -> list[dict]:
    rows = (
        await db_session.execute(
            text(
                "SELECT * FROM traceability.serial_number_history WHERE serial_id = :id "
                "ORDER BY occurred_at ASC, id ASC"
            ),
            {"id": serial_id},
        )
    ).mappings().all()
    return [dict(row) for row in rows]


async def _assert_c08(db_session, world) -> dict:
    report = await c08_serial_projection(db_session, tenant_id=world["tenant_id"])
    assert report["ok"] is True, report
    assert report["violations"] == 0, report
    return report


async def _corrupt(db_session, statement: str, values: dict) -> None:
    """Simulate projection drift with the DM-TRACE-08 guard temporarily open (test only)."""
    await db_session.execute(text("SELECT set_config('traceability.projection_write', 'on', true)"))
    await db_session.execute(text(statement), values)
    await db_session.execute(text("SELECT set_config('traceability.projection_write', 'off', true)"))


# --------------------------------------------------------------------------- receipt / issue / return


async def test_serial_receipt_fulfillment_return_writes_projection_bins_and_history(
    ledger_client, world, db_session
):
    serial_a = await _serial(db_session, world, f"SN-A-{uuid.uuid4().hex[:6]}")
    serial_b = await _serial(db_session, world, f"SN-B-{uuid.uuid4().hex[:6]}")
    bin_a = await _bin(db_session, world["tenant_id"], world["location_id"], f"BIN-A-{uuid.uuid4().hex[:5]}")
    bin_b = await _bin(db_session, world["tenant_id"], world["location_id"], f"BIN-B-{uuid.uuid4().hex[:5]}")

    receipt = await _post(
        ledger_client, world, "T-01",
        [_movement(
            world, "2", movement_type="RECEIPT", unit_cost="5",
            details=[_detail(world, serial_a, "1", bin_id=bin_a), _detail(world, serial_b, "1", bin_id=bin_b)],
        )],
    )
    details = (
        await db_session.execute(
            text(
                "SELECT serial_id, inventory_transaction_line_id FROM inventory_ledger.inventory_transaction_detail "
                "WHERE inventory_transaction_id = :id"
            ),
            {"id": uuid.UUID(receipt["transaction_id"])},
        )
    ).mappings().all()
    by_serial = {row["serial_id"]: row["inventory_transaction_line_id"] for row in details}
    receipt_line_id = by_serial[serial_a]

    proj = await _projection(db_session, serial_a)
    assert proj["state"] == "AVAILABLE"
    assert proj["current_location_id"] == world["location_id"]
    assert proj["current_bin_id"] == bin_a
    assert proj["current_status_id"] == world["status_id"]
    assert proj["ownership"] == "OWNED"
    assert proj["last_transaction_id"] == uuid.UUID(receipt["transaction_id"])

    events = await _events(db_session, serial_a)
    assert [row["event"] for row in events] == ["RECEIVED"]
    first = events[0]
    assert first["from_location_id"] is None and first["from_bin_id"] is None and first["from_status_id"] is None
    assert first["to_location_id"] == world["location_id"]
    assert first["to_bin_id"] == bin_a
    assert first["to_status_id"] == world["status_id"]
    assert first["ownership"] == "OWNED"
    assert first["inventory_transaction_id"] == uuid.UUID(receipt["transaction_id"])
    assert first["inventory_transaction_line_id"] == receipt_line_id
    assert first["occurred_at"] is not None
    await _assert_c08(db_session, world)

    # T-12 fulfillment: serial leaves tracked stock -> FULFILLED, position + bin cleared.
    fulfillment = await _post(
        ledger_client, world, "T-12",
        [_movement(
            world, "-2", movement_type="FULFILLMENT",
            details=[_detail(world, serial_a, "-1"), _detail(world, serial_b, "-1")],
        )],
    )
    proj = await _projection(db_session, serial_a)
    assert proj["state"] == "FULFILLED"
    assert proj["current_location_id"] is None and proj["current_bin_id"] is None and proj["current_status_id"] is None
    assert proj["last_transaction_id"] == uuid.UUID(fulfillment["transaction_id"])
    events = await _events(db_session, serial_a)
    assert [row["event"] for row in events] == ["RECEIVED", "FULFILLED"]
    last = events[-1]
    assert last["from_location_id"] == world["location_id"] and last["from_bin_id"] == bin_a
    assert last["to_location_id"] is None and last["to_bin_id"] is None and last["to_status_id"] is None
    assert last["ownership"] == "OWNED"
    await _assert_c08(db_session, world)

    # T-13 return: serial comes back at a (different) bin -> AVAILABLE with RETURNED event.
    returned = await _post(
        ledger_client, world, "T-13",
        [_movement(world, "1", movement_type="RETURN", details=[_detail(world, serial_a, "1", bin_id=bin_b)])],
    )
    proj = await _projection(db_session, serial_a)
    assert proj["state"] == "AVAILABLE"
    assert proj["current_location_id"] == world["location_id"]
    assert proj["current_bin_id"] == bin_b
    assert proj["current_status_id"] == world["status_id"]
    assert proj["last_transaction_id"] == uuid.UUID(returned["transaction_id"])
    events = await _events(db_session, serial_a)
    assert [row["event"] for row in events] == ["RECEIVED", "FULFILLED", "RETURNED"]
    last = events[-1]
    assert last["from_location_id"] is None and last["from_bin_id"] is None
    assert last["to_location_id"] == world["location_id"] and last["to_bin_id"] == bin_b
    await _assert_c08(db_session, world)


# --------------------------------------------------------------------------- adjustment / bin / status


async def test_serial_adjustment_removal_scrapped_and_bin_status_moves(
    ledger_client, world, db_session
):
    serial_id = await _serial(db_session, world, f"SN-ADJ-{uuid.uuid4().hex[:6]}")
    bin_a = await _bin(db_session, world["tenant_id"], world["location_id"], f"BIN-1-{uuid.uuid4().hex[:5]}")
    bin_b = await _bin(db_session, world["tenant_id"], world["location_id"], f"BIN-2-{uuid.uuid4().hex[:5]}")
    hold_status = await _insert_status(db_session, world["tenant_id"], code=f"HOLD{uuid.uuid4().hex[:4]}")
    await _receipt(ledger_client, world, [serial_id], bin_id=bin_a)

    # Negative adjustment removes the serial from tracked stock: SCRAPPED, position/bin/status NULL.
    removed = await _post(
        ledger_client, world, "T-07",
        [_movement(world, "-1", movement_type="ADJUSTMENT", details=[_detail(world, serial_id, "-1", bin_id=bin_a)])],
    )
    proj = await _projection(db_session, serial_id)
    assert proj["state"] == "SCRAPPED"
    assert proj["current_location_id"] is None and proj["current_bin_id"] is None and proj["current_status_id"] is None
    assert proj["last_transaction_id"] == uuid.UUID(removed["transaction_id"])
    events = await _events(db_session, serial_id)
    assert events[-1]["event"] == "ADJUSTED"
    assert events[-1]["from_location_id"] == world["location_id"] and events[-1]["from_bin_id"] == bin_a
    assert events[-1]["to_location_id"] is None and events[-1]["to_bin_id"] is None and events[-1]["to_status_id"] is None
    await _assert_c08(db_session, world)

    # Positive adjustment re-adds it at a new bin: AVAILABLE at bin_b, ADJUSTED from NULL.
    readded = await _post(
        ledger_client, world, "T-07",
        [_movement(world, "1", movement_type="ADJUSTMENT", details=[_detail(world, serial_id, "1", bin_id=bin_b)])],
    )
    proj = await _projection(db_session, serial_id)
    assert proj["state"] == "AVAILABLE"
    assert proj["current_location_id"] == world["location_id"] and proj["current_bin_id"] == bin_b
    assert proj["current_status_id"] == world["status_id"]
    assert proj["last_transaction_id"] == uuid.UUID(readded["transaction_id"])
    events = await _events(db_session, serial_id)
    assert events[-1]["event"] == "ADJUSTED"
    assert events[-1]["from_location_id"] is None and events[-1]["from_bin_id"] is None
    assert events[-1]["to_location_id"] == world["location_id"] and events[-1]["to_bin_id"] == bin_b
    await _assert_c08(db_session, world)

    # T-29 bin transfer (two movements in one posting): final position = positive detail's bin (bin_a).
    moved_bin = await _post(
        ledger_client, world, "T-29",
        [
            _movement(world, "-1", movement_type="BIN_TRANSFER", details=[_detail(world, serial_id, "-1", bin_id=bin_b)]),
            _movement(world, "1", movement_type="BIN_TRANSFER", details=[_detail(world, serial_id, "1", bin_id=bin_a)]),
        ],
    )
    proj = await _projection(db_session, serial_id)
    assert proj["state"] == "AVAILABLE"
    assert proj["current_bin_id"] == bin_a and proj["current_location_id"] == world["location_id"]
    events = await _events(db_session, serial_id)
    assert events[-1]["event"] == "MOVED" and events[-1]["to_bin_id"] == bin_a
    assert events[-1]["inventory_transaction_id"] == uuid.UUID(moved_bin["transaction_id"])
    await _assert_c08(db_session, world)

    # T-30 status change: final status = positive detail's status; bin/location unchanged.
    changed = await _post(
        ledger_client, world, "T-30",
        [
            _movement(
                world, "-1", movement_type="STATUS_CHANGE",
                details=[_detail(world, serial_id, "-1", bin_id=bin_a)],
            ),
            _movement(
                world, "1", movement_type="STATUS_CHANGE", status_id=hold_status,
                details=[_detail(world, serial_id, "1", bin_id=bin_a, status_id=hold_status)],
            ),
        ],
    )
    proj = await _projection(db_session, serial_id)
    assert proj["state"] == "AVAILABLE"
    assert proj["current_status_id"] == hold_status and proj["current_bin_id"] == bin_a
    assert proj["current_location_id"] == world["location_id"]
    events = await _events(db_session, serial_id)
    assert events[-1]["event"] == "MOVED" and events[-1]["to_status_id"] == hold_status
    assert events[-1]["inventory_transaction_id"] == uuid.UUID(changed["transaction_id"])
    await _assert_c08(db_session, world)


# --------------------------------------------------------------------------- transfer orders (D-02)


async def _seed_stock_for_to(ledger_client, world, serials, bin_from):
    details = [_detail(world, serial_id, "1", bin_id=bin_from) for serial_id in serials]
    await _post(
        ledger_client, world, "T-01",
        [_movement(world, "2", movement_type="RECEIPT", unit_cost="5", details=details)],
    )


async def _create_to(ledger_client, world, destination, serials, bin_from, bin_to, *, ownership: str):
    return await _to(
        ledger_client, world, destination,
        lines=[{
            "item_id": str(world["item_id"]), "qty_requested": "2",
            "serial_ids": [str(serial_id) for serial_id in serials],
            "bin_from_id": str(bin_from), "bin_to_id": str(bin_to),
        }],
        ownership=ownership,
    )


async def test_serial_to_dap_in_transit_at_source_then_received_at_destination(
    ledger_client, world, db_session
):
    destination = await _insert_location(db_session, world["tenant_id"], code=f"SN-DAP-{uuid.uuid4().hex[:5]}")
    bin_from = await _bin(db_session, world["tenant_id"], world["location_id"], f"BF-{uuid.uuid4().hex[:5]}")
    bin_to = await _bin(db_session, world["tenant_id"], destination, f"BT-{uuid.uuid4().hex[:5]}")
    serials = [
        await _serial(db_session, world, f"SN-DAP-{uuid.uuid4().hex[:6]}"),
        await _serial(db_session, world, f"SN-DAP-{uuid.uuid4().hex[:6]}"),
    ]
    await _seed_stock_for_to(ledger_client, world, serials, bin_from)
    await _assert_c08(db_session, world)

    order = await _create_to(ledger_client, world, destination, serials, bin_from, bin_to, ownership="DAP")
    await _approve(ledger_client, world, order["id"])
    # Approve commits source stock: serial allocations -> COMMITTED (positioning unchanged).
    for serial_id in serials:
        proj = await _projection(db_session, serial_id)
        assert proj["state"] == "COMMITTED"
        assert proj["current_location_id"] == world["location_id"] and proj["current_bin_id"] == bin_from
        events = await _events(db_session, serial_id)
        assert [row["event"] for row in events] == ["RECEIVED", "COMMITTED"]
        assert events[-1]["to_location_id"] == world["location_id"] and events[-1]["to_bin_id"] == bin_from
    await _assert_c08(db_session, world)

    fulfilled = await _fulfil(ledger_client, world, order["id"], [{"line_number": 1}])
    assert fulfilled.status_code == 200, fulfilled.text
    # DAP: the source location owns the serial in transit -> IN_TRANSIT at SOURCE, bin cleared.
    for serial_id in serials:
        proj = await _projection(db_session, serial_id)
        assert proj["state"] == "IN_TRANSIT"
        assert proj["current_location_id"] == world["location_id"], "DAP holder is the source"
        assert proj["current_bin_id"] is None
        events = await _events(db_session, serial_id)
        assert events[-1]["event"] == "MOVED"
        assert events[-1]["to_location_id"] == world["location_id"] and events[-1]["to_bin_id"] is None
        assert "RELEASED" not in [row["event"] for row in events]
    await _assert_c08(db_session, world)

    received = await _receive(ledger_client, world, order["id"], [{"line_number": 1}])
    assert received.status_code == 200, received.text
    for serial_id in serials:
        proj = await _projection(db_session, serial_id)
        assert proj["state"] == "AVAILABLE"
        assert proj["current_location_id"] == destination and proj["current_bin_id"] == bin_to
        assert proj["current_status_id"] == world["status_id"]
        events = await _events(db_session, serial_id)
        assert events[-1]["event"] == "MOVED"
        assert events[-1]["to_location_id"] == destination and events[-1]["to_bin_id"] == bin_to
    await _assert_c08(db_session, world)


async def test_serial_to_exw_in_transit_at_destination_then_received(ledger_client, world, db_session):
    destination = await _insert_location(db_session, world["tenant_id"], code=f"SN-EXW-{uuid.uuid4().hex[:5]}")
    bin_from = await _bin(db_session, world["tenant_id"], world["location_id"], f"BXF-{uuid.uuid4().hex[:5]}")
    bin_to = await _bin(db_session, world["tenant_id"], destination, f"BXT-{uuid.uuid4().hex[:5]}")
    serials = [
        await _serial(db_session, world, f"SN-EXW-{uuid.uuid4().hex[:6]}"),
        await _serial(db_session, world, f"SN-EXW-{uuid.uuid4().hex[:6]}"),
    ]
    await _seed_stock_for_to(ledger_client, world, serials, bin_from)
    order = await _create_to(ledger_client, world, destination, serials, bin_from, bin_to, ownership="EXW")
    await _approve(ledger_client, world, order["id"])
    await _assert_c08(db_session, world)

    fulfilled = await _fulfil(ledger_client, world, order["id"], [{"line_number": 1}])
    assert fulfilled.status_code == 200, fulfilled.text
    # EXW: ownership moves at shipping -> the DESTINATION is the D-02 holder; IN_TRANSIT at dest.
    for serial_id in serials:
        proj = await _projection(db_session, serial_id)
        assert proj["state"] == "IN_TRANSIT"
        assert proj["current_location_id"] == destination, "EXW holder is the destination"
        assert proj["current_bin_id"] is None
        events = await _events(db_session, serial_id)
        assert events[-1]["event"] == "MOVED"
        assert events[-1]["to_location_id"] == destination and events[-1]["to_bin_id"] is None
    await _assert_c08(db_session, world)

    received = await _receive(ledger_client, world, order["id"], [{"line_number": 1}])
    assert received.status_code == 200, received.text
    for serial_id in serials:
        proj = await _projection(db_session, serial_id)
        assert proj["state"] == "AVAILABLE"
        assert proj["current_location_id"] == destination and proj["current_bin_id"] == bin_to
        events = await _events(db_session, serial_id)
        assert events[-1]["event"] == "MOVED" and events[-1]["to_bin_id"] == bin_to
    await _assert_c08(db_session, world)


# --------------------------------------------------------------------------- allocations


async def _active_allocation(db_session, commitment_id) -> dict | None:
    row = (
        await db_session.execute(
            text(
                "SELECT serial_id, allocation_seq FROM inventory_ledger.inventory_commitment_allocation "
                "WHERE commitment_id = :id AND released_at IS NULL ORDER BY allocation_seq LIMIT 1"
            ),
            {"id": uuid.UUID(str(commitment_id))},
        )
    ).mappings().first()
    return dict(row) if row else None


async def test_serial_allocation_commit_release_reallocate_and_fulfil_events(ledger_client, world, db_session):
    serials = [
        await _serial(db_session, world, f"SN-AL-{uuid.uuid4().hex[:6]}"),
        await _serial(db_session, world, f"SN-AL-{uuid.uuid4().hex[:6]}"),
    ]
    bin_a = await _bin(db_session, world["tenant_id"], world["location_id"], f"BAL-{uuid.uuid4().hex[:5]}")
    await _receipt(ledger_client, world, serials, bin_id=bin_a)
    await _assert_c08(db_session, world)

    commit_body = {
        "source_type": "SALES_ORDER", "item_id": str(world["item_id"]),
        "location_id": str(world["location_id"]), "inventory_status_id": str(world["status_id"]),
    }

    async def _commit(ref: str, key: str):
        response = await ledger_client.post(
            "/api/v1/inventory/commitments",
            json={**commit_body, "source_line_ref": ref, "qty": "1"},
            headers=world["headers"] | {"Idempotency-Key": key},
        )
        assert response.status_code == 201, response.text
        return response.json()["commitment_id"]

    commitment_a = await _commit("SER-AL-A", "ser-al-commit-a")
    alloc_a = await _active_allocation(db_session, commitment_a)
    assert alloc_a is not None
    serial_a = alloc_a["serial_id"]
    proj = await _projection(db_session, serial_a)
    assert proj["state"] == "COMMITTED"
    assert proj["current_location_id"] == world["location_id"] and proj["current_bin_id"] == bin_a
    events = await _events(db_session, serial_a)
    assert [row["event"] for row in events] == ["RECEIVED", "COMMITTED"]
    assert events[-1]["to_location_id"] == world["location_id"] and events[-1]["to_bin_id"] == bin_a
    await _assert_c08(db_session, world)

    # Second commitment covers the remaining serial -> both COMMITTED.
    commitment_b = await _commit("SER-AL-B", "ser-al-commit-b")
    alloc_b = await _active_allocation(db_session, commitment_b)
    assert alloc_b is not None and alloc_b["serial_id"] != serial_a
    serial_b = alloc_b["serial_id"]
    assert (await _projection(db_session, serial_b))["state"] == "COMMITTED"
    await _assert_c08(db_session, world)

    # Release B: its serial returns to AVAILABLE with a RELEASED event (non-positioning: to_* = from_*).
    released = await ledger_client.post(
        f"/api/v1/inventory/commitments/{commitment_b}/release",
        json={"qty": "1"},
        headers=world["headers"] | {"Idempotency-Key": "ser-al-release-b"},
    )
    assert released.status_code == 200, released.text
    proj = await _projection(db_session, serial_b)
    assert proj["state"] == "AVAILABLE"
    assert proj["current_location_id"] == world["location_id"] and proj["current_bin_id"] == bin_a
    events = await _events(db_session, serial_b)
    assert [row["event"] for row in events] == ["RECEIVED", "COMMITTED", "RELEASED"]
    assert events[-1]["from_location_id"] == events[-1]["to_location_id"] == world["location_id"]
    assert events[-1]["from_bin_id"] == events[-1]["to_bin_id"] == bin_a
    await _assert_c08(db_session, world)

    # New commitment C re-allocates the released serial -> COMMITTED again.
    commitment_c = await _commit("SER-AL-C", "ser-al-commit-c")
    alloc_c = await _active_allocation(db_session, commitment_c)
    assert alloc_c is not None and alloc_c["serial_id"] == serial_b
    events = await _events(db_session, serial_b)
    assert [row["event"] for row in events] == ["RECEIVED", "COMMITTED", "RELEASED", "COMMITTED"]
    assert (await _projection(db_session, serial_b))["state"] == "COMMITTED"
    await _assert_c08(db_session, world)

    # Reallocate rebuilds every active allocation: RELEASED then COMMITTED for both serials.
    reallocated = await ledger_client.post(
        "/api/v1/inventory/commitments/reallocate",
        json={"item_id": str(world["item_id"]), "location_id": str(world["location_id"])},
        headers=world["headers"] | {"Idempotency-Key": "ser-al-reallocate"},
    )
    assert reallocated.status_code == 200, reallocated.text
    assert reallocated.json()["status"] == "OK"
    for serial_id in serials:
        events = await _events(db_session, serial_id)
        assert [row["event"] for row in events[-2:]] == ["RELEASED", "COMMITTED"]
        proj = await _projection(db_session, serial_id)
        assert proj["state"] == "COMMITTED"
        assert proj["current_location_id"] == world["location_id"] and proj["current_bin_id"] == bin_a
    await _assert_c08(db_session, world)

    # Fulfil one commitment with its allocated serial: FULFILLED, no RELEASED event after it.
    target_commitment = commitment_a
    target_alloc = await _active_allocation(db_session, target_commitment)
    assert target_alloc is not None
    target_serial = target_alloc["serial_id"]
    fulfilled = await ledger_client.post(
        "/api/v1/fulfillments",
        json={
            "transaction_date": "2026-10-23",
            "lines": [{
                "item_id": str(world["item_id"]), "location_id": str(world["location_id"]),
                "inventory_status_id": str(world["status_id"]), "qty": "1",
                "serial_ids": [str(target_serial)], "commitment_id": str(target_commitment),
            }],
        },
        headers=world["headers"] | {"Idempotency-Key": "ser-al-fulfil"},
    )
    assert fulfilled.status_code == 201, fulfilled.text
    proj = await _projection(db_session, target_serial)
    assert proj["state"] == "FULFILLED"
    assert proj["current_location_id"] is None and proj["current_bin_id"] is None
    events = await _events(db_session, target_serial)
    event_names = [row["event"] for row in events]
    assert event_names[-1] == "FULFILLED"
    assert event_names[-2] == "COMMITTED"
    # The allocation retired after the fulfillment detail must NOT append a RELEASED event after
    # FULFILLED (the release trigger only releases a still-COMMITTED serial).
    assert event_names.count("COMMITTED") == event_names.count("RELEASED") + 1
    await _assert_c08(db_session, world)


# --------------------------------------------------------------------------- C-08 negative fixture


async def test_c08_gate_detects_bin_state_location_qty_and_missing_history_drift(
    ledger_client, world, db_session
):
    serial_a = await _serial(db_session, world, f"SN-GATE-A-{uuid.uuid4().hex[:6]}")
    serial_b = await _serial(db_session, world, f"SN-GATE-B-{uuid.uuid4().hex[:6]}")
    bin_a = await _bin(db_session, world["tenant_id"], world["location_id"], f"BGA-{uuid.uuid4().hex[:5]}")
    bin_b = await _bin(db_session, world["tenant_id"], world["location_id"], f"BGB-{uuid.uuid4().hex[:5]}")
    await _receipt(ledger_client, world, [serial_a, serial_b], bin_id=bin_a)
    baseline = await _assert_c08(db_session, world)
    assert baseline["scope_count"] == 2

    # (a) bin drift: wrong current_bin_id only -> bin_mismatch.
    await _corrupt(
        db_session,
        "UPDATE traceability.serial_number SET current_bin_id = :bin WHERE id = :id",
        {"bin": bin_b, "id": serial_a},
    )
    report = await c08_serial_projection(db_session, tenant_id=world["tenant_id"])
    assert report["ok"] is False
    assert report["violations"] == 1, report
    assert report["components"]["bin_mismatch"] == 1
    finding = report["findings"][0]
    assert finding["serial_id"] == str(serial_a) and finding["issues"] == ["bin_mismatch"]
    assert finding["current_bin_id"] == str(bin_b) and finding["to_bin_id"] == str(bin_a)
    await _corrupt(
        db_session,
        "UPDATE traceability.serial_number SET current_bin_id = :bin WHERE id = :id",
        {"bin": bin_a, "id": serial_a},
    )
    await _assert_c08(db_session, world)

    # (b) state drift: state SCRAPPED while the serial is still on hand at the bin -> state_mismatch.
    await _corrupt(
        db_session,
        "UPDATE traceability.serial_number SET state = 'SCRAPPED' WHERE id = :id",
        {"id": serial_b},
    )
    report = await c08_serial_projection(db_session, tenant_id=world["tenant_id"])
    assert report["ok"] is False and report["components"]["state_mismatch"] == 1, report
    assert report["findings"][0]["expected_state"] == "AVAILABLE"
    await _corrupt(
        db_session,
        "UPDATE traceability.serial_number SET state = 'AVAILABLE' WHERE id = :id",
        {"id": serial_b},
    )
    await _assert_c08(db_session, world)

    # (c) location drift: wrong current_location_id -> location_mismatch.
    other_location = await _insert_location(db_session, world["tenant_id"], code=f"BGATE-{uuid.uuid4().hex[:5]}")
    await _corrupt(
        db_session,
        "UPDATE traceability.serial_number SET current_location_id = :loc WHERE id = :id",
        {"loc": other_location, "id": serial_a},
    )
    report = await c08_serial_projection(db_session, tenant_id=world["tenant_id"])
    assert report["ok"] is False and report["components"]["location_mismatch"] == 1, report
    await _corrupt(
        db_session,
        "UPDATE traceability.serial_number SET current_location_id = :loc WHERE id = :id",
        {"loc": world["location_id"], "id": serial_a},
    )
    await _assert_c08(db_session, world)

    # (d) duplicate serial position: a second balance row for serial_b -> SUM(qty_on_hand) = 2.
    await db_session.execute(
        text(
            "INSERT INTO inventory_ledger.inventory_balance "
            "(id, tenant_id, item_id, location_id, inventory_status_id, ownership, qty_class, serial_id, "
            " qty_on_hand, qty_committed, qty_on_order, qty_backordered, value_base, created_at, updated_at, version) "
            "SELECT gen_random_uuid(), tenant_id, item_id, :dest, inventory_status_id, ownership, qty_class, serial_id, "
            "       1, 0, 0, 0, 0, now(), now(), 1 "
            "  FROM inventory_ledger.inventory_balance WHERE serial_id = :sid LIMIT 1"
        ),
        {"dest": other_location, "sid": serial_b},
    )
    report = await c08_serial_projection(db_session, tenant_id=world["tenant_id"])
    assert report["ok"] is False
    assert report["components"]["serial_qty_over_one"] == 1, report
    assert report["components"]["serial_qty_vs_state"] == 1, report
    assert any("serial_qty_over_one" in item["issues"] for item in report["findings"])
    await db_session.execute(
        text("DELETE FROM inventory_ledger.inventory_balance WHERE serial_id = :sid AND location_id = :dest"),
        {"sid": serial_b, "dest": other_location},
    )
    await _assert_c08(db_session, world)

    # (e) in-scope serial with no positioning history (registered AVAILABLE without a ledger event).
    ghost = await _serial(db_session, world, f"SN-GHOST-{uuid.uuid4().hex[:6]}", state="AVAILABLE")
    report = await c08_serial_projection(db_session, tenant_id=world["tenant_id"])
    assert report["ok"] is False and report["components"]["missing_positioning_history"] == 1, report
    ghost_finding = next(item for item in report["findings"] if item["serial_id"] == str(ghost))
    assert ghost_finding["issues"] == ["missing_positioning_history"]
    # Clean up the ghost so the fixture ends green again.
    await db_session.execute(text("DELETE FROM traceability.serial_number WHERE id = :id"), {"id": ghost})
    final = await _assert_c08(db_session, world)
    assert final["scope_count"] == 2
