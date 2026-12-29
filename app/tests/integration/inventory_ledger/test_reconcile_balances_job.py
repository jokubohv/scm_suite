"""C-03 / G-16: ``ledger.reconcile_balances_job`` reconciles at detail grain including ``qty_class``.

Review 11 MAJOR-5: the old job grouped detail truth without ``qty_class`` and only LEFT-JOINed from
``inventory_balance``, so a consistent DAP transfer (ON_HAND 4 + IN_TRANSIT 6 at the source) produced
two false mismatches and a detail position with no balance row was invisible. This fixture:
* builds a real DAP transfer (10 on hand -> 6 in transit) and asserts detail truth per qty_class ==
  the two balance rows -> zero mismatches;
* injects a detail-only position at a fresh location (no balance row) -> ``missing_balances == 1``;
* adds the matching balance row -> clean again; corrupts its qty -> ``mismatched_balances == 1``;
* receives the transfer (IN_TRANSIT nets to 0, destination ON_HAND 6) -> still clean.
"""

from __future__ import annotations

import uuid
from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy import text

from app.core.jobs.handlers import ledger_reconcile_balances_job
from app.tests.integration.inventory_ledger.conftest import _insert_location
from app.tests.integration.inventory_ledger.test_transfer_order_flow import (
    _approve,
    _fulfil,
    _post,
    _receive,
    _to,
)

pytestmark = pytest.mark.integration


def _dec(value) -> Decimal:
    return Decimal(str(value if value is not None else 0))


async def _run_job(db_session, tenant_id) -> dict:
    ctx = SimpleNamespace(session=db_session, tenant_id=tenant_id)
    return await ledger_reconcile_balances_job(ctx)


async def test_reconcile_job_detail_grain_qty_class_full_join(ledger_client, world, db_session) -> None:
    item = world["item_id"]
    source = world["location_id"]
    tenant = world["tenant_id"]
    destination = await _insert_location(db_session, tenant, code=f"JOB-DAP-{uuid.uuid4().hex[:5]}")
    await _post(ledger_client, world, [
        {
            "item_id": str(item), "location_id": str(source), "inventory_status_id": str(world["status_id"]),
            "qty": "10", "movement_type": "ADJUSTMENT", "unit_cost": "4", "source_line_ref": "1",
        }
    ])
    order = await _to(
        ledger_client, world, destination,
        lines=[{"item_id": str(item), "qty_requested": "6"}], ownership="DAP",
    )
    await _approve(ledger_client, world, order["id"])
    fulfilled = await _fulfil(ledger_client, world, order["id"], [{"line_number": 1}], key="job-dap-t10")
    assert fulfilled.status_code == 200, fulfilled.text

    # Consistent DAP state: source ON_HAND 4 + source IN_TRANSIT 6 (same item/location/status/owner),
    # destination on-order row qty 0. Old job returned 2 false mismatches here.
    rows = (
        await db_session.execute(
            text(
                "SELECT qty_class, qty_on_hand FROM inventory_ledger.inventory_balance "
                "WHERE tenant_id = :tenant AND item_id = :item AND location_id = :location "
                "ORDER BY qty_class"
            ),
            {"tenant": tenant, "item": item, "location": source},
        )
    ).mappings().all()
    by_class = {str(row["qty_class"]): _dec(row["qty_on_hand"]) for row in rows}
    assert by_class == {"IN_TRANSIT": Decimal("6"), "ON_HAND": Decimal("4")}

    result = await _run_job(db_session, tenant)
    assert result["detail_balance_mismatch"] == 0, result
    assert result["missing_balances"] == 0 and result["mismatched_balances"] == 0
    assert result["negative_balances"] == 0
    assert result["availability_mismatch"] == 0
    assert result["balances"] >= 3

    # --- inject a detail-only truth position at a fresh location (no balance row) ---------------
    orphan_location = await _insert_location(db_session, tenant, code=f"JOB-ORPHAN-{uuid.uuid4().hex[:5]}")
    next_seq = int(
        (
            await db_session.execute(
            text(
                "SELECT COALESCE(MAX(ledger_sequence), 0) + 1 FROM inventory_ledger.inventory_transaction "
                "WHERE tenant_id = :tenant"
            ),
            {"tenant": tenant},
            )
        ).scalar_one()
    )
    txn_id, line_id, detail_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    await db_session.execute(
        text(
            "INSERT INTO inventory_ledger.inventory_transaction "
            "(id, tenant_id, transaction_type, transaction_date, ledger_sequence) "
            "VALUES (:id, :tenant, 'T-07', DATE '2026-10-23', :seq)"
        ),
        {"id": txn_id, "tenant": tenant, "seq": next_seq},
    )
    await db_session.execute(
        text(
            "INSERT INTO inventory_ledger.inventory_transaction_line "
            "(id, tenant_id, inventory_transaction_id, line_number, item_id, location_id, "
            " inventory_status_id, qty_uom, qty_base, movement_type, transaction_date) "
            "VALUES (:id, :tenant, :txn, 1, :item, :loc, :status, 2, 2, 'ADJUSTMENT', DATE '2026-10-23')"
        ),
        {
            "id": line_id, "tenant": tenant, "txn": txn_id, "item": item, "loc": orphan_location,
            "status": world["status_id"],
        },
    )
    await db_session.execute(
        text(
            "INSERT INTO inventory_ledger.inventory_transaction_detail "
            "(id, tenant_id, inventory_transaction_line_id, inventory_transaction_id, transaction_date, "
            " inventory_status_id, qty_base) "
            "VALUES (:id, :tenant, :line, :txn, DATE '2026-10-23', :status, 2)"
        ),
        {"id": detail_id, "tenant": tenant, "line": line_id, "txn": txn_id, "status": world["status_id"]},
    )
    missing = await _run_job(db_session, tenant)
    assert missing["missing_balances"] == 1, missing
    assert missing["mismatched_balances"] == 0, missing
    assert missing["detail_balance_mismatch"] == 1, missing

    # Adding the matching balance row makes the ledger consistent again.
    orphan_balance_id = uuid.uuid4()
    await db_session.execute(
        text(
            "INSERT INTO inventory_ledger.inventory_balance "
            "(id, tenant_id, item_id, location_id, inventory_status_id, ownership, qty_class, lot_id, serial_id, "
            " qty_on_hand, qty_committed, qty_on_order, qty_backordered, value_base, version) "
            "VALUES (:id, :tenant, :item, :loc, :status, 'OWNED', 'ON_HAND', NULL, NULL, 2, 0, 0, 0, 0, 1)"
        ),
        {"id": orphan_balance_id, "tenant": tenant, "item": item, "loc": orphan_location, "status": world["status_id"]},
    )
    clean = await _run_job(db_session, tenant)
    assert clean["detail_balance_mismatch"] == 0, clean
    assert clean["missing_balances"] == 0 and clean["mismatched_balances"] == 0

    # A wrong balance is now reported as a mismatch (the FULL JOIN's other arm).
    await db_session.execute(
        text("UPDATE inventory_ledger.inventory_balance SET qty_on_hand = 5 WHERE id = :id"),
        {"id": orphan_balance_id},
    )
    wrong = await _run_job(db_session, tenant)
    assert wrong["mismatched_balances"] == 1, wrong
    assert wrong["missing_balances"] == 0, wrong
    assert wrong["detail_balance_mismatch"] == 1, wrong
    await db_session.execute(
        text("UPDATE inventory_ledger.inventory_balance SET qty_on_hand = 2 WHERE id = :id"),
        {"id": orphan_balance_id},
    )

    # --- receipt: IN_TRANSIT nets to 0 (zero balance row + zero truth), destination ON_HAND 6 ---
    received = await _receive(ledger_client, world, order["id"], [{"line_number": 1}], key="job-dap-t11")
    assert received.status_code == 200, received.text
    after_receipt = await _run_job(db_session, tenant)
    assert after_receipt["detail_balance_mismatch"] == 0, after_receipt
    assert after_receipt["missing_balances"] == 0 and after_receipt["mismatched_balances"] == 0
    received_rows = (
        await db_session.execute(
            text(
                "SELECT location_id, qty_class, qty_on_hand FROM inventory_ledger.inventory_balance "
                "WHERE tenant_id = :tenant AND item_id = :item AND location_id IN (:src, :dst) "
                "ORDER BY location_id, qty_class"
            ),
            {"tenant": tenant, "item": item, "src": source, "dst": destination},
        )
    ).mappings().all()
    by_key = {(str(row["location_id"]), str(row["qty_class"])): _dec(row["qty_on_hand"]) for row in received_rows}
    assert by_key[(str(source), "ON_HAND")] == Decimal("4")
    assert by_key[(str(source), "IN_TRANSIT")] == Decimal("0")
    assert by_key[(str(destination), "ON_HAND")] == Decimal("6")

    # A missing balance for the in-transit zero row is *not* flagged (truth is zero); deleting the
    # destination ON_HAND balance row makes its non-zero truth (6) surface as a missing balance.
    await db_session.execute(
        text("DELETE FROM inventory_ledger.inventory_balance WHERE tenant_id = :tenant "
             "AND item_id = :item AND location_id = :dst AND qty_class = 'ON_HAND'"),
        {"tenant": tenant, "item": item, "dst": destination},
    )
    detected = await _run_job(db_session, tenant)
    assert detected["missing_balances"] == 1, detected
    assert detected["mismatched_balances"] == 0, detected


async def test_reconcile_job_availability_is_policy_aware_for_over_commit(ledger_client, world, db_session) -> None:
    """F3: a COMPLETE-mode backorder may leave committed > on-hand.

    ``qty_available`` is generated as ``GREATEST(on_hand - committed, 0)``; the old
    ``on_hand <> committed + available`` formula false-positived this valid policy state. The job
    must report availability_mismatch = 0 and count the over-committed position separately.
    """
    item, source, tenant = world["item_id"], world["location_id"], world["tenant_id"]
    await _post(ledger_client, world, [
        {
            "item_id": str(item), "location_id": str(source), "inventory_status_id": str(world["status_id"]),
            "qty": "5", "movement_type": "ADJUSTMENT", "unit_cost": "2", "source_line_ref": "1",
        }
    ])
    # Policy-allowed COMPLETE over-commit: on_hand 5, committed 10, backordered 5, available 0.
    await db_session.execute(
        text(
            "UPDATE inventory_ledger.inventory_balance SET qty_committed = 10, qty_backordered = 5 "
            "WHERE tenant_id = :tenant AND item_id = :item AND location_id = :location "
            "AND qty_class = 'ON_HAND' AND lot_id IS NULL AND serial_id IS NULL"
        ),
        {"tenant": tenant, "item": item, "location": source},
    )
    row = (
        await db_session.execute(
            text(
                "SELECT qty_on_hand, qty_committed, qty_available, qty_backordered "
                "FROM inventory_ledger.inventory_balance WHERE tenant_id = :tenant AND item_id = :item "
                "AND location_id = :location AND qty_class = 'ON_HAND' AND lot_id IS NULL AND serial_id IS NULL"
            ),
            {"tenant": tenant, "item": item, "location": source},
        )
    ).mappings().one()
    assert _dec(row["qty_on_hand"]) == Decimal("5") and _dec(row["qty_committed"]) == Decimal("10")
    assert _dec(row["qty_available"]) == Decimal("0") and _dec(row["qty_backordered"]) == Decimal("5")

    result = await _run_job(db_session, tenant)
    assert result["availability_mismatch"] == 0, result
    assert result["over_committed_balances"] == 1, result
    assert result["detail_balance_mismatch"] == 0 and result["negative_balances"] == 0, result
