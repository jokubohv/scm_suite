"""FS-04 INV-03/INV-07 + C-03: balances equal detail-grain ledger truth per position, incl. qty_class.

G-16 / review 11 MAJOR-5: the old invariant compared balances to **line** sums (no ``qty_class``, no
detail grain, no full-join arm). This is the corrected C-03 oracle:
* truth = ``SUM(detail.qty_base)`` joined to the line for its ``qty_class``, physical lines only
  (``line.qty_base <> 0`` excludes value-only lines);
* FULL JOIN both ways: a wrong balance is drift, and a non-zero detail position with no balance row
  is drift too;
* a DAP transfer order fixture produces ON_HAND 4 + IN_TRANSIT 6 at the same source key — the old
  oracle could not distinguish this consistent state, the corrected one reports zero drift.
"""

from __future__ import annotations

import uuid
from decimal import Decimal

import pytest
from sqlalchemy import text

from app.modules.inventory_ledger.documents import LedgerDocuments
from app.modules.inventory_ledger.service import LedgerService
from app.tests.integration.inventory_ledger.conftest import _insert_location, seed_world

pytestmark = pytest.mark.integration


_C03_DRIFT_SQL = """
WITH truth AS (
    SELECT l.tenant_id, l.item_id, l.location_id, d.inventory_status_id, d.ownership, l.qty_class,
           d.lot_id, d.serial_id, sum(d.qty_base) AS qty
      FROM inventory_ledger.inventory_transaction_line l
      JOIN inventory_ledger.inventory_transaction_detail d
        ON d.tenant_id = l.tenant_id AND d.inventory_transaction_line_id = l.id
     WHERE l.tenant_id = :tenant AND l.qty_base <> 0
     GROUP BY l.tenant_id, l.item_id, l.location_id, d.inventory_status_id, d.ownership, l.qty_class,
              d.lot_id, d.serial_id
)
SELECT COALESCE(b.qty_class, truth.qty_class) AS qty_class, b.qty_on_hand, truth.qty
  FROM inventory_ledger.inventory_balance b
  FULL JOIN truth
    ON truth.tenant_id = b.tenant_id AND truth.item_id = b.item_id
   AND truth.location_id = b.location_id AND truth.inventory_status_id = b.inventory_status_id
   AND truth.ownership = b.ownership AND truth.qty_class = b.qty_class
   AND truth.lot_id IS NOT DISTINCT FROM b.lot_id AND truth.serial_id IS NOT DISTINCT FROM b.serial_id
 WHERE COALESCE(b.tenant_id, truth.tenant_id) = :tenant
   AND (
        (b.id IS NULL AND COALESCE(truth.qty, 0) <> 0)
     OR (b.id IS NOT NULL AND b.qty_on_hand IS DISTINCT FROM COALESCE(truth.qty, 0))
   )
"""


async def _drift(db_session, tenant_id) -> list:
    return (
        await db_session.execute(text(_C03_DRIFT_SQL), {"tenant": tenant_id})
    ).mappings().all()


async def test_balance_equals_detail_truth_per_position_and_qty_class(db_session) -> None:
    world = await seed_world(db_session)
    tenant = world["tenant_id"]
    service = LedgerService(db_session, tenant)
    documents = LedgerDocuments(service)
    for index, qty in enumerate(("8", "-2", "4")):
        await service.post({
            "posting_type": "T-07", "transaction_date": "2026-10-23",
            "idempotency_key": f"reconcile-{index}",
            "movements": [{
                "item_id": str(world["item_id"]), "location_id": str(world["location_id"]),
                "inventory_status_id": str(world["status_id"]), "qty": qty, "movement_type": "ADJUSTMENT",
            }],
        })
    assert await _drift(db_session, tenant) == []

    # DAP transfer: 10 on hand -> approve 6 -> fulfil. Source ends at ON_HAND 4 + IN_TRANSIT 6 for the
    # same (item, location, status, ownership); the balance rows are per qty_class.
    destination = await _insert_location(db_session, tenant, code=f"C03-DAP-{uuid.uuid4().hex[:5]}")
    order = await documents.create_transfer_order(
        {
            "transaction_date": "2026-10-23",
            "from_location_id": str(world["location_id"]),
            "to_location_id": str(destination),
            "in_transit_ownership": "DAP",
            "lines": [{"item_id": str(world["item_id"]), "qty_requested": "6"}],
        },
        idempotency_key="c03-to",
    )
    await documents.approve_transfer_order(order["id"])
    fulfilled = await documents.fulfil_transfer_order(
        order["id"], [{"line_number": 1}], idempotency_key="c03-t10"
    )
    assert fulfilled["status"] == "FULFILLED"
    rows = (
        await db_session.execute(
            text(
                "SELECT qty_class, qty_on_hand FROM inventory_ledger.inventory_balance "
                "WHERE tenant_id = :tenant AND item_id = :item AND location_id = :location "
                "AND lot_id IS NULL AND serial_id IS NULL ORDER BY qty_class"
            ),
            {"tenant": tenant, "item": world["item_id"], "location": world["location_id"]},
        )
    ).mappings().all()
    assert {row["qty_class"]: Decimal(str(row["qty_on_hand"])) for row in rows} == {
        "IN_TRANSIT": Decimal("6"),
        "ON_HAND": Decimal("4"),
    }
    # The corrected detail-grain oracle: zero drift on the consistent ON_HAND + IN_TRANSIT state.
    assert await _drift(db_session, tenant) == []

    # Full-join arm: removing the IN_TRANSIT balance row exposes a non-zero detail truth with no
    # balance row (the old line-grain LEFT JOIN from balances could never report this).
    await db_session.execute(
        text(
            "DELETE FROM inventory_ledger.inventory_balance WHERE tenant_id = :tenant "
            "AND item_id = :item AND location_id = :location AND qty_class = 'IN_TRANSIT'"
        ),
        {"tenant": tenant, "item": world["item_id"], "location": world["location_id"]},
    )
    missing = await _drift(db_session, tenant)
    assert len(missing) == 1 and missing[0]["qty_class"] == "IN_TRANSIT", missing
    assert Decimal(str(missing[0]["qty"])) == Decimal("6")

    committed = (
        await db_session.execute(
            text("SELECT qty_committed FROM inventory_ledger.inventory_balance WHERE tenant_id = :tenant"),
            {"tenant": tenant},
        )
    ).scalars().all()
    assert all(Decimal(str(value)) >= 0 for value in committed)
