"""Phase 3 reconciliation fixtures: C-06 commitments, C-07 allocations, C-09 in-transit, C-18 stage links.

Builds one seeded scenario combining (1) a DAP order with two lines, header-level partial processing
and a short close; (2) an EXW order fulfilled but not yet received; (3) a DAP order with two T-10
fulfilments and a two-line T-11 receipt where only one line is received; (4) a cancelled approved
order; (5) commitments in ACTIVE / PARTIALLY_FULFILLED / FULFILLED / RELEASED plus a COMPLETE-mode
backordered commitment, with serial allocations. Then runs the corrected C-06/C-07/C-09/C-18 SQL
gates over the resulting state.
"""

from __future__ import annotations

import uuid
from decimal import Decimal

import pytest
from sqlalchemy import text

from app.modules.inventory_ledger.documents import commitment_status, normalise_incoterm, outstanding_qty
from app.tests.integration.inventory_ledger.conftest import _insert_location
from app.tests.integration.inventory_ledger.test_commitments_allocation import _commit, _fulfil, _post
from app.tests.integration.inventory_ledger.test_transfer_order_flow import (
    _approve,
    _order,
    _receive,
    _to,
)
from app.tests.integration.inventory_ledger.test_transfer_order_flow import (
    _fulfil as _to_fulfil,
)

pytestmark = pytest.mark.integration


def _dec(value) -> Decimal:
    return Decimal(str(value if value is not None else 0))


async def test_c06_c07_c09_c18_gates_on_mixed_transfer_commitment_fixture(ledger_client, world, db_session) -> None:
    tenant = world["tenant_id"]
    item = world["item_id"]
    source = world["location_id"]
    destination = await _insert_location(db_session, tenant, code=f"TO-MIX-{uuid.uuid4().hex[:5]}")
    second_dest = await _insert_location(db_session, tenant, code=f"TO-MIX2-{uuid.uuid4().hex[:5]}")
    await _post(ledger_client, world, [
        {
            "item_id": str(item), "location_id": str(source), "inventory_status_id": str(world["status_id"]),
            "qty": "20", "movement_type": "ADJUSTMENT", "unit_cost": "4", "source_line_ref": "1",
        }
    ])

    # (1) DAP order with two lines: fulfil+receive line 1, close short the unfulfilled line 2.
    order_a = await _to(ledger_client, world, destination, lines=[
        {"item_id": str(item), "qty_requested": "3"},
        {"item_id": str(item), "qty_requested": "4"},
    ], ownership="DAP")
    await _approve(ledger_client, world, order_a["id"])
    assert (await _to_fulfil(ledger_client, world, order_a["id"], [{"line_number": 1}])).status_code == 200
    assert (await _receive(ledger_client, world, order_a["id"], [{"line_number": 1}])).status_code == 200
    closed = await ledger_client.post(
        f"/api/v1/transfer-orders/{order_a['id']}/close",
        headers=world["headers"] | {"Idempotency-Key": "mix-close-a"},
    )
    assert closed.status_code == 200, closed.text

    # (2) EXW order fulfilled and left in transit at the destination holder.
    order_b = await _to(ledger_client, world, second_dest, lines=[
        {"item_id": str(item), "qty_requested": "5"},
    ], ownership="EXW")
    await _approve(ledger_client, world, order_b["id"])
    assert (await _to_fulfil(ledger_client, world, order_b["id"], [{"line_number": 1}])).status_code == 200
    await _order(ledger_client, world, order_b["id"])

    # (3) DAP order with two lines: two T-10 fulfilments, then one two-line T-11 receipt
    #     (header-level PARTIALLY_RECEIVED; line 2 stays in transit at the source holder).
    order_c = await _to(ledger_client, world, destination, lines=[
        {"item_id": str(item), "qty_requested": "2"},
        {"item_id": str(item), "qty_requested": "3"},
    ], ownership="DAP")
    await _approve(ledger_client, world, order_c["id"])
    assert (await _to_fulfil(ledger_client, world, order_c["id"], [{"line_number": 1}])).status_code == 200
    assert (await _to_fulfil(ledger_client, world, order_c["id"], [{"line_number": 2}])).status_code == 200
    tentative = await ledger_client.post(
        f"/api/v1/transfer-orders/{order_c['id']}/close",
        headers=world["headers"] | {"Idempotency-Key": "mix-close-c-blocked"},
    )
    assert tentative.status_code == 409  # G-14: cannot close with in-transit qty
    assert (
        await _receive(ledger_client, world, order_c["id"], [{"line_number": 1}], key="mix-recv-c")
    ).status_code == 200
    detail_c = await _order(ledger_client, world, order_c["id"])
    assert detail_c["receipt_status"] == "PARTIALLY_RECEIVED"

    # (4) Approved order cancelled before processing (commitment + on-order released).
    order_d = await _to(ledger_client, world, destination, lines=[
        {"item_id": str(item), "qty_requested": "1"},
    ])
    await _approve(ledger_client, world, order_d["id"])
    cancelled = await ledger_client.post(
        f"/api/v1/transfer-orders/{order_d['id']}/cancel",
        headers=world["headers"] | {"Idempotency-Key": "mix-cancel-d"},
    )
    assert cancelled.status_code == 200, cancelled.text

    # (5) Commitments: ACTIVE + PARTIALLY_FULFILLED + RELEASED + FULFILLED + COMPLETE backorder.
    c_active = await _commit(ledger_client, world, qty="3", ref="MIX-SO-ACTIVE")
    assert c_active.status_code == 201, c_active.text
    c_active_id = c_active.json()["commitment_id"]
    c_partial = await _commit(ledger_client, world, qty="4", ref="MIX-SO-PARTIAL")
    assert c_partial.status_code == 201, c_partial.text
    c_partial_id = c_partial.json()["commitment_id"]
    # Leave one commitment PARTIALLY_FULFILLED (outstanding > 0, an active allocation remains).
    active_fulfil = await _fulfil(
        ledger_client, world,
        [{
            "item_id": str(item), "location_id": str(source),
            "inventory_status_id": str(world["status_id"]), "qty": "1",
            "commitment_id": c_active_id,
        }],
        key="mix-fulfil-active",
    )
    assert active_fulfil.status_code == 201, active_fulfil.text
    # Another commitment is partially fulfilled and then has its remaining qty released.
    first_fulfil = await _fulfil(
        ledger_client, world,
        [{
            "item_id": str(item), "location_id": str(source),
            "inventory_status_id": str(world["status_id"]), "qty": "1",
            "commitment_id": c_partial_id,
        }],
        key="mix-fulfil-1",
    )
    assert first_fulfil.status_code == 201, first_fulfil.text
    # PARTIALLY_FULFILLED -> release its remaining outstanding; FULFILLED from a fully consumed one.
    released = await ledger_client.post(
        f"/api/v1/inventory/commitments/{c_partial_id}/release",
        json={"qty": "3"},
        headers=world["headers"] | {"Idempotency-Key": "mix-release-partial"},
    )
    assert released.status_code == 200, released.text
    assert released.json()["status"] == "RELEASED"
    c_full = await _commit(ledger_client, world, qty="2", ref="MIX-SO-FULL")
    assert c_full.status_code == 201, c_full.text
    c_full_id = c_full.json()["commitment_id"]
    full_fulfil = await _fulfil(
        ledger_client, world,
        [{
            "item_id": str(item), "location_id": str(source),
            "inventory_status_id": str(world["status_id"]), "qty": "2",
            "commitment_id": c_full_id,
        }],
        key="mix-fulfil-2",
    )
    assert full_fulfil.status_code == 201, full_fulfil.text
    # COMPLETE mode commits the full qty even when on-hand cannot cover it -> backordered remainder.
    c_complete = await _commit(
        ledger_client, world, qty="10", ref="MIX-SO-COMPLETE", commit_mode="COMPLETE"
    )
    assert c_complete.status_code == 201, c_complete.text
    assert _dec(c_complete.json()["qty_backordered"]) > 0

    # ------------------------------------------------------------------ C-06 commitments ------
    balances = (
        await db_session.execute(
            text(
                """
                SELECT b.id, b.qty_on_hand, b.qty_committed, b.qty_available, b.qty_on_order, b.qty_backordered,
                       (SELECT coalesce(sum(greatest(c.qty_committed - c.qty_fulfilled - c.released_qty, 0)), 0)
                          FROM inventory_ledger.inventory_commitment c
                         WHERE c.tenant_id = b.tenant_id AND c.item_id = b.item_id
                           AND c.location_id = b.location_id
                           AND c.inventory_status_id = b.inventory_status_id AND c.ownership = b.ownership
                           AND c.status IN ('ACTIVE','PARTIALLY_FULFILLED')) AS outstanding,
                       (SELECT coalesce(sum(c.qty_backordered), 0)
                          FROM inventory_ledger.inventory_commitment c
                         WHERE c.tenant_id = b.tenant_id AND c.item_id = b.item_id
                           AND c.location_id = b.location_id
                           AND c.inventory_status_id = b.inventory_status_id AND c.ownership = b.ownership
                           AND c.status IN ('ACTIVE','PARTIALLY_FULFILLED')) AS commitment_backordered,
                       (SELECT count(*) FROM inventory_ledger.inventory_commitment c
                         WHERE c.tenant_id = b.tenant_id AND c.item_id = b.item_id
                           AND c.location_id = b.location_id
                           AND c.inventory_status_id = b.inventory_status_id AND c.ownership = b.ownership
                           AND c.status IN ('ACTIVE','PARTIALLY_FULFILLED')
                           AND c.qty_backordered > 0) AS backordered_commitments
                  FROM inventory_ledger.inventory_balance b
                 WHERE b.tenant_id = :tenant AND b.qty_class = 'ON_HAND'
                   AND b.lot_id IS NULL AND b.serial_id IS NULL
                """
            ),
            {"tenant": tenant},
        )
    ).mappings().all()
    assert len(balances) >= 2
    for row in balances:
        assert _dec(row["qty_committed"]) == _dec(row["outstanding"]), row
        assert _dec(row["qty_committed"]) >= 0
        assert _dec(row["qty_available"]) == max(_dec(row["qty_on_hand"]) - _dec(row["qty_committed"]), Decimal("0"))
        # Review 11 MAJOR-3 / M-08: balance.qty_backordered is derived from the outstanding
        # commitment backorder (not a 0 placeholder) and therefore matches the commitment rows.
        assert _dec(row["qty_backordered"]) == _dec(row["commitment_backordered"]), row
        assert _dec(row["qty_backordered"]) >= 0
        # Policy-aware ck: committed <= on-hand unless demand is explicitly backordered (COMPLETE mode).
        assert _dec(row["qty_committed"]) <= _dec(row["qty_on_hand"]) or int(row["backordered_commitments"]) > 0
    # The fixture's COMPLETE-mode commitment is genuinely backordered: its balance projection is > 0.
    assert any(_dec(row["qty_backordered"]) > 0 for row in balances)
    availability = await ledger_client.get(
        "/api/v1/inventory/availability",
        headers=world["headers"],
        params={"item_id": str(item), "location_id": str(source)},
    )
    assert availability.status_code == 200, availability.text
    availability_body = availability.json()
    assert _dec(availability_body["backordered"]) == sum(
        (_dec(row["qty_backordered"]) for row in balances), Decimal("0")
    )
    assert _dec(availability_body["backordered"]) > 0
    assert _dec(availability_body["available"]) == Decimal("0")
    non_aggregate_committed = (
        await db_session.execute(
            text(
                "SELECT count(*) FROM inventory_ledger.inventory_balance WHERE tenant_id = :tenant "
                "AND qty_committed <> 0 AND (qty_class <> 'ON_HAND' OR lot_id IS NOT NULL OR serial_id IS NOT NULL)"
            ),
            {"tenant": tenant},
        )
    ).scalar_one()
    assert int(non_aggregate_committed) == 0

    commitments = (
        await db_session.execute(
            text(
                "SELECT * FROM inventory_ledger.inventory_commitment WHERE tenant_id = :tenant "
                "ORDER BY committed_at, id"
            ),
            {"tenant": tenant},
        )
    ).mappings().all()
    # 6 transfer-order commitments (2+1+2+1 lines) + 4 sales-order commitments.
    assert len(commitments) == 10
    statuses = {str(row["status"]) for row in commitments}
    assert {"ACTIVE", "PARTIALLY_FULFILLED", "FULFILLED", "RELEASED"} <= statuses
    for row in commitments:
        committed = _dec(row["qty_committed"])
        fulfilled = _dec(row["qty_fulfilled"])
        released_qty = _dec(row["released_qty"])
        backordered = _dec(row["qty_backordered"])
        outstanding = outstanding_qty(committed, fulfilled, released_qty)
        assert committed > 0
        assert released_qty <= committed
        assert fulfilled + released_qty + backordered <= committed
        # The stored status is exactly the quantity-derived state (terminal never reopens).
        assert str(row["status"]) == commitment_status(committed, fulfilled, released_qty)
        if row["status"] in {"FULFILLED", "RELEASED"}:
            assert outstanding == 0
        else:
            assert outstanding > 0
        if row["status"] == "PARTIALLY_FULFILLED":
            assert fulfilled > 0

    # ------------------------------------------------------------------ C-07 allocations ------
    allocations = (
        await db_session.execute(
            text(
                "SELECT a.commitment_id, a.serial_id, a.qty, a.released_at, c.qty_committed, c.qty_fulfilled, "
                "c.released_qty, c.qty_backordered, c.status "
                "FROM inventory_ledger.inventory_commitment_allocation a "
                "JOIN inventory_ledger.inventory_commitment c "
                "  ON c.tenant_id = a.tenant_id AND c.id = a.commitment_id "
                "WHERE a.tenant_id = :tenant"
            ),
            {"tenant": tenant},
        )
    ).mappings().all()
    assert len(allocations) >= 6  # the writer actually produced rows (not a zero-row "pass")
    by_commitment: dict[str, dict] = {}
    for row in allocations:
        assert _dec(row["qty"]) > 0
        entry = by_commitment.setdefault(str(row["commitment_id"]), {"allocated": Decimal("0"), "rows": []})
        entry["rows"].append(row)
        if row["released_at"] is None:
            entry["allocated"] += _dec(row["qty"])
    for commitment_id, entry in by_commitment.items():
        row = entry["rows"][0]
        outstanding = outstanding_qty(row["qty_committed"], row["qty_fulfilled"], row["released_qty"])
        assert entry["allocated"] <= outstanding, (commitment_id, entry["allocated"], outstanding)
        assert _dec(row["qty_backordered"]) == max(outstanding - entry["allocated"], Decimal("0")), commitment_id
        if row["status"] in {"FULFILLED", "RELEASED"}:
            assert entry["allocated"] == 0, commitment_id
    # Every active commitment (with no backorder) is fully allocated: allocation sum == outstanding.
    for row in commitments:
        entry = by_commitment.get(str(row["id"]))
        outstanding = outstanding_qty(row["qty_committed"], row["qty_fulfilled"], row["released_qty"])
        if str(row["status"]) in {"ACTIVE", "PARTIALLY_FULFILLED"} and _dec(row["qty_backordered"]) == 0:
            assert entry is not None and entry["allocated"] == outstanding, str(row["id"])
    serial_dupes = (
        await db_session.execute(
            text(
                "SELECT count(*) FROM (SELECT serial_id FROM inventory_ledger.inventory_commitment_allocation "
                "WHERE tenant_id = :tenant AND serial_id IS NOT NULL AND released_at IS NULL "
                "GROUP BY serial_id HAVING count(*) > 1) AS d"
            ),
            {"tenant": tenant},
        )
    ).scalar_one()
    assert int(serial_dupes) == 0

    # ------------------------------------------------------------------ C-09 in-transit -------
    in_transit_rows = (
        await db_session.execute(
            text(
                "SELECT it.*, l.qty_requested, l.qty_fulfilled, l.qty_received, l.qty_in_transit AS line_transit, "
                "o.in_transit_ownership AS order_ownership, o.status AS order_status, "
                "o.from_location_id AS order_from, o.to_location_id AS order_to "
                "FROM inventory_ledger.inventory_in_transit it "
                "JOIN inventory_ledger.transfer_order_line l "
                "  ON l.tenant_id = it.tenant_id AND l.id = it.transfer_order_line_id "
                "JOIN inventory_ledger.transfer_order o ON o.tenant_id = l.tenant_id AND o.id = l.transfer_order_id "
                "WHERE it.tenant_id = :tenant"
            ),
            {"tenant": tenant},
        )
    ).mappings().all()
    # 1 received line A (row is RECEIVED, qty 0) + 1 line B in transit + 2 lines C (one received).
    assert len(in_transit_rows) == 4
    for row in in_transit_rows:
        qty = _dec(row["qty_in_transit"])
        assert qty == _dec(row["line_transit"])
        assert qty >= 0
        assert _dec(row["qty_fulfilled"]) == _dec(row["line_transit"]) + _dec(row["qty_received"])
        assert (row["status"] == "RECEIVED") == (qty == 0)
        assert row["in_transit_ownership"] == normalise_incoterm(row["order_ownership"])
        expected_holder = row["order_to"] if row["in_transit_ownership"] == "EXW" else row["order_from"]
        assert str(row["holder_location_id"]) == str(expected_holder)
        if qty == 0:
            assert _dec(row["value_base"]) == 0
        else:
            assert _dec(row["value_base"]) > 0

    # Ledger fact: Σ qty_class=IN_TRANSIT balances per (item, holder) == Σ inventory_in_transit qty.
    ledger_transit = {
        (str(row["item_id"]), str(row["location_id"])): _dec(row["qty"])
        for row in (
            await db_session.execute(
                text(
                    "SELECT item_id, location_id, coalesce(sum(qty_on_hand), 0) AS qty "
                    "FROM inventory_ledger.inventory_balance WHERE tenant_id = :tenant AND qty_class = 'IN_TRANSIT' "
                    "GROUP BY item_id, location_id"
                ),
                {"tenant": tenant},
            )
        ).mappings().all()
    }
    projection_transit: dict[tuple[str, str], Decimal] = {}
    for row in in_transit_rows:
        key = (str(row["item_id"]), str(row["holder_location_id"]))
        projection_transit[key] = projection_transit.get(key, Decimal("0")) + _dec(row["qty_in_transit"])
    ledger_nonzero = {key: value for key, value in ledger_transit.items() if value != 0}
    projection_nonzero = {key: value for key, value in projection_transit.items() if value != 0}
    assert ledger_nonzero == projection_nonzero

    # G-14: closed/cancelled orders carry no in-transit qty and fully close their lines.
    closed_lines = (
        await db_session.execute(
            text(
                "SELECT o.status AS order_status, l.line_number, l.qty_requested, l.qty_fulfilled, l.qty_received, "
                "l.qty_in_transit, l.qty_closed, l.is_closed "
                "FROM inventory_ledger.transfer_order_line l "
                "JOIN inventory_ledger.transfer_order o ON o.tenant_id = l.tenant_id AND o.id = l.transfer_order_id "
                "WHERE l.tenant_id = :tenant AND o.status IN ('CLOSED','CANCELLED')"
            ),
            {"tenant": tenant},
        )
    ).mappings().all()
    assert len(closed_lines) >= 3
    for row in closed_lines:
        assert _dec(row["qty_in_transit"]) == 0
        assert _dec(row["qty_fulfilled"]) + _dec(row["qty_closed"]) == _dec(row["qty_requested"])
        assert bool(row["is_closed"]) is True

    # D-02 on-order: destination balance.qty_on_order == Σ open requested-received over APPROVED/FULFILLED orders.
    expected_on_order: dict[str, Decimal] = {}
    for row in (
        await db_session.execute(
            text(
                "SELECT o.to_location_id, l.item_id, l.qty_requested, l.qty_received "
                "FROM inventory_ledger.transfer_order_line l "
                "JOIN inventory_ledger.transfer_order o ON o.tenant_id = l.tenant_id AND o.id = l.transfer_order_id "
                "WHERE l.tenant_id = :tenant AND o.status IN ('APPROVED','FULFILLED')"
            ),
            {"tenant": tenant},
        )
    ).mappings().all():
        key = str(row["to_location_id"])
        expected_on_order[key] = expected_on_order.get(key, Decimal("0")) + (
            _dec(row["qty_requested"]) - _dec(row["qty_received"])
        )
    on_order_rows = (
        await db_session.execute(
            text(
                "SELECT location_id, coalesce(sum(qty_on_order), 0) AS qty FROM inventory_ledger.inventory_balance "
                "WHERE tenant_id = :tenant AND qty_class = 'ON_HAND' AND lot_id IS NULL AND serial_id IS NULL "
                "GROUP BY location_id"
            ),
            {"tenant": tenant},
        )
    ).mappings().all()
    installed_on_order = {str(row["location_id"]): _dec(row["qty"]) for row in on_order_rows if _dec(row["qty"]) != 0}
    assert installed_on_order == {key: value for key, value in expected_on_order.items() if value != 0}
    # No closed/cancelled order leaves on-order behind (their lines contributed 0 above).
    assert str(destination) not in installed_on_order or expected_on_order.get(str(destination), 0) > 0

    # D-02: no COGS is ever posted on a transfer transaction.
    cogs_on_transfers = (
        await db_session.execute(
            text(
                "SELECT count(*) FROM costing.cost_ledger_entry e "
                "JOIN inventory_ledger.inventory_transaction t "
                "  ON t.tenant_id = e.tenant_id AND t.id = e.inventory_transaction_id "
                "WHERE e.tenant_id = :tenant AND t.source_doc_type = 'TRANSFER_ORDER' "
                "AND upper(e.movement_type) LIKE '%COGS%'"
            ),
            {"tenant": tenant},
        )
    ).scalar_one()
    assert int(cogs_on_transfers) == 0

    # ------------------------------------------------------------------ C-18 stage links -----
    links = (
        await db_session.execute(
            text(
                "SELECT sl.*, t.transaction_type AS txn_type, t.source_doc_type AS txn_source_type, "
                "t.source_doc_id AS txn_source_doc_id "
                "FROM inventory_ledger.transfer_order_stage_link sl "
                "JOIN inventory_ledger.inventory_transaction t "
                "  ON t.tenant_id = sl.tenant_id AND t.id = sl.inventory_transaction_id "
                "WHERE sl.tenant_id = :tenant ORDER BY sl.transfer_order_id, sl.line_number, sl.role"
            ),
            {"tenant": tenant},
        )
    ).mappings().all()
    lines = (
        await db_session.execute(
            text(
                "SELECT l.*, o.status AS order_status, o.to_location_id, o.from_location_id, "
                "o.in_transit_ownership AS order_ownership "
                "FROM inventory_ledger.transfer_order_line l "
                "JOIN inventory_ledger.transfer_order o ON o.tenant_id = l.tenant_id AND o.id = l.transfer_order_id "
                "WHERE l.tenant_id = :tenant"
            ),
            {"tenant": tenant},
        )
    ).mappings().all()
    assert len(links) == 6  # A: fulfil+receipt; B: fulfil; C: 2 fulfils + 1 receipt
    # One link per (line, role) and exactly one per processed stage.
    assert len({(str(link["transfer_order_line_id"]), link["role"]) for link in links}) == len(links)
    for link in links:
        assert link["txn_type"] == ("T-10" if link["role"] == "FULFILL" else "T-11")
        assert link["txn_source_type"] == "TRANSFER_ORDER"
        assert str(link["txn_source_doc_id"]) == str(link["transfer_order_id"])
        assert str(link["source_doc_id"]) == str(link["transfer_order_id"])
        assert link["source_line_ref"] == str(link["line_number"])
        assert _dec(link["qty"]) > 0

    link_map: dict[tuple[str, str], list[dict]] = {}
    for link in links:
        link_map.setdefault((str(link["transfer_order_line_id"]), link["role"]), []).append(dict(link))
    for line in lines:
        line_id = str(line["id"])
        fulfil_links = link_map.get((line_id, "FULFILL"), [])
        receipt_links = link_map.get((line_id, "RECEIPT"), [])
        assert len(fulfil_links) == (1 if _dec(line["qty_fulfilled"]) > 0 else 0), line_id
        assert len(receipt_links) == (1 if _dec(line["qty_received"]) > 0 else 0), line_id
        if fulfil_links:
            link = fulfil_links[0]
            assert _dec(link["qty"]) == _dec(line["qty_fulfilled"]) == _dec(line["qty_requested"])
            # The T-10 IN_TRANSIT leg's qty/location matches the link + holder rule.
            holder = line["to_location_id"] if line["order_ownership"] == "EXW" else line["from_location_id"]
            transit_qty = (
                await db_session.execute(
                    text(
                        "SELECT coalesce(sum(qty_base), 0) FROM inventory_ledger.inventory_transaction_line "
                        "WHERE tenant_id = :tenant AND inventory_transaction_id = :txn "
                        "AND qty_class = 'IN_TRANSIT' AND source_line_ref = :ref AND location_id = :loc"
                    ),
                    {
                        "tenant": tenant,
                        "txn": link["inventory_transaction_id"],
                        "ref": str(line["line_number"]),
                        "loc": holder,
                    },
                )
            ).scalar_one()
            assert _dec(transit_qty) == _dec(link["qty"])
        if receipt_links:
            link = receipt_links[0]
            assert _dec(link["qty"]) == _dec(line["qty_received"]) == _dec(line["qty_requested"])
            on_hand_qty = (
                await db_session.execute(
                    text(
                        "SELECT coalesce(sum(qty_base), 0) FROM inventory_ledger.inventory_transaction_line "
                        "WHERE tenant_id = :tenant AND inventory_transaction_id = :txn "
                        "AND qty_class = 'ON_HAND' AND source_line_ref = :ref AND location_id = :loc"
                    ),
                    {
                        "tenant": tenant,
                        "txn": link["inventory_transaction_id"],
                        "ref": str(line["line_number"]),
                        "loc": line["to_location_id"],
                    },
                )
            ).scalar_one()
            assert _dec(on_hand_qty) == _dec(link["qty"])
    # Multiple T-11 receipts per order across lines are represented by distinct transactions/links.
    c_t11 = {
        str(link["inventory_transaction_id"])
        for link in links
        if link["role"] == "RECEIPT" and str(link["transfer_order_id"]) == order_c["id"]
    }
    c_t10 = {
        str(link["inventory_transaction_id"])
        for link in links
        if link["role"] == "FULFILL" and str(link["transfer_order_id"]) == order_c["id"]
    }
    assert len(c_t11) == 1 and len(c_t10) == 2
    # D-09/0040: transfer_order has no posted_transaction_id column; stage links are the only
    # provenance authority (asserted via the links above).
