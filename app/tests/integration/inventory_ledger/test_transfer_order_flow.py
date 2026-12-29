"""Phase 3 transfer orders: D-02 in-transit ownership, D-04 whole-line, M-14 stage links, M-16/G-14.

Exercises the full approved -> fulfil -> receive -> close flow through the API on Postgres:
* approval commits source stock and raises destination on-order (no ledger rows);
* whole-line T-10 moves source on-hand out and an IN_TRANSIT balance in (holder = source for DAP,
  destination for EXW), writes an ``inventory_in_transit`` projection with value + stage link;
* whole-line T-11 moves IN_TRANSIT to destination on-hand, lowers on-order, marks the projection
  RECEIVED and writes a RECEIPT stage link; a header may be partially fulfilled/received across
  different lines but a single line is never partially fulfilled or received;
* close/cancel release remaining commitments + on-order and write qty_closed; close with in-transit
  qty is blocked; transfer never posts COGS.
"""

from __future__ import annotations

import uuid
from decimal import Decimal

import pytest
from sqlalchemy import text

from app.tests.integration.inventory_ledger.conftest import _insert_location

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


async def _post(ledger_client, world, movements, *, key: str | None = None):
    response = await ledger_client.post(
        "/api/v1/inventory-transactions",
        json={"posting_type": "T-07", "transaction_date": "2026-10-23", "movements": movements},
        headers=world["headers"] | {"Idempotency-Key": key or f"p3-{uuid.uuid4().hex}"},
    )
    assert response.status_code == 201, response.text
    return response.json()


async def _availability(ledger_client, world, location_id) -> dict:
    response = await ledger_client.get(
        "/api/v1/inventory/availability",
        headers=world["headers"],
        params={"item_id": str(world["item_id"]), "location_id": str(location_id)},
    )
    assert response.status_code == 200, response.text
    return response.json()


async def _balances(ledger_client, world, location_id, qty_class: str = "ON_HAND") -> list[dict]:
    response = await ledger_client.get(
        "/api/v1/inventory/balances",
        headers=world["headers"],
        params={
            "item_id": str(world["item_id"]),
            "location_id": str(location_id),
            "qty_class": qty_class,
        },
    )
    assert response.status_code == 200, response.text
    return response.json()["items"]


async def _to(ledger_client, world, dest, *, lines, ownership: str = "DAP", key: str | None = None) -> dict:
    created = await ledger_client.post(
        "/api/v1/transfer-orders",
        json={
            "transaction_date": "2026-10-23",
            "from_location_id": str(world["location_id"]),
            "to_location_id": str(dest),
            "in_transit_ownership": ownership,
            "lines": lines,
        },
        headers=world["headers"] | {"Idempotency-Key": key or f"to-{uuid.uuid4().hex}"},
    )
    assert created.status_code == 201, created.text
    return created.json()


async def _approve(ledger_client, world, order_id: str) -> dict:
    current = await ledger_client.get(f"/api/v1/transfer-orders/{order_id}", headers=world["headers"])
    assert current.status_code == 200, current.text
    if current.json()["status"] == "DRAFT":
        submitted = await ledger_client.post(
            f"/api/v1/transfer-orders/{order_id}/submit",
            headers=world["headers"] | {"Idempotency-Key": f"submit-{uuid.uuid4().hex}"},
        )
        assert submitted.status_code == 200, submitted.text
    approved = await ledger_client.post(
        f"/api/v1/transfer-orders/{order_id}/approve",
        headers=world["headers"] | {"Idempotency-Key": f"approve-{uuid.uuid4().hex}"},
    )
    assert approved.status_code == 200, approved.text
    return approved.json()


async def _fulfil(ledger_client, world, order_id: str, lines, *, key: str | None = None):
    return await ledger_client.post(
        f"/api/v1/transfer-orders/{order_id}/fulfil",
        json={"lines": lines},
        headers=world["headers"] | {"Idempotency-Key": key or f"fulfil-{uuid.uuid4().hex}"},
    )


async def _receive(ledger_client, world, order_id: str, lines, *, key: str | None = None):
    return await ledger_client.post(
        f"/api/v1/transfer-orders/{order_id}/receive",
        json={"lines": lines},
        headers=world["headers"] | {"Idempotency-Key": key or f"receive-{uuid.uuid4().hex}"},
    )


async def _order(ledger_client, world, order_id: str) -> dict:
    response = await ledger_client.get(f"/api/v1/transfer-orders/{order_id}", headers=world["headers"])
    assert response.status_code == 200, response.text
    return response.json()


async def _links(ledger_client, world, order_id: str) -> list[dict]:
    response = await ledger_client.get(
        f"/api/v1/transfer-orders/{order_id}/stage-links", headers=world["headers"]
    )
    assert response.status_code == 200, response.text
    return response.json()["items"]


async def _commitments_for(ledger_client, world, order_id: str) -> list[dict]:
    response = await ledger_client.get(
        "/api/v1/inventory/commitments",
        headers=world["headers"],
        params={"source_type": "TRANSFER_ORDER", "limit": 100},
    )
    assert response.status_code == 200, response.text
    return [row for row in response.json()["items"] if row["source_line_ref"].startswith(f"{order_id}:")]


async def _in_transit_rows(ledger_client, world, dest) -> list[dict]:
    response = await ledger_client.get(
        "/api/v1/inventory/in-transit",
        headers=world["headers"],
        params={"item_id": str(world["item_id"]), "to_location_id": str(dest)},
    )
    assert response.status_code == 200, response.text
    return response.json()["items"]


async def test_dap_transfer_full_flow_stage_links_and_no_cogs(ledger_client, world, db_session) -> None:
    destination = await _insert_location(db_session, world["tenant_id"], code=f"TO-DAP-{uuid.uuid4().hex[:5]}")
    await _post(ledger_client, world, [_seed_movement(world, "10", "4")])

    order = await _to(
        ledger_client, world, destination,
        lines=[{"item_id": str(world["item_id"]), "qty_requested": "6"}], ownership="DAP",
    )
    assert order["status"] == "DRAFT" and order["in_transit_ownership"] == "DAP"
    await _approve(ledger_client, world, order["id"])

    # D-02: approval commits source stock and raises destination on-order; no ledger rows yet.
    source = await _availability(ledger_client, world, world["location_id"])
    dest = await _availability(ledger_client, world, destination)
    assert Decimal(source["on_hand"]) == Decimal("10") and Decimal(source["committed"]) == Decimal("6")
    assert Decimal(source["available"]) == Decimal("4")
    assert Decimal(dest["on_hand"]) == Decimal("0") and Decimal(dest["on_order"]) == Decimal("6")
    assert Decimal(dest["available"]) == Decimal("0")
    before = (
        await db_session.execute(
            text(
                "SELECT count(*) FROM inventory_ledger.inventory_transaction "
                "WHERE tenant_id = :tenant AND source_doc_type = 'TRANSFER_ORDER' AND source_doc_id = :order"
            ),
            {"tenant": world["tenant_id"], "order": uuid.UUID(order["id"])},
        )
    ).scalar_one()
    assert int(before) == 0

    # Whole-line fulfilment: qty omitted => the full qty_requested is processed (D-04).
    fulfilled = await _fulfil(ledger_client, world, order["id"], [{"line_number": 1}], key="to-dap-fulfil")
    assert fulfilled.status_code == 200, fulfilled.text
    t10_id = fulfilled.json()["transaction_id"]
    detail = await _order(ledger_client, world, order["id"])
    assert detail["status"] == "FULFILLED" and detail["fulfilment_status"] == "FULFILLED"
    assert detail["receipt_status"] == "PENDING"
    # D-09/0040: the legacy single-transaction column was retired; stage links are the authority.
    assert "posted_transaction_id" not in detail
    line = detail["lines"][0]
    assert Decimal(line["qty_fulfilled"]) == Decimal("6")
    assert Decimal(line["qty_in_transit"]) == Decimal("6")
    assert Decimal(line["qty_received"]) == Decimal("0")

    links = await _links(ledger_client, world, order["id"])
    assert len(links) == 1
    assert links[0]["role"] == "FULFILL" and links[0]["line_number"] == 1
    assert links[0]["inventory_transaction_id"] == t10_id
    assert Decimal(links[0]["qty"]) == Decimal("6")
    assert links[0]["source_doc_type"] == "TRANSFER_ORDER" and links[0]["source_doc_id"] == order["id"]

    # D-02: source on-hand leaves; the IN_TRANSIT balance sits at the source (DAP holder) and the
    # derived in-transit projection carries qty, ownership, holder and value.
    source = await _availability(ledger_client, world, world["location_id"])
    dest = await _availability(ledger_client, world, destination)
    assert Decimal(source["on_hand"]) == Decimal("4")
    assert Decimal(source["committed"]) == Decimal("0")  # commitment consumed at fulfilment
    assert Decimal(source["available"]) == Decimal("4")
    assert Decimal(dest["on_hand"]) == Decimal("0") and Decimal(dest["on_order"]) == Decimal("6")
    assert Decimal(dest["in_transit"]) == Decimal("6")
    source_transit = await _balances(ledger_client, world, world["location_id"], "IN_TRANSIT")
    assert len(source_transit) == 1 and Decimal(source_transit[0]["qty_on_hand"]) == Decimal("6")
    assert await _balances(ledger_client, world, destination, "IN_TRANSIT") == []

    transit = await _in_transit_rows(ledger_client, world, destination)
    assert len(transit) == 1
    row = transit[0]
    assert row["in_transit_ownership"] == "DAP" and row["holder_location_id"] == str(world["location_id"])
    assert Decimal(row["qty_in_transit"]) == Decimal("6")
    assert row["status"] == "IN_TRANSIT"
    assert Decimal(row["value_base"]) > Decimal("0")  # value moved into inventory in transit

    t10_lines = (
        await ledger_client.get(
            f"/api/v1/inventory-transactions/{t10_id}/lines", headers=world["headers"]
        )
    ).json()["items"]
    assert len(t10_lines) == 2
    out_line = [row for row in t10_lines if row["location_id"] == str(world["location_id"]) and row["qty_class"] == "ON_HAND"][0]
    transit_line = [row for row in t10_lines if row["qty_class"] == "IN_TRANSIT"][0]
    assert Decimal(out_line["qty_base"]) == Decimal("-6")
    assert transit_line["location_id"] == str(world["location_id"])  # DAP -> source-owned in transit
    assert Decimal(transit_line["qty_base"]) == Decimal("6")
    assert Decimal(transit_line["value_base"]) > Decimal("0")
    assert out_line["movement_type"] == "TO_FULFILLMENT" and transit_line["movement_type"] == "TO_FULFILLMENT"

    # Transfers never post COGS (D-02): no COGS movement in the cost ledger for the T-10 transaction.
    cost_types = (
        await db_session.execute(
            text(
                "SELECT DISTINCT upper(movement_type) FROM costing.cost_ledger_entry "
                "WHERE tenant_id = :tenant AND inventory_transaction_id = :txn"
            ),
            {"tenant": world["tenant_id"], "txn": uuid.UUID(t10_id)},
        )
    ).scalars().all()
    assert "COGS" not in set(cost_types)

    commitment = (await _commitments_for(ledger_client, world, order["id"]))[0]
    assert commitment["status"] == "FULFILLED"
    assert Decimal(commitment["qty_fulfilled"]) == Decimal("6")

    # Whole-line receipt (qty omitted): IN_TRANSIT -> destination on-hand, on-order lowered, RECEIVED.
    received = await _receive(ledger_client, world, order["id"], [{"line_number": 1}], key="to-dap-recv")
    assert received.status_code == 200, received.text
    t11_id = received.json()["transaction_id"]
    detail = await _order(ledger_client, world, order["id"])
    assert detail["status"] == "FULFILLED" and detail["receipt_status"] == "RECEIVED"
    line = detail["lines"][0]
    assert Decimal(line["qty_received"]) == Decimal("6") and Decimal(line["qty_in_transit"]) == Decimal("0")
    assert bool(line["is_closed"]) is False

    links = await _links(ledger_client, world, order["id"])
    assert sorted(link["role"] for link in links) == ["FULFILL", "RECEIPT"]
    receipt_link = [link for link in links if link["role"] == "RECEIPT"][0]
    assert receipt_link["inventory_transaction_id"] == t11_id and Decimal(receipt_link["qty"]) == Decimal("6")
    assert receipt_link["source_line_ref"] == "1"

    source = await _availability(ledger_client, world, world["location_id"])
    dest = await _availability(ledger_client, world, destination)
    assert Decimal(source["on_hand"]) == Decimal("4") and Decimal(source["in_transit"]) == Decimal("0")
    assert Decimal(dest["on_hand"]) == Decimal("6") and Decimal(dest["on_order"]) == Decimal("0")
    assert Decimal(dest["in_transit"]) == Decimal("0")
    # The source IN_TRANSIT position is back to qty 0 (the row remains as a zero projection).
    source_transit_left = await _balances(ledger_client, world, world["location_id"], "IN_TRANSIT")
    assert sum(Decimal(row["qty_on_hand"]) for row in source_transit_left) == Decimal("0")
    dest_on_hand = await _balances(ledger_client, world, destination, "ON_HAND")
    assert len(dest_on_hand) == 1 and Decimal(dest_on_hand[0]["qty_on_hand"]) == Decimal("6")

    # M-16: projection is RECEIVED with qty 0 and value 0.
    transit = await _in_transit_rows(ledger_client, world, destination)
    assert transit[0]["status"] == "RECEIVED"
    assert Decimal(transit[0]["qty_in_transit"]) == Decimal("0")
    assert Decimal(transit[0]["value_base"]) == Decimal("0")

    t11_lines = (
        await ledger_client.get(
            f"/api/v1/inventory-transactions/{t11_id}/lines", headers=world["headers"]
        )
    ).json()["items"]
    assert len(t11_lines) == 2
    transit_out = [row for row in t11_lines if row["qty_class"] == "IN_TRANSIT"][0]
    handle_in = [row for row in t11_lines if row["qty_class"] == "ON_HAND"][0]
    assert transit_out["location_id"] == str(world["location_id"]) and Decimal(transit_out["qty_base"]) == Decimal("-6")
    assert handle_in["location_id"] == str(destination) and Decimal(handle_in["qty_base"]) == Decimal("6")

    # Close: no in-transit left, nothing closed short, status CLOSED.
    closed = await ledger_client.post(
        f"/api/v1/transfer-orders/{order['id']}/close",
        json={"reason": "done"},
        headers=world["headers"] | {"Idempotency-Key": "to-dap-close"},
    )
    assert closed.status_code == 200, closed.text
    assert closed.json()["status"] == "CLOSED"
    assert Decimal(closed.json()["qty_closed"]) == Decimal("0")
    detail = await _order(ledger_client, world, order["id"])
    assert detail["status"] == "CLOSED" and detail["receipt_status"] == "CLOSED"
    assert detail["closed_at"] is not None and Decimal(detail["lines"][0]["qty_closed"]) == Decimal("0")

    replay = await ledger_client.post(
        f"/api/v1/transfer-orders/{order['id']}/close",
        headers=world["headers"] | {"Idempotency-Key": "to-dap-close-2"},
    )
    assert replay.status_code == 200 and replay.json().get("replayed") is True


async def test_exw_ownership_places_in_transit_at_destination_and_normalises_legacy(ledger_client, world, db_session) -> None:
    destination = await _insert_location(db_session, world["tenant_id"], code=f"TO-EXW-{uuid.uuid4().hex[:5]}")
    await _post(ledger_client, world, [_seed_movement(world, "10", "4")])

    # Legacy SOURCE/DESTINATION normalise to the canonical DAP/EXW values.
    legacy_source = await _to(
        ledger_client, world, destination,
        lines=[{"item_id": str(world["item_id"]), "qty_requested": "1"}], ownership="SOURCE",
    )
    assert legacy_source["in_transit_ownership"] == "DAP"
    legacy_dest = await _to(
        ledger_client, world, destination,
        lines=[{"item_id": str(world["item_id"]), "qty_requested": "1"}], ownership="DESTINATION",
    )
    assert legacy_dest["in_transit_ownership"] == "EXW"

    # EXW: ownership passes at shipping, so destination holds the IN_TRANSIT balance.
    order = await _to(
        ledger_client, world, destination,
        lines=[{"item_id": str(world["item_id"]), "qty_requested": "6"}], ownership="EXW",
    )
    await _approve(ledger_client, world, order["id"])
    fulfilled = await _fulfil(ledger_client, world, order["id"], [{"line_number": 1}])
    assert fulfilled.status_code == 200, fulfilled.text
    t10_id = fulfilled.json()["transaction_id"]

    assert await _balances(ledger_client, world, world["location_id"], "IN_TRANSIT") == []
    dest_transit = await _balances(ledger_client, world, destination, "IN_TRANSIT")
    assert len(dest_transit) == 1 and Decimal(dest_transit[0]["qty_on_hand"]) == Decimal("6")
    transit = await _in_transit_rows(ledger_client, world, destination)
    assert transit[0]["in_transit_ownership"] == "EXW"
    assert transit[0]["holder_location_id"] == str(destination)

    t10_lines = (
        await ledger_client.get(
            f"/api/v1/inventory-transactions/{t10_id}/lines", headers=world["headers"]
        )
    ).json()["items"]
    transit_in = [row for row in t10_lines if row["qty_class"] == "IN_TRANSIT"][0]
    assert transit_in["location_id"] == str(destination)
    assert Decimal(transit_in["qty_base"]) == Decimal("6")

    received = await _receive(ledger_client, world, order["id"], [{"line_number": 1}])
    assert received.status_code == 200, received.text
    dest_transit_left = await _balances(ledger_client, world, destination, "IN_TRANSIT")
    assert sum(Decimal(row["qty_on_hand"]) for row in dest_transit_left) == Decimal("0")
    dest_on_hand = await _balances(ledger_client, world, destination, "ON_HAND")
    assert len(dest_on_hand) == 1 and Decimal(dest_on_hand[0]["qty_on_hand"]) == Decimal("6")
    detail = await _order(ledger_client, world, order["id"])
    assert detail["receipt_status"] == "RECEIVED"
    assert (await _in_transit_rows(ledger_client, world, destination))[0]["status"] == "RECEIVED"


async def test_whole_line_partial_header_across_lines_and_receipt_stages(ledger_client, world, db_session) -> None:
    destination = await _insert_location(db_session, world["tenant_id"], code=f"TO-PART-{uuid.uuid4().hex[:5]}")
    await _post(ledger_client, world, [_seed_movement(world, "10", "4")])
    order = await _to(
        ledger_client, world, destination,
        lines=[
            {"item_id": str(world["item_id"]), "qty_requested": "3"},
            {"item_id": str(world["item_id"]), "qty_requested": "4"},
        ],
    )
    await _approve(ledger_client, world, order["id"])
    source = await _availability(ledger_client, world, world["location_id"])
    dest = await _availability(ledger_client, world, destination)
    assert Decimal(source["committed"]) == Decimal("7")
    assert Decimal(dest["on_order"]) == Decimal("7")

    # D-04: a partial line quantity is rejected (no T-10, nothing changes).
    partial = await _fulfil(ledger_client, world, order["id"], [{"line_number": 1, "qty": "2"}])
    assert partial.status_code == 422, partial.text
    assert "must be fulfilled in full" in partial.text
    detail = await _order(ledger_client, world, order["id"])
    assert Decimal(detail["lines"][0]["qty_fulfilled"]) == Decimal("0")
    assert await _links(ledger_client, world, order["id"]) == []
    # Re-requesting an already processed line is an invalid transition.
    fulfilled_one = await _fulfil(ledger_client, world, order["id"], [{"line_number": 1}])
    assert fulfilled_one.status_code == 200, fulfilled_one.text
    detail = await _order(ledger_client, world, order["id"])
    # Header-level partial across different lines stays possible.
    assert detail["status"] == "APPROVED" and detail["fulfilment_status"] == "PARTIALLY_FULFILLED"
    assert detail["receipt_status"] == "PENDING"
    assert Decimal((await _availability(ledger_client, world, destination))["on_order"]) == Decimal("7")
    repeat = await _fulfil(ledger_client, world, order["id"], [{"line_number": 1}])
    assert repeat.status_code == 409, repeat.text

    # Second line with explicit full qty completes the header; a different T-10 carries it.
    fulfilled_two = await _fulfil(
        ledger_client, world, order["id"], [{"line_number": 2, "qty": "4"}], key="to-part-t10-2"
    )
    assert fulfilled_two.status_code == 200, fulfilled_two.text
    detail = await _order(ledger_client, world, order["id"])
    assert detail["status"] == "FULFILLED" and detail["fulfilment_status"] == "FULFILLED"
    assert Decimal(detail["lines"][0]["qty_in_transit"]) == Decimal("3")
    assert Decimal(detail["lines"][1]["qty_in_transit"]) == Decimal("4")
    dest = await _availability(ledger_client, world, destination)
    assert Decimal(dest["in_transit"]) == Decimal("7")

    # A partial receipt is rejected; receiving one line keeps the header PARTIALLY_RECEIVED.
    partial_receipt = await _receive(ledger_client, world, order["id"], [{"line_number": 1, "qty": "2"}])
    assert partial_receipt.status_code == 422, partial_receipt.text
    received_one = await _receive(ledger_client, world, order["id"], [{"line_number": 1}])
    assert received_one.status_code == 200, received_one.text
    detail = await _order(ledger_client, world, order["id"])
    assert detail["status"] == "FULFILLED" and detail["receipt_status"] == "PARTIALLY_RECEIVED"
    assert Decimal(detail["lines"][0]["qty_received"]) == Decimal("3")
    assert Decimal(detail["lines"][1]["qty_received"]) == Decimal("0")
    dest = await _availability(ledger_client, world, destination)
    assert Decimal(dest["on_hand"]) == Decimal("3") and Decimal(dest["on_order"]) == Decimal("4")
    assert Decimal(dest["in_transit"]) == Decimal("4")

    # G-14: cannot close while line 2 is still in transit; no on-order/commitment leak after close.
    blocked_close = await ledger_client.post(
        f"/api/v1/transfer-orders/{order['id']}/close",
        headers=world["headers"] | {"Idempotency-Key": "to-part-close-blocked"},
    )
    assert blocked_close.status_code == 409, blocked_close.text
    assert (await _order(ledger_client, world, order["id"]))["status"] == "FULFILLED"

    received_two = await _receive(
        ledger_client, world, order["id"], [{"line_number": 2}], key="to-part-t11-2"
    )
    assert received_two.status_code == 200, received_two.text
    detail = await _order(ledger_client, world, order["id"])
    assert detail["status"] == "FULFILLED" and detail["receipt_status"] == "RECEIVED"
    dest = await _availability(ledger_client, world, destination)
    assert Decimal(dest["on_hand"]) == Decimal("7") and Decimal(dest["on_order"]) == Decimal("0")
    assert Decimal(dest["in_transit"]) == Decimal("0")

    # The order now has two T-10 and two T-11 stage transactions, each linked per line (M-14/C-18).
    links = await _links(ledger_client, world, order["id"])
    assert len(links) == 4
    by_role: dict[str, set[tuple[int, str]]] = {"FULFILL": set(), "RECEIPT": set()}
    for link in links:
        by_role[link["role"]].add((link["line_number"], link["inventory_transaction_id"]))
    assert {line for line, _txn in by_role["FULFILL"]} == {1, 2}
    assert {line for line, _txn in by_role["RECEIPT"]} == {1, 2}
    fulfil_txns = {txn for _line, txn in by_role["FULFILL"]}
    receipt_txns = {txn for _line, txn in by_role["RECEIPT"]}
    assert len(fulfil_txns) == 2 and len(receipt_txns) == 2
    assert fulfil_txns.isdisjoint(receipt_txns)
    for link in links:
        txn = (
            await db_session.execute(
                text(
                    "SELECT transaction_type, source_doc_type, source_doc_id FROM inventory_ledger.inventory_transaction "
                    "WHERE tenant_id = :tenant AND id = :id"
                ),
                {"tenant": world["tenant_id"], "id": uuid.UUID(link["inventory_transaction_id"])},
            )
        ).mappings().one()
        assert txn["transaction_type"] == ("T-10" if link["role"] == "FULFILL" else "T-11")
        assert txn["source_doc_type"] == "TRANSFER_ORDER" and str(txn["source_doc_id"]) == order["id"]
        assert Decimal(link["qty"]) == Decimal(detail["lines"][link["line_number"] - 1]["qty_requested"])

    closed = await ledger_client.post(
        f"/api/v1/transfer-orders/{order['id']}/close",
        headers=world["headers"] | {"Idempotency-Key": "to-part-close"},
    )
    assert closed.status_code == 200, closed.text
    assert closed.json()["status"] == "CLOSED"
    assert Decimal(closed.json()["qty_closed"]) == Decimal("0")
    # 0040 retired the legacy single-transaction column (stage links are the authority).
    assert "posted_transaction_id" not in (await _order(ledger_client, world, order["id"]))


async def test_close_short_releases_commitments_on_order_and_writes_qty_closed(ledger_client, world, db_session) -> None:
    destination = await _insert_location(db_session, world["tenant_id"], code=f"TO-CLOSE-{uuid.uuid4().hex[:5]}")
    await _post(ledger_client, world, [_seed_movement(world, "10", "4")])
    order = await _to(
        ledger_client, world, destination,
        lines=[
            {"item_id": str(world["item_id"]), "qty_requested": "3"},
            {"item_id": str(world["item_id"]), "qty_requested": "4"},
        ],
    )
    await _approve(ledger_client, world, order["id"])
    assert (await _fulfil(ledger_client, world, order["id"], [{"line_number": 1}])).status_code == 200
    assert (await _receive(ledger_client, world, order["id"], [{"line_number": 1}])).status_code == 200

    source = await _availability(ledger_client, world, world["location_id"])
    dest = await _availability(ledger_client, world, destination)
    assert Decimal(source["on_hand"]) == Decimal("7") and Decimal(source["committed"]) == Decimal("4")
    assert Decimal(dest["on_hand"]) == Decimal("3") and Decimal(dest["on_order"]) == Decimal("4")

    closed = await ledger_client.post(
        f"/api/v1/transfer-orders/{order['id']}/close",
        json={"reason": "close the unfilled line"},
        headers=world["headers"] | {"Idempotency-Key": "to-close-short"},
    )
    assert closed.status_code == 200, closed.text
    body = closed.json()
    assert body["status"] == "CLOSED" and Decimal(body["qty_closed"]) == Decimal("4")
    assert Decimal(body["released_on_order"]) == Decimal("4")
    assert len(body["released_commitments"]) == 1

    detail = await _order(ledger_client, world, order["id"])
    assert detail["status"] == "CLOSED" and detail["receipt_status"] == "CLOSED"
    line1, line2 = detail["lines"]
    assert Decimal(line1["qty_closed"]) == Decimal("0") and bool(line1["is_closed"]) is True
    assert Decimal(line2["qty_closed"]) == Decimal("4") and bool(line2["is_closed"]) is True
    assert Decimal(line2["qty_fulfilled"]) == Decimal("0") and Decimal(line2["qty_received"]) == Decimal("0")
    assert "qty_committed" not in line2  # 0040 retired the TO-line placeholder (commitments are the source)

    # No leak: source commitment released, destination on-order released, destination on-hand kept.
    source = await _availability(ledger_client, world, world["location_id"])
    dest = await _availability(ledger_client, world, destination)
    assert Decimal(source["committed"]) == Decimal("0") and Decimal(source["on_hand"]) == Decimal("7")
    assert Decimal(source["available"]) == Decimal("7")
    assert Decimal(dest["on_order"]) == Decimal("0") and Decimal(dest["on_hand"]) == Decimal("3")
    assert Decimal(dest["in_transit"]) == Decimal("0")

    commitments = await _commitments_for(ledger_client, world, order["id"])
    by_source = {row["source_line_ref"].rsplit(":", 1)[1]: row for row in commitments}
    assert by_source["1"]["status"] == "FULFILLED"
    assert by_source["2"]["status"] == "RELEASED"
    assert Decimal(by_source["2"]["released_qty"]) == Decimal("4")
    assert Decimal(by_source["2"]["qty_fulfilled"]) == Decimal("0")
    # Closed commitments have no live allocation left.
    for commitment in commitments:
        detail_row = (
            await ledger_client.get(
                f"/api/v1/inventory/commitments/{commitment['id']}", headers=world["headers"]
            )
        ).json()
        active = [row for row in detail_row["allocations"] if row["released_at"] is None]
        if commitment["status"] in {"RELEASED", "FULFILLED"}:
            assert active == []
    # C-06 after close: balance committed == outstanding = 0.
    committed = (
        await db_session.execute(
            text(
                "SELECT qty_committed FROM inventory_ledger.inventory_balance "
                "WHERE tenant_id = :tenant AND item_id = :item AND location_id = :location "
                "AND qty_class = 'ON_HAND' AND lot_id IS NULL AND serial_id IS NULL"
            ),
            {"tenant": world["tenant_id"], "item": world["item_id"], "location": world["location_id"]},
        )
    ).scalar_one()
    assert Decimal(committed) == Decimal("0")

    # A closed order cannot be cancelled; close replay is a no-op.
    cancelled = await ledger_client.post(
        f"/api/v1/transfer-orders/{order['id']}/cancel",
        headers=world["headers"] | {"Idempotency-Key": "to-close-cancel"},
    )
    assert cancelled.status_code == 409, cancelled.text
    replay = await ledger_client.post(
        f"/api/v1/transfer-orders/{order['id']}/close",
        headers=world["headers"] | {"Idempotency-Key": "to-close-replay"},
    )
    assert replay.status_code == 200 and replay.json().get("replayed") is True


async def test_cancel_releases_commitments_and_guards_in_transit(ledger_client, world, db_session) -> None:
    destination = await _insert_location(db_session, world["tenant_id"], code=f"TO-CANCEL-{uuid.uuid4().hex[:5]}")
    await _post(ledger_client, world, [_seed_movement(world, "10", "4")])

    # Approved order with no processing can be cancelled; commitments + on-order are released.
    order = await _to(
        ledger_client, world, destination,
        lines=[{"item_id": str(world["item_id"]), "qty_requested": "5"}],
    )
    await _approve(ledger_client, world, order["id"])
    assert Decimal((await _availability(ledger_client, world, world["location_id"]))["committed"]) == Decimal("5")
    assert Decimal((await _availability(ledger_client, world, destination))["on_order"]) == Decimal("5")

    cancelled = await ledger_client.post(
        f"/api/v1/transfer-orders/{order['id']}/cancel",
        json={"reason": "not needed"},
        headers=world["headers"] | {"Idempotency-Key": "to-cancel-1"},
    )
    assert cancelled.status_code == 200, cancelled.text
    assert cancelled.json()["status"] == "CANCELLED"
    assert Decimal(cancelled.json()["qty_closed"]) == Decimal("5")
    assert len(cancelled.json()["released_commitments"]) == 1
    detail = await _order(ledger_client, world, order["id"])
    assert detail["status"] == "CANCELLED"
    assert Decimal(detail["lines"][0]["qty_closed"]) == Decimal("5") and bool(detail["lines"][0]["is_closed"]) is True

    source = await _availability(ledger_client, world, world["location_id"])
    dest = await _availability(ledger_client, world, destination)
    assert Decimal(source["committed"]) == Decimal("0") and Decimal(source["available"]) == Decimal("10")
    assert Decimal(dest["on_order"]) == Decimal("0") and Decimal(dest["on_hand"]) == Decimal("0")
    commitments = await _commitments_for(ledger_client, world, order["id"])
    assert len(commitments) == 1 and commitments[0]["status"] == "RELEASED"
    assert Decimal(commitments[0]["released_qty"]) == Decimal("5")
    replay = await ledger_client.post(
        f"/api/v1/transfer-orders/{order['id']}/cancel",
        headers=world["headers"] | {"Idempotency-Key": "to-cancel-replay"},
    )
    assert replay.status_code == 200 and replay.json().get("replayed") is True

    # Cancel is blocked once the order has in-transit quantity; close is blocked too.
    order2 = await _to(
        ledger_client, world, destination,
        lines=[{"item_id": str(world["item_id"]), "qty_requested": "2"}],
    )
    await _approve(ledger_client, world, order2["id"])
    assert (await _fulfil(ledger_client, world, order2["id"], [{"line_number": 1}])).status_code == 200
    for action in ("cancel", "close"):
        blocked = await ledger_client.post(
            f"/api/v1/transfer-orders/{order2['id']}/{action}",
            headers=world["headers"] | {"Idempotency-Key": f"to-cancel-blocked-{action}"},
        )
        assert blocked.status_code == 409, (action, blocked.text)
    detail = await _order(ledger_client, world, order2["id"])
    assert detail["status"] == "FULFILLED" and Decimal(detail["lines"][0]["qty_in_transit"]) == Decimal("2")
    # The commitment for the in-transit line was consumed at fulfilment (not left open).
    commitment2 = (await _commitments_for(ledger_client, world, order2["id"]))[0]
    assert commitment2["status"] == "FULFILLED"

    # Draft cancel works without any commitment/on-order side effects.
    draft = await _to(
        ledger_client, world, destination,
        lines=[{"item_id": str(world["item_id"]), "qty_requested": "1"}],
    )
    draft_cancel = await ledger_client.post(
        f"/api/v1/transfer-orders/{draft['id']}/cancel",
        headers=world["headers"] | {"Idempotency-Key": "to-cancel-draft"},
    )
    assert draft_cancel.status_code == 200, draft_cancel.text
    detail = await _order(ledger_client, world, draft["id"])
    assert detail["status"] == "CANCELLED" and bool(detail["lines"][0]["is_closed"]) is True
    assert Decimal(detail["lines"][0]["qty_closed"]) == Decimal("0")
    assert await _commitments_for(ledger_client, world, draft["id"]) == []


async def test_state_guards_and_idempotent_stage_replay(ledger_client, world, db_session) -> None:
    destination = await _insert_location(db_session, world["tenant_id"], code=f"TO-GUARD-{uuid.uuid4().hex[:5]}")
    await _post(ledger_client, world, [_seed_movement(world, "10", "4")])
    order = await _to(
        ledger_client, world, destination,
        lines=[{"item_id": str(world["item_id"]), "qty_requested": "6"}],
    )

    # Nothing can be fulfilled/received/closed from DRAFT.
    for action in ("fulfil", "receive", "close"):
        response = await ledger_client.post(
            f"/api/v1/transfer-orders/{order['id']}/{action}",
            json={"lines": [{"line_number": 1}]},
            headers=world["headers"] | {"Idempotency-Key": f"to-guard-draft-{action}"},
        )
        assert response.status_code == 409, (action, response.text)
    assert (await _order(ledger_client, world, order["id"]))["status"] == "DRAFT"

    submitted = await ledger_client.post(
        f"/api/v1/transfer-orders/{order['id']}/submit",
        headers=world["headers"] | {"Idempotency-Key": "to-guard-submit"},
    )
    assert submitted.status_code == 200
    double_submit = await ledger_client.post(
        f"/api/v1/transfer-orders/{order['id']}/submit",
        headers=world["headers"] | {"Idempotency-Key": "to-guard-submit-2"},
    )
    assert double_submit.status_code == 409, double_submit.text
    await _approve(ledger_client, world, order["id"])
    double_approve = await ledger_client.post(
        f"/api/v1/transfer-orders/{order['id']}/approve",
        headers=world["headers"] | {"Idempotency-Key": "to-guard-approve-2"},
    )
    assert double_approve.status_code == 409, double_approve.text

    # Receiving before fulfilment is rejected; nothing moves.
    early = await _receive(ledger_client, world, order["id"], [{"line_number": 1}])
    assert early.status_code == 409, early.text
    assert Decimal((await _availability(ledger_client, world, world["location_id"]))["on_hand"]) == Decimal("10")
    assert Decimal((await _availability(ledger_client, world, destination))["on_hand"]) == Decimal("0")

    # Idempotent fulfil replay: same key returns the same T-10 and does not double-move stock.
    first = await _fulfil(ledger_client, world, order["id"], [{"line_number": 1}], key="to-guard-fulfil")
    assert first.status_code == 200, first.text
    replay = await _fulfil(ledger_client, world, order["id"], [{"line_number": 1}], key="to-guard-fulfil")
    assert replay.status_code == 200, replay.text
    assert replay.json()["transaction_id"] == first.json()["transaction_id"]
    assert replay.json().get("replayed") is True
    assert len(await _links(ledger_client, world, order["id"])) == 1
    source = await _availability(ledger_client, world, world["location_id"])
    assert Decimal(source["on_hand"]) == Decimal("4") and Decimal(source["in_transit"]) == Decimal("0")

    # Idempotent receive replay: same T-11, dest on-hand counted once, one RECEIPT link.
    recv = await _receive(ledger_client, world, order["id"], [{"line_number": 1}], key="to-guard-recv")
    assert recv.status_code == 200, recv.text
    recv_replay = await _receive(ledger_client, world, order["id"], [{"line_number": 1}], key="to-guard-recv")
    assert recv_replay.status_code == 200, recv_replay.text
    assert recv_replay.json()["transaction_id"] == recv.json()["transaction_id"]
    assert recv_replay.json().get("replayed") is True
    links = await _links(ledger_client, world, order["id"])
    assert len(links) == 2 and sorted(link["role"] for link in links) == ["FULFILL", "RECEIPT"]
    dest = await _availability(ledger_client, world, destination)
    assert Decimal(dest["on_hand"]) == Decimal("6") and Decimal(dest["on_order"]) == Decimal("0")

    # Unknown lines / empty stage lists are validation errors.
    unknown = await _fulfil(
        ledger_client, world, order["id"], [{"line_number": 99}], key="to-guard-unknown"
    )
    assert unknown.status_code in {409, 422}, unknown.text
