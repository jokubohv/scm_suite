"""C-02b: new detail rows carry allocated value_base summing exactly to the line value_base.

Covers costed receipt with lot-split details, reversal, proportional + rounding-residual allocation
(positive and negative), value-only lines (no physical detail allocation), and the C-02b report gate
that flags legacy/unallocated detail rows.
"""

from __future__ import annotations

import uuid
from decimal import Decimal

import pytest
from sqlalchemy import text

from app.modules.inventory_ledger.service import LedgerService, allocate_detail_values

pytestmark = pytest.mark.integration


def _movement(world, qty: str, **extra):
    movement = {
        "item_id": str(world["item_id"]), "location_id": str(world["location_id"]),
        "inventory_status_id": str(world["status_id"]), "qty": qty,
        "movement_type": "ADJUSTMENT", "source_line_ref": "1",
    }
    movement.update(extra)
    return movement


async def _lot(db_session, world, number: str) -> uuid.UUID:
    lot_id = uuid.uuid4()
    await db_session.execute(
        text(
            "INSERT INTO traceability.lot (id, tenant_id, item_id, lot_number, is_active) "
            "VALUES (:id, :tenant, :item, :number, true)"
        ),
        {"id": lot_id, "tenant": world["tenant_id"], "item": world["item_id"], "number": number},
    )
    return lot_id


async def _post(client, world, payload: dict, *, key: str):
    return await client.post(
        "/api/v1/inventory-transactions",
        json=payload,
        headers=world["headers"] | {"Idempotency-Key": key},
    )


async def _lines(db_session, transaction_id: str):
    return (
        await db_session.execute(
            text(
                "SELECT * FROM inventory_ledger.inventory_transaction_line "
                "WHERE inventory_transaction_id = :id ORDER BY line_number"
            ),
            {"id": uuid.UUID(str(transaction_id))},
        )
    ).mappings().all()


async def _details(db_session, transaction_id: str):
    return (
        await db_session.execute(
            text(
                "SELECT * FROM inventory_ledger.inventory_transaction_detail "
                "WHERE inventory_transaction_id = :id"
            ),
            {"id": uuid.UUID(str(transaction_id))},
        )
    ).mappings().all()


async def _c02b_mismatches(db_session, tenant_id) -> list[dict]:
    """C-02b report: physical lines whose detail value_base does not sum to the line value_base.

    Fresh rows must be empty; legacy rows posted before allocation (detail value 0) are reported.
    Value-only lines (qty_base = 0) are excluded: they are not physical allocations and their default
    zero-qty/zero-value placeholder detail is deliberately skipped at insert.
    """
    rows = (
        await db_session.execute(
            text(
                "SELECT l.id AS line_id, l.inventory_transaction_id, l.qty_base, l.value_base, "
                "       COALESCE(SUM(d.value_base), 0) AS detail_value, COUNT(d.id) AS detail_rows "
                "FROM inventory_ledger.inventory_transaction_line l "
                "LEFT JOIN inventory_ledger.inventory_transaction_detail d "
                "  ON d.tenant_id = l.tenant_id AND d.inventory_transaction_line_id = l.id "
                "WHERE l.tenant_id = :tenant AND l.qty_base <> 0 "
                "GROUP BY l.id, l.inventory_transaction_id, l.qty_base, l.value_base "
                "HAVING l.value_base <> COALESCE(SUM(d.value_base), 0)"
            ),
            {"tenant": tenant_id},
        )
    ).mappings().all()
    return [dict(row) for row in rows]


def _sum(rows) -> Decimal:
    return sum((Decimal(str(row["value_base"])) for row in rows), Decimal("0"))


# --------------------------------------------------------------------------- pure allocation unit


def test_allocate_detail_values_proportional_rounding_and_negative() -> None:
    details = [{"qty_base": Decimal("1")}, {"qty_base": Decimal("1")}, {"qty_base": Decimal("1")}]
    positive = allocate_detail_values(Decimal("10"), Decimal("3"), details)
    assert sum(positive) == Decimal("10")
    assert positive == [Decimal("3.333333333333"), Decimal("3.333333333333"), Decimal("3.333333333334")]
    negative = allocate_detail_values(Decimal("-10"), Decimal("-3"), details)
    assert sum(negative) == Decimal("-10")
    assert negative == [Decimal("-3.333333333333"), Decimal("-3.333333333333"), Decimal("-3.333333333334")]
    # Unequal quantities: 2 + 3 shares of 10 -> 4 + 6.
    unequal = allocate_detail_values(
        Decimal("10"), Decimal("5"), [{"qty_base": Decimal("2")}, {"qty_base": Decimal("3")}]
    )
    assert unequal == [Decimal("4.000000000000"), Decimal("6.000000000000")]
    # Value-only sentinel rows are left exactly as supplied (not physical allocations).
    assert allocate_detail_values(Decimal("25"), Decimal("0"), [{"qty_base": Decimal("0"), "value_base": Decimal("0")}]) == [
        Decimal("0")
    ]


# --------------------------------------------------------------------------- costed receipt + reversal


async def test_costed_receipt_allocates_line_value_to_lot_details_and_reversal_negates(
    ledger_client, world, db_session
):
    lot_a = await _lot(db_session, world, f"VALLOC-A-{uuid.uuid4().hex[:5]}")
    lot_b = await _lot(db_session, world, f"VALLOC-B-{uuid.uuid4().hex[:5]}")
    details = [
        {"qty": "2", "lot_id": str(lot_a), "inventory_status_id": str(world["status_id"]), "ownership": "OWNED"},
        {"qty": "3", "lot_id": str(lot_b), "inventory_status_id": str(world["status_id"]), "ownership": "OWNED"},
    ]
    posted = await _post(
        ledger_client,
        world,
        {
            "posting_type": "T-01", "transaction_date": "2026-10-23",
            "movements": [_movement(world, "5", unit_cost="10", movement_type="RECEIPT", details=details)],
        },
        key="c02b-receipt",
    )
    assert posted.status_code == 201, posted.text
    txn_id = posted.json()["transaction_id"]
    lines = await _lines(db_session, txn_id)
    assert len(lines) == 1
    line = lines[0]
    assert Decimal(str(line["qty_base"])) == Decimal("5")
    assert Decimal(str(line["value_base"])) == Decimal("50")
    line_details = await _details(db_session, txn_id)
    assert len(line_details) == 2
    by_lot = {row["lot_id"]: Decimal(str(row["value_base"])) for row in line_details}
    assert by_lot == {lot_a: Decimal("20"), lot_b: Decimal("30")}
    assert sum(by_lot.values()) == Decimal(str(line["value_base"]))
    assert await _c02b_mismatches(db_session, world["tenant_id"]) == []

    reversed_resp = await ledger_client.post(
        f"/api/v1/inventory-transactions/{txn_id}/reverse",
        json={"reason": "c02b reversal"},
        headers=world["headers"] | {"Idempotency-Key": "c02b-reverse"},
    )
    assert reversed_resp.status_code == 200, reversed_resp.text
    rev_id = reversed_resp.json()["transaction_id"]
    rev_lines = await _lines(db_session, rev_id)
    assert len(rev_lines) == 1 and Decimal(str(rev_lines[0]["value_base"])) == Decimal("-50")
    rev_details = await _details(db_session, rev_id)
    assert len(rev_details) == 2
    by_lot_rev = {row["lot_id"]: Decimal(str(row["value_base"])) for row in rev_details}
    assert by_lot_rev == {lot_a: Decimal("-20"), lot_b: Decimal("-30")}
    assert sum(by_lot_rev.values()) == Decimal(str(rev_lines[0]["value_base"]))
    assert await _c02b_mismatches(db_session, world["tenant_id"]) == []


# --------------------------------------------------------------------------- rounding / negative (no costing)


async def test_rounding_residual_and_negative_allocation_are_exact(db_session, world):
    tenant = world["tenant_id"]
    lots = [await _lot(db_session, world, f"VROUND-{name}-{uuid.uuid4().hex[:5]}") for name in ("A", "B", "C")]
    service = LedgerService(db_session, tenant)

    def _build_details(order, qty):
        return [
            {
                "qty": qty, "lot_id": str(lot), "inventory_status_id": str(world["status_id"]),
                "ownership": "OWNED",
            }
            for lot in order
        ]

    async def _adjust(key, *, qty, value, order, detail_qty):
        result = await service.post(
            {
                "posting_type": "T-07", "transaction_date": "2026-10-23", "idempotency_key": key,
                "source_doc_type": "INVENTORY_ADJUSTMENT", "source_doc_id": str(uuid.uuid4()),
                "movements": [
                    _movement(
                        world, qty, value_base=value, movement_type="ADJUSTMENT",
                        details=_build_details(order, detail_qty),
                    )
                ],
            }
        )
        return result["transaction_id"]

    # 10 value over 3 x qty 1: 3.333333333333 / 3.333333333333 / 3.333333333334 (residual on last detail).
    positive_id = await _adjust("c02b-round-pos", qty="3", value="10", order=lots, detail_qty="1")
    positive = {row["lot_id"]: Decimal(str(row["value_base"])) for row in await _details(db_session, positive_id)}
    assert positive == {
        lots[0]: Decimal("3.333333333333"),
        lots[1]: Decimal("3.333333333333"),
        lots[2]: Decimal("3.333333333334"),
    }
    assert sum(positive.values()) == Decimal("10")

    # Negative rounding: reverse order, so the last detail (lots[0]) carries the negative residual.
    negative_id = await _adjust("c02b-round-neg", qty="-3", value="-10", order=list(reversed(lots)), detail_qty="-1")
    negative = {row["lot_id"]: Decimal(str(row["value_base"])) for row in await _details(db_session, negative_id)}
    assert negative == {
        lots[2]: Decimal("-3.333333333333"),
        lots[1]: Decimal("-3.333333333333"),
        lots[0]: Decimal("-3.333333333334"),
    }
    assert sum(negative.values()) == Decimal("-10")

    # Unequal detail quantities (2 + 3 of 10) allocate proportionally: 4 + 6.
    service_details = [{"qty": "2", "lot_id": str(lots[0])}, {"qty": "3", "lot_id": str(lots[1])}]
    split = await service.post(
        {
            "posting_type": "T-07", "transaction_date": "2026-10-23", "idempotency_key": "c02b-split-2-3",
            "source_doc_type": "INVENTORY_ADJUSTMENT", "source_doc_id": str(uuid.uuid4()),
            "movements": [
                _movement(
                    world, "5", value_base="10", movement_type="ADJUSTMENT",
                    details=[
                        {
                            **detail, "inventory_status_id": str(world["status_id"]), "ownership": "OWNED",
                        }
                        for detail in service_details
                    ],
                )
            ],
        }
    )
    split_values = {row["lot_id"]: Decimal(str(row["value_base"])) for row in await _details(db_session, split["transaction_id"])}
    assert split_values == {lots[0]: Decimal("4"), lots[1]: Decimal("6")}
    assert sum(split_values.values()) == Decimal("10")
    # Every physical line of this tenant (3 positive + 2 negative + 5) now sums exactly.
    assert await _c02b_mismatches(db_session, tenant) == []


# --------------------------------------------------------------------------- value-only + legacy gate


async def test_value_only_line_skips_placeholder_detail_and_is_not_a_c02b_failure(db_session, world):
    tenant = world["tenant_id"]
    service = LedgerService(db_session, tenant)
    result = await service.post(
        {
            "posting_type": "T-24", "transaction_date": "2026-10-23", "idempotency_key": "c02b-value-only",
            "movements": [
                {
                    "item_id": str(world["item_id"]), "location_id": str(world["location_id"]),
                    "inventory_status_id": str(world["status_id"]), "qty": "0", "value_base": "25",
                    "movement_type": "REVALUATION",
                }
            ],
        }
    )
    lines = await _lines(db_session, result["transaction_id"])
    assert len(lines) == 1 and Decimal(str(lines[0]["qty_base"])) == 0
    assert Decimal(str(lines[0]["value_base"])) == Decimal("25")
    line_details = await _details(db_session, result["transaction_id"])
    # Value-only lines are not physical allocations: any detail kept has qty 0 (the default
    # zero-qty sentinel is either skipped or carries no quantity position) and the gate excludes them.
    assert all(Decimal(str(row["qty_base"])) == 0 for row in line_details)
    assert await _c02b_mismatches(db_session, tenant) == []


async def test_c02b_gate_flags_legacy_zero_value_details_but_not_new_postings(ledger_client, world, db_session):
    tenant = world["tenant_id"]
    # A legacy-shaped row posted before the allocation change: line value 50, detail value 0.
    txn_id, line_id = uuid.uuid4(), uuid.uuid4()
    await db_session.execute(
        text(
            "INSERT INTO inventory_ledger.inventory_transaction "
            "(id, tenant_id, transaction_type, transaction_date, ledger_sequence, total_qty_base, total_value_base) "
            "VALUES (:id, :tenant, 'T-07', DATE '2026-10-20', 1, 5, 50)"
        ),
        {"id": txn_id, "tenant": tenant},
    )
    await db_session.execute(
        text(
            "INSERT INTO inventory_ledger.inventory_transaction_line "
            "(id, tenant_id, inventory_transaction_id, line_number, item_id, location_id, inventory_status_id, "
            " qty_uom, qty_base, value_base, movement_type, transaction_date) "
            "VALUES (:id, :tenant, :txn, 1, :item, :location, :status, 1, 5, 50, 'RECEIPT', DATE '2026-10-20')"
        ),
        {
            "id": line_id, "tenant": tenant, "txn": txn_id, "item": world["item_id"],
            "location": world["location_id"], "status": world["status_id"],
        },
    )
    await db_session.execute(
        text(
            "INSERT INTO inventory_ledger.inventory_transaction_detail "
            "(id, tenant_id, inventory_transaction_line_id, inventory_transaction_id, transaction_date, "
            " inventory_status_id, qty_base, value_base) "
            "VALUES (:id, :tenant, :line, :txn, DATE '2026-10-20', :status, 5, 0)"
        ),
        {"id": uuid.uuid4(), "tenant": tenant, "line": line_id, "txn": txn_id, "status": world["status_id"]},
    )
    legacy = await _c02b_mismatches(db_session, tenant)
    assert len(legacy) == 1
    assert legacy[0]["line_id"] == line_id
    assert Decimal(str(legacy[0]["value_base"])) == Decimal("50")
    assert Decimal(str(legacy[0]["detail_value"])) == Decimal("0")

    # A new posting allocates value -> only the legacy row remains flagged by the report.
    posted = await _post(
        ledger_client,
        world,
        {
            "posting_type": "T-07", "transaction_date": "2026-10-23",
            "movements": [_movement(world, "4", unit_cost="5", value_base="20")],
        },
        key="c02b-new-after-legacy",
    )
    assert posted.status_code == 201, posted.text
    new_line = (await _lines(db_session, posted.json()["transaction_id"]))[0]
    assert Decimal(str(new_line["value_base"])) == Decimal("20")
    new_details = await _details(db_session, posted.json()["transaction_id"])
    assert len(new_details) == 1 and Decimal(str(new_details[0]["value_base"])) == Decimal("20")
    remaining = await _c02b_mismatches(db_session, tenant)
    assert [row["line_id"] for row in remaining] == [line_id]
