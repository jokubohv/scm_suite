"""FS-04 INV-04/INV-07 + C-06: commitments never exceed on-hand and availability stays non-negative.

Phase 3 (D-03) target oracle: ``balance.qty_committed`` is **derived** from outstanding commitments
(``qty_committed − qty_fulfilled − released_qty`` over ACTIVE/PARTIALLY_FULFILLED), not independently
mutated. The old as-built oracle ``Σ(qty_committed − released_qty) over status <> RELEASED`` is
replaced, and the fixture now includes a partially fulfilled commitment and a release so the target
formula is actually exercised.
"""

from __future__ import annotations

from decimal import Decimal

import pytest
from sqlalchemy import text

from app.modules.inventory_ledger.documents import LedgerDocuments
from app.modules.inventory_ledger.errors import InsufficientAvailable
from app.modules.inventory_ledger.service import LedgerService
from app.tests.integration.inventory_ledger.conftest import seed_world

pytestmark = pytest.mark.integration


async def test_commitment_guards_and_rollups(db_session) -> None:
    world = await seed_world(db_session)
    ledger = LedgerService(db_session, world["tenant_id"])
    documents = LedgerDocuments(ledger)
    await ledger.post({
        "posting_type": "T-07", "transaction_date": "2026-10-23", "idempotency_key": "commit-inv-seed",
        "movements": [{
            "item_id": str(world["item_id"]), "location_id": str(world["location_id"]),
            "inventory_status_id": str(world["status_id"]), "qty": "10", "movement_type": "ADJUSTMENT",
        }],
    })
    commitment = await documents.commit({
        "source_type": "SALES_ORDER", "source_line_ref": "INV-SO-1", "item_id": str(world["item_id"]),
        "location_id": str(world["location_id"]), "inventory_status_id": str(world["status_id"]), "qty": "6",
    }, idempotency_key="commit-inv-1")
    assert commitment["qty_committed"] == "6"
    assert commitment["qty_allocated"] == "6"
    commitment_id = commitment["commitment_id"]

    with pytest.raises(InsufficientAvailable):
        await documents.commit({
            "source_type": "SALES_ORDER", "source_line_ref": "INV-SO-2", "item_id": str(world["item_id"]),
            "location_id": str(world["location_id"]), "inventory_status_id": str(world["status_id"]), "qty": "5",
        }, idempotency_key="commit-inv-2")

    # Partial fulfilment consumes 2 of the 6: outstanding = 4, on-hand = 8, available = 4.
    fulfilled = await documents.post_fulfillment(
        {
            "lines": [{
                "item_id": str(world["item_id"]), "location_id": str(world["location_id"]),
                "inventory_status_id": str(world["status_id"]), "qty": "2",
                "commitment_id": commitment_id,
            }]
        },
        idempotency_key="commit-inv-fulfil-1",
    )
    assert fulfilled["transaction_id"]

    async def _rollup_rows():
        return (
            await db_session.execute(
                text("""
                    SELECT b.qty_on_hand, b.qty_committed, b.qty_available,
                           (SELECT coalesce(sum(greatest(c.qty_committed - c.qty_fulfilled - c.released_qty, 0)), 0)
                              FROM inventory_ledger.inventory_commitment c
                             WHERE c.tenant_id = b.tenant_id AND c.item_id = b.item_id
                               AND c.location_id = b.location_id
                               AND c.inventory_status_id = b.inventory_status_id AND c.ownership = b.ownership
                               AND c.status IN ('ACTIVE','PARTIALLY_FULFILLED')) AS commitment_sum,
                           (SELECT count(*) FROM inventory_ledger.inventory_commitment c
                             WHERE c.tenant_id = b.tenant_id AND c.item_id = b.item_id
                               AND c.location_id = b.location_id
                               AND c.released_qty > c.qty_committed) AS released_violations,
                           (SELECT count(*) FROM inventory_ledger.inventory_commitment c
                             WHERE c.tenant_id = b.tenant_id AND c.item_id = b.item_id
                               AND c.location_id = b.location_id
                               AND c.qty_fulfilled + c.released_qty + c.qty_backordered > c.qty_committed)
                                AS bound_violations
                      FROM inventory_ledger.inventory_balance b
                     WHERE b.tenant_id = :tenant AND b.qty_class = 'ON_HAND'
                       AND b.lot_id IS NULL AND b.serial_id IS NULL
                """),
                {"tenant": world["tenant_id"]},
            )
        ).mappings().all()

    rows = await _rollup_rows()
    assert len(rows) == 1
    row = rows[0]
    assert Decimal(str(row["qty_on_hand"])) == Decimal("8")
    assert Decimal(str(row["qty_committed"])) == Decimal("4")  # 6 - 2 fulfilled
    assert Decimal(str(row["qty_available"])) == Decimal("4")
    for entry in rows:
        assert Decimal(str(entry["qty_committed"])) <= Decimal(str(entry["qty_on_hand"]))
        assert Decimal(str(entry["qty_available"])) >= 0
        # C-06 target: the balance is exactly the outstanding commitment sum.
        assert Decimal(str(entry["qty_committed"])) == Decimal(str(entry["commitment_sum"]))
        assert int(entry["released_violations"]) == 0
        assert int(entry["bound_violations"]) == 0

    # Still can't commit beyond the remaining available qty (4).
    with pytest.raises(InsufficientAvailable):
        await documents.commit({
            "source_type": "SALES_ORDER", "source_line_ref": "INV-SO-3", "item_id": str(world["item_id"]),
            "location_id": str(world["location_id"]), "inventory_status_id": str(world["status_id"]), "qty": "5",
        }, idempotency_key="commit-inv-3")

    # Releasing the remaining 4 derives committed back to 0; a repeated release does not over-release.
    released = await documents.release_commitment(commitment_id)
    assert released["status"] == "RELEASED" and released["qty_outstanding"] == "0"
    repeat = await documents.release_commitment(commitment_id)
    assert repeat["status"] == "RELEASED" and repeat["released_qty"] == "0"
    rows = await _rollup_rows()
    row = rows[0]
    assert Decimal(str(row["qty_committed"])) == Decimal("0")
    assert Decimal(str(row["qty_available"])) == Decimal("8")
    for entry in rows:
        assert Decimal(str(entry["qty_committed"])) == Decimal(str(entry["commitment_sum"]))
        assert Decimal(str(entry["qty_available"])) >= 0
        assert int(entry["released_violations"]) == 0
        assert int(entry["bound_violations"]) == 0
