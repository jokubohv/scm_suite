"""Phase 3B imports (BLOCKER-1 / R-01 / R-08 / M-21 / D-10 / C-12): real posting, links, idempotency.

Covers:
* OPENING_BALANCE and ADJUSTMENT rows each create + post a real T-07 adjustment transaction with
  ``adjustment_source=IMPORT``, batch/row links, ``inventory_transaction.import_batch_id`` and
  ``import_batch_row.inventory_transaction_id``; the batch is POSTED only when every row is POSTED.
* invalid rows stay INVALID and can never promote a batch to POSTED (POSTED ⇒ all rows POSTED,
  success_count == row_count; PARTIAL ⇒ mix; FAILED ⇒ 0 posted).
* a post-time failure (negative inventory) rolls back that row's adjustment/transaction (row FAILED
  only), the other row posts, counts are preserved; once stock exists, a retry posts the failed row
  without double-posting the already POSTED row.
* unsupported import types (COUNT/ITEM/PRICE/OPENING_SERIAL/unknown) are rejected with a clear 422 and
  legacy unsupported batches are never posted.
* legacy fake-POSTED rows (POSTED with no real transaction) are reset to FAILED and re-posted for real
  (R-01); old orphan DRAFT adjustments are not auto-linked.
* replay/retry of a POSTED batch is a no-op (same transactions, same counts); same-key create replays.
"""

from __future__ import annotations

import json
import uuid
from decimal import Decimal

import pytest
from sqlalchemy import text

from app.tests.integration.inventory_ledger.conftest import _insert_location

pytestmark = pytest.mark.integration


def _row(world, *, qty="3", location_id=None, **extra):
    row = {
        "item_id": str(world["item_id"]),
        "location_id": str(location_id or world["location_id"]),
        "inventory_status_id": str(world["status_id"]),
        "qty": qty,
        "unit_cost": "2",
    }
    row.update(extra)
    return row


async def _stock(client, world, *, qty="10", location_id=None, unit_cost="4", key=None):
    movement = {
        "item_id": str(world["item_id"]),
        "location_id": str(location_id or world["location_id"]),
        "inventory_status_id": str(world["status_id"]),
        "qty": qty,
        "movement_type": "ADJUSTMENT",
        "unit_cost": unit_cost,
        "source_line_ref": "1",
    }
    response = await client.post(
        "/api/v1/inventory-transactions",
        json={"posting_type": "T-07", "transaction_date": "2026-10-23", "movements": [movement]},
        headers=world["headers"] | {"Idempotency-Key": key or f"stock-{uuid.uuid4().hex}"},
    )
    assert response.status_code == 201, response.text
    return response.json()


async def _create_import(client, world, *, import_type="ADJUSTMENT", rows, key=None, **extra):
    return await client.post(
        "/api/v1/imports",
        json={"import_type": import_type, "rows": rows, **extra},
        headers=world["headers"] | {"Idempotency-Key": key or f"imp-{uuid.uuid4().hex}"},
    )


async def _validate(client, world, batch_id):
    return await client.post(
        f"/api/v1/imports/{batch_id}/validate",
        headers=world["headers"] | {"Idempotency-Key": f"val-{uuid.uuid4().hex}"},
    )


async def _post_batch(client, world, batch_id, key=None):
    return await client.post(
        f"/api/v1/imports/{batch_id}/post",
        headers=world["headers"] | {"Idempotency-Key": key or f"post-{uuid.uuid4().hex}"},
    )


async def _retry_batch(client, world, batch_id, key=None):
    return await client.post(
        f"/api/v1/imports/{batch_id}/retry",
        headers=world["headers"] | {"Idempotency-Key": key or f"retry-{uuid.uuid4().hex}"},
    )


async def _batch(client, world, batch_id) -> dict:
    response = await client.get(f"/api/v1/imports/{batch_id}", headers=world["headers"])
    assert response.status_code == 200, response.text
    return response.json()


async def _rows(client, world, batch_id) -> dict[int, dict]:
    response = await client.get(f"/api/v1/imports/{batch_id}/rows", headers=world["headers"])
    assert response.status_code == 200, response.text
    return {int(row["row_number"]): row for row in response.json()["items"]}


async def _on_hand(client, world, location_id) -> Decimal:
    response = await client.get(
        "/api/v1/inventory/availability",
        headers=world["headers"],
        params={"item_id": str(world["item_id"]), "location_id": str(location_id)},
    )
    assert response.status_code == 200, response.text
    return Decimal(str(response.json()["on_hand"]))


async def _assert_c12(db_session, tenant_id) -> None:
    """C-12 batch/row/link invariants over every import batch in the tenant."""
    async def scalar(sql: str, **params):
        return int((await db_session.execute(text(sql), {"tenant": tenant_id, **params})).scalar_one())

    # POSTED row -> real T-07 transaction linked to the same batch -> POSTED IMPORT adjustment -> row.
    bad_posted = await scalar(
        """
        SELECT count(*) FROM inventory_ledger.import_batch_row r
         WHERE r.tenant_id = :tenant AND r.status = 'POSTED' AND (
             r.inventory_transaction_id IS NULL
          OR r.entity_type IS DISTINCT FROM 'INVENTORY_ADJUSTMENT' OR r.entity_id IS NULL
          OR NOT EXISTS (
                SELECT 1 FROM inventory_ledger.inventory_transaction t
                 WHERE t.tenant_id = r.tenant_id AND t.id = r.inventory_transaction_id
                   AND t.import_batch_id = r.import_batch_id
                   AND t.transaction_type = 'T-07'
                   AND t.source_doc_type = 'INVENTORY_ADJUSTMENT'
                   AND t.source_doc_id = r.entity_id)
          OR NOT EXISTS (
                SELECT 1 FROM inventory_ledger.inventory_adjustment a
                 WHERE a.tenant_id = r.tenant_id AND a.id = r.entity_id
                   AND a.status = 'POSTED' AND a.adjustment_source = 'IMPORT'
                   AND a.posted_transaction_id = r.inventory_transaction_id
                   AND a.import_batch_id = r.import_batch_id
                   AND a.import_batch_row_id = r.id)
         )
        """
    )
    assert bad_posted == 0, "POSTED import row without a real, fully linked import transaction"
    # Non-POSTED rows never carry a transaction link.
    linked_non_posted = await scalar(
        "SELECT count(*) FROM inventory_ledger.import_batch_row "
        "WHERE tenant_id = :tenant AND status <> 'POSTED' AND inventory_transaction_id IS NOT NULL"
    )
    assert linked_non_posted == 0
    # No orphan/unlinked IMPORT adjustment; one adjustment per import row.
    unlinked_adjustments = await scalar(
        """
        SELECT count(*) FROM inventory_ledger.inventory_adjustment a
         WHERE a.tenant_id = :tenant AND a.adjustment_source = 'IMPORT'
           AND NOT EXISTS (
                SELECT 1 FROM inventory_ledger.import_batch_row r
                 WHERE r.tenant_id = a.tenant_id AND r.entity_type = 'INVENTORY_ADJUSTMENT'
                   AND r.entity_id = a.id AND r.status = 'POSTED'
                   AND r.inventory_transaction_id = a.posted_transaction_id)
        """
    )
    assert unlinked_adjustments == 0
    duplicate_row_links = await scalar(
        "SELECT count(*) FROM (SELECT import_batch_row_id FROM inventory_ledger.inventory_adjustment "
        "WHERE tenant_id = :tenant AND import_batch_row_id IS NOT NULL "
        "GROUP BY import_batch_row_id HAVING count(*) > 1) d"
    )
    assert duplicate_row_links == 0
    orphan_txn_batch = await scalar(
        "SELECT count(*) FROM inventory_ledger.inventory_transaction t "
        "WHERE t.tenant_id = :tenant AND t.import_batch_id IS NOT NULL AND NOT EXISTS ("
        "  SELECT 1 FROM inventory_ledger.import_batch b "
        "   WHERE b.tenant_id = t.tenant_id AND b.id = t.import_batch_id)"
    )
    assert orphan_txn_batch == 0
    # D-09/P4-3: every POSTED import row's real transaction carries a LEDGER_SOURCE edge from its
    # INVENTORY_ADJUSTMENT (qty/amount = absolute header totals), exactly one per transaction.
    bad_provenance = await scalar(
        """
        SELECT count(*) FROM inventory_ledger.import_batch_row r
          JOIN inventory_ledger.inventory_transaction t
            ON t.tenant_id = r.tenant_id AND t.id = r.inventory_transaction_id
         WHERE r.tenant_id = :tenant AND r.status = 'POSTED'
           AND NOT EXISTS (
                SELECT 1 FROM platform.document_link l
                 WHERE l.tenant_id = r.tenant_id AND l.link_type = 'LEDGER_SOURCE'
                   AND l.from_type = 'INVENTORY_ADJUSTMENT' AND l.from_id = r.entity_id
                   AND l.to_type = 'INVENTORY_TRANSACTION' AND l.to_id = r.inventory_transaction_id
                   AND l.qty = abs(t.total_qty_base) AND l.amount_base = abs(t.total_value_base))
        """
    )
    assert bad_provenance == 0, "POSTED import row without LEDGER_SOURCE provenance from its adjustment"
    duplicate_provenance = await scalar(
        """
        SELECT count(*) FROM (
            SELECT l.to_id FROM platform.document_link l
             WHERE l.tenant_id = :tenant AND l.link_type = 'LEDGER_SOURCE'
               AND l.from_type = 'INVENTORY_ADJUSTMENT'
               AND l.to_type = 'INVENTORY_TRANSACTION'
             GROUP BY l.to_id HAVING count(*) > 1
        ) d
        """
    )
    assert duplicate_provenance == 0, "duplicate LEDGER_SOURCE edge for an import transaction"

    batches = (
        await db_session.execute(
            text("SELECT * FROM inventory_ledger.import_batch WHERE tenant_id = :tenant ORDER BY created_at, id"),
            {"tenant": tenant_id},
        )
    ).mappings().all()
    for batch in batches:
        rows = (
            await db_session.execute(
                text(
                    "SELECT status, inventory_transaction_id FROM inventory_ledger.import_batch_row "
                    "WHERE tenant_id = :tenant AND import_batch_id = :batch"
                ),
                {"tenant": tenant_id, "batch": batch["id"]},
            )
        ).mappings().all()
        statuses = [str(row["status"]) for row in rows]
        posted = statuses.count("POSTED")
        errors = statuses.count("INVALID") + statuses.count("FAILED")
        total = len(rows)
        assert int(batch["row_count"]) == total, batch["id"]
        if str(batch["status"]) == "POSTED":
            assert total > 0 and posted == total, (batch["id"], statuses)
            assert int(batch["success_count"]) == total and int(batch["error_count"]) == 0
            assert all(status == "POSTED" for status in statuses)
        elif str(batch["status"]) == "PARTIAL":
            assert 0 < posted < total, (batch["id"], statuses)
            assert int(batch["success_count"]) == posted
            assert int(batch["error_count"]) == errors == total - posted
            assert "POSTED" in statuses and any(status != "POSTED" for status in statuses)
        elif str(batch["status"]) == "FAILED":
            assert posted == 0
            assert int(batch["success_count"]) == 0
            assert int(batch["error_count"]) == errors == total
        elif str(batch["status"]) in {"UPLOADED", "VALIDATED"}:
            assert posted == 0
        else:  # pragma: no cover - unexpected state
            raise AssertionError(f"unexpected import batch status {batch['status']!r}")
        txn_count = await scalar(
            "SELECT count(*) FROM inventory_ledger.inventory_transaction "
            "WHERE tenant_id = :tenant AND import_batch_id = :batch",
            batch=batch["id"],
        )
        assert txn_count == posted, (batch["id"], txn_count, posted)


async def test_opening_balance_posts_real_linked_transactions_and_replays(ledger_client, world, db_session) -> None:
    tenant = world["tenant_id"]
    second = await _insert_location(db_session, tenant, code=f"IMP-OB-{uuid.uuid4().hex[:5]}")
    created = await _create_import(
        ledger_client, world, import_type="OPENING_BALANCE",
        rows=[_row(world, qty="7", unit_cost="3"), _row(world, qty="5", location_id=second, unit_cost="2")],
        key="imp-ob-key-1", memo="opening stock", options={"transaction_date": "2026-10-23"},
    )
    assert created.status_code == 201, created.text
    batch = created.json()
    batch_id = batch["id"]
    assert batch["status"] == "UPLOADED" and batch["row_count"] == 2 and batch["success_count"] == 0
    assert batch["import_type"] == "OPENING_BALANCE"

    # Same Idempotency-Key replays the batch (no duplicate rows).
    replay_create = await _create_import(
        ledger_client, world, import_type="OPENING_BALANCE",
        rows=[_row(world, qty="99")], key="imp-ob-key-1",
    )
    assert replay_create.status_code == 201, replay_create.text
    assert replay_create.json()["id"] == batch_id
    assert replay_create.json().get("replayed") is True
    assert (await _batch(ledger_client, world, batch_id))["row_count"] == 2

    validated = await _validate(ledger_client, world, batch_id)
    assert validated.status_code == 200, validated.text
    assert validated.json()["status"] == "VALIDATED"
    assert validated.json()["valid_count"] == 2 and validated.json()["error_count"] == 0

    posted = await _post_batch(ledger_client, world, batch_id, key="imp-ob-post-1")
    assert posted.status_code == 200, posted.text
    result = posted.json()
    assert result["status"] == "POSTED"
    assert result["posted_count"] == 2 and result["failed_count"] == 0
    assert result["success_count"] == 2 and result["error_count"] == 0 and result["row_count"] == 2
    assert result.get("replayed") is False

    batch_after = await _batch(ledger_client, world, batch_id)
    assert batch_after["status"] == "POSTED"
    assert batch_after["success_count"] == 2 and batch_after["error_count"] == 0 and batch_after["row_count"] == 2
    assert batch_after["started_at"] is not None and batch_after["finished_at"] is not None

    rows = await _rows(ledger_client, world, batch_id)
    txn_ids: dict[int, str] = {}
    for number in (1, 2):
        row = rows[number]
        assert row["status"] == "POSTED"
        assert row["error_code"] is None and row["inventory_transaction_id"] is not None
        assert row["entity_type"] == "INVENTORY_ADJUSTMENT" and row["entity_id"] is not None
        txn_ids[number] = row["inventory_transaction_id"]

        txn_response = await ledger_client.get(
            f"/api/v1/inventory-transactions/{row['inventory_transaction_id']}", headers=world["headers"]
        )
        assert txn_response.status_code == 200, txn_response.text
        txn = txn_response.json()
        assert txn["transaction_type"] == "T-07"
        assert txn["source_doc_type"] == "INVENTORY_ADJUSTMENT"
        assert txn["source_doc_id"] == row["entity_id"]
        assert txn["import_batch_id"] == batch_id
        assert Decimal(str(txn["total_qty_base"])) == Decimal(str(row["raw_row"]["qty"]))

        adjustment_response = await ledger_client.get(
            f"/api/v1/inventory-adjustments/{row['entity_id']}", headers=world["headers"]
        )
        assert adjustment_response.status_code == 200, adjustment_response.text
        adjustment = adjustment_response.json()
        assert adjustment["status"] == "POSTED" and adjustment["adjustment_source"] == "IMPORT"
        assert adjustment["import_batch_id"] == batch_id
        assert adjustment["import_batch_row_id"] == row["id"]
        assert adjustment["posted_transaction_id"] == row["inventory_transaction_id"]
        assert adjustment["document_number"].startswith(f"IMP-{batch_id[:8].upper()}-")
        assert sum(Decimal(str(line["qty_delta"])) for line in adjustment["lines"]) == Decimal(
            str(row["raw_row"]["qty"])
        )
        assert adjustment["memo"] == "opening stock"

    # Stock actually moved.
    assert await _on_hand(ledger_client, world, world["location_id"]) == Decimal("7")
    assert await _on_hand(ledger_client, world, second) == Decimal("5")
    await _assert_c12(db_session, tenant)

    # Replay of post/retry on a POSTED batch: no-op, same transactions, counts preserved.
    for action in (_post_batch, _retry_batch):
        replay = await action(ledger_client, world, batch_id)
        assert replay.status_code == 200, replay.text
        replayed = replay.json()
        assert replayed["status"] == "POSTED"
        assert replayed["posted_count"] == 0 and replayed["failed_count"] == 0
        assert replayed["success_count"] == 2 and replayed["error_count"] == 0
        assert replayed.get("replayed") is True
    rows_again = await _rows(ledger_client, world, batch_id)
    assert {n: rows_again[n]["inventory_transaction_id"] for n in (1, 2)} == txn_ids
    assert await _on_hand(ledger_client, world, world["location_id"]) == Decimal("7")
    assert await _on_hand(ledger_client, world, second) == Decimal("5")
    txn_count = (
        await db_session.execute(
            text(
                "SELECT count(*) FROM inventory_ledger.inventory_transaction "
                "WHERE tenant_id = :tenant AND import_batch_id = :batch"
            ),
            {"tenant": tenant, "batch": uuid.UUID(batch_id)},
        )
    ).scalar_one()
    assert int(txn_count) == 2
    keys = (
        await db_session.execute(
            text(
                "SELECT idempotency_key FROM inventory_ledger.inventory_transaction "
                "WHERE tenant_id = :tenant AND import_batch_id = :batch ORDER BY idempotency_key"
            ),
            {"tenant": tenant, "batch": uuid.UUID(batch_id)},
        )
    ).scalars().all()
    assert list(keys) == [f"import:{batch_id}:1", f"import:{batch_id}:2"]
    await _assert_c12(db_session, tenant)


async def test_adjustment_import_failure_is_isolated_retry_preserves_counts_and_posts_for_real(
    ledger_client, world, db_session
) -> None:
    tenant = world["tenant_id"]
    empty_location = await _insert_location(db_session, tenant, code=f"IMP-EMPTY-{uuid.uuid4().hex[:5]}")
    created = await _create_import(
        ledger_client, world, import_type="ADJUSTMENT",
        rows=[
            _row(world, qty="5", unit_cost="2"),
            _row(world, qty="-3", location_id=empty_location, unit_cost="2"),
        ],
        key="imp-adj-key-1",
    )
    assert created.status_code == 201, created.text
    batch_id = created.json()["id"]
    validated = await _validate(ledger_client, world, batch_id)
    assert validated.status_code == 200, validated.text
    assert validated.json()["status"] == "VALIDATED" and validated.json()["valid_count"] == 2

    # Row 2 fails at post time (negative inventory blocked); row 1 posts for real.
    posted = await _post_batch(ledger_client, world, batch_id, key="imp-adj-post-1")
    assert posted.status_code == 200, posted.text
    result = posted.json()
    assert result["status"] == "PARTIAL"
    assert result["posted_count"] == 1 and result["failed_count"] == 1
    assert result["success_count"] == 1 and result["error_count"] == 1 and result["row_count"] == 2

    batch = await _batch(ledger_client, world, batch_id)
    assert batch["status"] == "PARTIAL" and batch["success_count"] == 1 and batch["error_count"] == 1
    rows = await _rows(ledger_client, world, batch_id)
    assert rows[1]["status"] == "POSTED" and rows[1]["inventory_transaction_id"] is not None
    assert rows[2]["status"] == "FAILED"
    assert rows[2]["inventory_transaction_id"] is None
    assert rows[2]["error_code"] == "POSTING_FAILED" and rows[2]["error_detail"]
    # The failed row's adjustment/transaction rolled back with its savepoint: no POSTED leftover.
    assert rows[2]["entity_id"] is None
    failed_adjustments = (
        await db_session.execute(
            text(
                "SELECT count(*) FROM inventory_ledger.inventory_adjustment "
                "WHERE tenant_id = :tenant AND import_batch_row_id = :row"
            ),
            {"tenant": tenant, "row": uuid.UUID(rows[2]["id"])},
        )
    ).scalar_one()
    assert int(failed_adjustments) == 0
    import_adjustments = (
        await db_session.execute(
            text(
                "SELECT count(*) FROM inventory_ledger.inventory_adjustment "
                "WHERE tenant_id = :tenant AND adjustment_source = 'IMPORT' AND import_batch_id = :batch"
            ),
            {"tenant": tenant, "batch": uuid.UUID(batch_id)},
        )
    ).scalar_one()
    assert int(import_adjustments) == 1  # only row 1's adjustment exists
    txns_for_batch = (
        await db_session.execute(
            text(
                "SELECT count(*) FROM inventory_ledger.inventory_transaction "
                "WHERE tenant_id = :tenant AND import_batch_id = :batch"
            ),
            {"tenant": tenant, "batch": uuid.UUID(batch_id)},
        )
    ).scalar_one()
    assert int(txns_for_batch) == 1
    assert await _on_hand(ledger_client, world, world["location_id"]) == Decimal("5")
    assert await _on_hand(ledger_client, world, empty_location) == Decimal("0")
    await _assert_c12(db_session, tenant)

    # Retry while still insufficient: row 1 is NOT re-posted; counts are preserved (not overwritten).
    retry_fail = await _retry_batch(ledger_client, world, batch_id, key="imp-adj-retry-1")
    assert retry_fail.status_code == 200, retry_fail.text
    again = retry_fail.json()
    assert again["status"] == "PARTIAL"
    assert again["posted_count"] == 0 and again["failed_count"] == 1
    assert again["success_count"] == 1 and again["error_count"] == 1
    rows_retry = await _rows(ledger_client, world, batch_id)
    assert rows_retry[1]["inventory_transaction_id"] == rows[1]["inventory_transaction_id"]
    assert rows_retry[2]["status"] == "FAILED"
    assert await _on_hand(ledger_client, world, world["location_id"]) == Decimal("5")
    assert (
        await db_session.execute(
            text(
                "SELECT count(*) FROM inventory_ledger.inventory_transaction "
                "WHERE tenant_id = :tenant AND import_batch_id = :batch"
            ),
            {"tenant": tenant, "batch": uuid.UUID(batch_id)},
        )
    ).scalar_one() == 1
    await _assert_c12(db_session, tenant)

    # Stock arrives at the empty location; retry now posts row 2 for real -> batch POSTED.
    await _stock(ledger_client, world, qty="10", location_id=empty_location, key="imp-adj-restock")
    retry_ok = await _retry_batch(ledger_client, world, batch_id, key="imp-adj-retry-2")
    assert retry_ok.status_code == 200, retry_ok.text
    final = retry_ok.json()
    assert final["status"] == "POSTED"
    assert final["posted_count"] == 1 and final["failed_count"] == 0
    assert final["success_count"] == 2 and final["error_count"] == 0 and final["row_count"] == 2
    rows_final = await _rows(ledger_client, world, batch_id)
    assert rows_final[2]["status"] == "POSTED" and rows_final[2]["inventory_transaction_id"] is not None
    assert rows_final[1]["inventory_transaction_id"] == rows[1]["inventory_transaction_id"]
    assert rows_final[2]["error_code"] is None and rows_final[2]["entity_id"] is not None
    assert await _on_hand(ledger_client, world, world["location_id"]) == Decimal("5")
    assert await _on_hand(ledger_client, world, empty_location) == Decimal("7")
    batch_final = await _batch(ledger_client, world, batch_id)
    assert batch_final["status"] == "POSTED"
    assert batch_final["success_count"] == 2 and batch_final["error_count"] == 0
    txns_final = (
        await db_session.execute(
            text(
                "SELECT count(*) FROM inventory_ledger.inventory_transaction "
                "WHERE tenant_id = :tenant AND import_batch_id = :batch"
            ),
            {"tenant": tenant, "batch": uuid.UUID(batch_id)},
        )
    ).scalar_one()
    assert int(txns_final) == 2
    adjust_final = (
        await db_session.execute(
            text(
                "SELECT count(*) FROM inventory_ledger.inventory_adjustment "
                "WHERE tenant_id = :tenant AND adjustment_source = 'IMPORT' AND import_batch_id = :batch"
            ),
            {"tenant": tenant, "batch": uuid.UUID(batch_id)},
        )
    ).scalar_one()
    assert int(adjust_final) == 2
    events = (
        await db_session.execute(
            text(
                "SELECT event_type FROM platform.outbox_event "
                "WHERE tenant_id = :tenant AND aggregate_id = :batch ORDER BY occurred_at"
            ),
            {"tenant": tenant, "batch": uuid.UUID(batch_id)},
        )
    ).scalars().all()
    assert "import.partial" in events and "import.posted" in events
    await _assert_c12(db_session, tenant)


async def test_invalid_rows_can_never_promote_a_batch_to_posted(ledger_client, world, db_session) -> None:
    tenant = world["tenant_id"]
    good = _row(world, qty="4", unit_cost="2")
    missing_qty = _row(world, qty="1")
    missing_qty.pop("qty")
    bad_item = _row(world, qty="1", item_id=str(uuid.uuid4()))
    zero_qty = _row(world, qty="0")
    created = await _create_import(
        ledger_client, world, import_type="ADJUSTMENT",
        rows=[good, missing_qty, bad_item, zero_qty], key="imp-invalid-key-1",
    )
    assert created.status_code == 201, created.text
    batch_id = created.json()["id"]

    validated = await _validate(ledger_client, world, batch_id)
    assert validated.status_code == 200, validated.text
    v = validated.json()
    assert v["status"] == "PARTIAL"
    assert v["valid_count"] == 1 and v["invalid_count"] == 3 and v["error_count"] == 3

    # Posting only touches VALID rows; INVALID rows stay INVALID -> batch is PARTIAL, never POSTED.
    posted = await _post_batch(ledger_client, world, batch_id, key="imp-invalid-post-1")
    assert posted.status_code == 200, posted.text
    result = posted.json()
    assert result["status"] == "PARTIAL"
    assert result["posted_count"] == 1 and result["failed_count"] == 0
    assert result["success_count"] == 1 and result["error_count"] == 3 and result["row_count"] == 4

    rows = await _rows(ledger_client, world, batch_id)
    assert rows[1]["status"] == "POSTED" and rows[1]["inventory_transaction_id"] is not None
    for number in (2, 3, 4):
        assert rows[number]["status"] == "INVALID", (number, rows[number])
        assert rows[number]["inventory_transaction_id"] is None
        assert rows[number]["error_code"] and rows[number]["error_detail"]
        assert rows[number]["entity_id"] is None
    assert rows[2]["error_code"] == "MISSING_FIELD"
    assert rows[3]["error_code"] == "UNKNOWN_REFERENCE"
    assert rows[4]["error_code"] == "INVALID_QTY"
    batch = await _batch(ledger_client, world, batch_id)
    assert batch["status"] == "PARTIAL"
    assert batch["success_count"] == 1 and batch["error_count"] == 3
    assert int(
        (
            await db_session.execute(
                text(
                    "SELECT count(*) FROM inventory_ledger.inventory_transaction "
                    "WHERE tenant_id = :tenant AND import_batch_id = :batch"
                ),
                {"tenant": tenant, "batch": uuid.UUID(batch_id)},
            )
        ).scalar_one()
    ) == 1
    await _assert_c12(db_session, tenant)

    # Retry and re-validate never promote the batch or clobber the already-POSTED row.
    retry = await _retry_batch(ledger_client, world, batch_id, key="imp-invalid-retry-1")
    assert retry.status_code == 200, retry.text
    assert retry.json()["status"] == "PARTIAL" and retry.json()["posted_count"] == 0
    revalidated = await _validate(ledger_client, world, batch_id)
    assert revalidated.status_code == 200, revalidated.text
    assert revalidated.json()["status"] == "PARTIAL"
    assert revalidated.json()["posted_count"] == 1 and revalidated.json()["valid_count"] == 0
    assert revalidated.json()["invalid_count"] == 3
    rows_after = await _rows(ledger_client, world, batch_id)
    assert rows_after[1]["status"] == "POSTED"
    assert rows_after[1]["inventory_transaction_id"] == rows[1]["inventory_transaction_id"]
    for number in (2, 3, 4):
        assert rows_after[number]["status"] == "INVALID"
    assert (await _batch(ledger_client, world, batch_id))["status"] == "PARTIAL"
    assert await _on_hand(ledger_client, world, world["location_id"]) == Decimal("4")
    await _assert_c12(db_session, tenant)

    # Un-validated batch: post validates on the fly; invalid rows still block POSTED.
    created2 = await _create_import(
        ledger_client, world, import_type="ADJUSTMENT",
        rows=[_row(world, qty="2", unit_cost="2"), _row(world, qty="not-a-number")], key="imp-invalid-key-2",
    )
    assert created2.status_code == 201, created2.text
    batch2 = created2.json()["id"]
    posted2 = await _post_batch(ledger_client, world, batch2, key="imp-invalid-post-2")
    assert posted2.status_code == 200, posted2.text
    assert posted2.json()["status"] == "PARTIAL"
    assert posted2.json()["success_count"] == 1 and posted2.json()["error_count"] == 1
    rows2 = await _rows(ledger_client, world, batch2)
    assert rows2[1]["status"] == "POSTED" and rows2[2]["status"] == "INVALID"
    assert await _on_hand(ledger_client, world, world["location_id"]) == Decimal("6")
    await _assert_c12(db_session, tenant)


async def test_unsupported_import_types_are_rejected_and_legacy_batches_never_posted(
    ledger_client, world, db_session
) -> None:
    tenant = world["tenant_id"]
    row = _row(world, qty="1")
    for import_type in ("COUNT", "ITEM", "PRICE", "OPENING_SERIAL", "BOGUS"):
        response = await _create_import(
            ledger_client, world, import_type=import_type, rows=[row], key=f"imp-bad-{import_type}"
        )
        assert response.status_code == 422, (import_type, response.text)
        error = response.json()
        assert error["code"] == "VALIDATION_FAILED", error
        assert "not supported" in error["message"] or "not a supported import type" in error["message"], error
        assert import_type in error["message"] or import_type == "BOGUS", error
    count = (
        await db_session.execute(
            text(
                "SELECT count(*) FROM inventory_ledger.import_batch WHERE tenant_id = :tenant "
                "AND idempotency_key LIKE 'imp-bad-%'"
            ),
            {"tenant": tenant},
        )
    ).scalar_one()
    assert int(count) == 0  # nothing was created for a rejected type

    # Empty rows / missing Idempotency-Key are validation errors, not silent empty batches.
    empty = await _create_import(ledger_client, world, import_type="ADJUSTMENT", rows=[], key="imp-empty")
    assert empty.status_code == 422, empty.text
    no_key = await ledger_client.post(
        "/api/v1/imports",
        json={"import_type": "ADJUSTMENT", "rows": [row]},
        headers={**world["headers"], "X-Test-Omit-Idempotency-Key": "1"},
    )
    assert no_key.status_code == 400, no_key.text
    assert no_key.json()["code"] == "IDEMPOTENCY_KEY_REQUIRED"

    # Legacy batch of an unsupported type (created before the rejection): validate/post reject it and
    # never mark it POSTED.
    legacy_batch_id, legacy_row_id = uuid.uuid4(), uuid.uuid4()
    await db_session.execute(
        text(
            "INSERT INTO inventory_ledger.import_batch "
            "(id, tenant_id, import_type, status, row_count, success_count, error_count, idempotency_key) "
            "VALUES (:id, :tenant, 'COUNT', 'UPLOADED', 1, 0, 0, :key)"
        ),
        {"id": legacy_batch_id, "tenant": tenant, "key": f"legacy-count-{uuid.uuid4().hex[:8]}"},
    )
    await db_session.execute(
        text(
            "INSERT INTO inventory_ledger.import_batch_row "
            "(id, tenant_id, import_batch_id, row_number, raw_row, status) "
            "VALUES (:id, :tenant, :batch, 1, CAST(:raw AS jsonb), 'PENDING')"
        ),
        {"id": legacy_row_id, "tenant": tenant, "batch": legacy_batch_id, "raw": json.dumps(row)},
    )
    for action, kwargs in ((_validate, {}), (_post_batch, {}), (_retry_batch, {})):
        rejected = await action(ledger_client, world, str(legacy_batch_id), **kwargs)
        assert rejected.status_code == 422, (action.__name__, rejected.text)
        assert rejected.json()["code"] == "VALIDATION_FAILED"
        assert "COUNT" in rejected.json()["message"]
    legacy = await _batch(ledger_client, world, str(legacy_batch_id))
    assert legacy["status"] == "UPLOADED" and legacy["success_count"] == 0
    legacy_rows = await _rows(ledger_client, world, str(legacy_batch_id))
    assert legacy_rows[1]["status"] == "PENDING" and legacy_rows[1]["inventory_transaction_id"] is None
    txns = (
        await db_session.execute(
            text(
                "SELECT count(*) FROM inventory_ledger.inventory_transaction "
                "WHERE tenant_id = :tenant AND import_batch_id = :batch"
            ),
            {"tenant": tenant, "batch": legacy_batch_id},
        )
    ).scalar_one()
    assert int(txns) == 0


async def test_legacy_fake_posted_rows_are_reset_and_reposted_for_real(ledger_client, world, db_session) -> None:
    """R-01 repair: a legacy POSTED row with no transaction is reset and re-posted; no fake state remains."""
    tenant = world["tenant_id"]
    batch_id, row_id = uuid.uuid4(), uuid.uuid4()
    legacy_row = _row(world, qty="6", unit_cost="2")
    await db_session.execute(
        text(
            "INSERT INTO inventory_ledger.import_batch "
            "(id, tenant_id, import_type, status, row_count, success_count, error_count, idempotency_key) "
            "VALUES (:id, :tenant, 'OPENING_BALANCE', 'POSTED', 1, 1, 0, :key)"
        ),
        {"id": batch_id, "tenant": tenant, "key": f"legacy-fake-{uuid.uuid4().hex[:8]}"},
    )
    await db_session.execute(
        text(
            "INSERT INTO inventory_ledger.import_batch_row "
            "(id, tenant_id, import_batch_id, row_number, raw_row, status, inventory_transaction_id) "
            "VALUES (:id, :tenant, :batch, 1, CAST(:raw AS jsonb), 'POSTED', NULL)"
        ),
        {"id": row_id, "tenant": tenant, "batch": batch_id, "raw": json.dumps(legacy_row)},
    )
    # What the old writer left behind: an unlinked DRAFT adjustment (MANUAL, no batch/row identity).
    legacy_draft_id = uuid.uuid4()
    await db_session.execute(
        text(
            "INSERT INTO inventory_ledger.inventory_adjustment "
            "(id, tenant_id, document_number, status, transaction_date, memo, adjustment_source) "
            "VALUES (:id, :tenant, :number, 'DRAFT', DATE '2026-10-23', 'old import 1', 'MANUAL')"
        ),
        {"id": legacy_draft_id, "tenant": tenant, "number": f"OLD-IMP-{uuid.uuid4().hex[:8]}"},
    )

    posted = await _post_batch(ledger_client, world, str(batch_id), key="legacy-fake-repair")
    assert posted.status_code == 200, posted.text
    result = posted.json()
    assert result["reset_unlinked_rows"] == 1
    assert result["status"] == "POSTED"
    assert result["posted_count"] == 1 and result["failed_count"] == 0
    assert result["success_count"] == 1 and result["error_count"] == 0
    assert result.get("replayed") is False

    rows = await _rows(ledger_client, world, str(batch_id))
    row = rows[1]
    assert row["status"] == "POSTED"
    assert row["inventory_transaction_id"] is not None
    assert row["entity_id"] is not None and row["entity_id"] != str(legacy_draft_id)
    assert row["error_code"] is None
    batch = await _batch(ledger_client, world, str(batch_id))
    assert batch["status"] == "POSTED" and batch["success_count"] == 1 and batch["error_count"] == 0

    # A real transaction now exists and is linked to the batch + new IMPORT adjustment.
    txn = (
        await db_session.execute(
            text(
                "SELECT id, transaction_type, import_batch_id, source_doc_type, source_doc_id "
                "FROM inventory_ledger.inventory_transaction WHERE tenant_id = :tenant AND id = :id"
            ),
            {"tenant": tenant, "id": uuid.UUID(row["inventory_transaction_id"])},
        )
    ).mappings().one()
    assert txn["transaction_type"] == "T-07" and txn["import_batch_id"] == batch_id
    assert txn["source_doc_type"] == "INVENTORY_ADJUSTMENT" and str(txn["source_doc_id"]) == row["entity_id"]
    adjustment = (
        await db_session.execute(
            text(
                "SELECT status, adjustment_source, import_batch_id, import_batch_row_id, posted_transaction_id "
                "FROM inventory_ledger.inventory_adjustment WHERE tenant_id = :tenant AND id = :id"
            ),
            {"tenant": tenant, "id": uuid.UUID(row["entity_id"])},
        )
    ).mappings().one()
    assert adjustment["status"] == "POSTED" and adjustment["adjustment_source"] == "IMPORT"
    assert adjustment["import_batch_id"] == batch_id and adjustment["import_batch_row_id"] == row_id
    assert adjustment["posted_transaction_id"] == uuid.UUID(row["inventory_transaction_id"])
    # The legacy DRAFT was not auto-linked or deleted (ambiguous review queue); it stays DRAFT/MANUAL.
    draft = (
        await db_session.execute(
            text(
                "SELECT status, adjustment_source, import_batch_row_id FROM inventory_ledger.inventory_adjustment "
                "WHERE tenant_id = :tenant AND id = :id"
            ),
            {"tenant": tenant, "id": legacy_draft_id},
        )
    ).mappings().one()
    assert draft["status"] == "DRAFT" and draft["adjustment_source"] == "MANUAL"
    assert draft["import_batch_row_id"] is None
    # Only the new adjustment belongs to the batch; the stock moved exactly once.
    assert await _on_hand(ledger_client, world, world["location_id"]) == Decimal("6")
    assert int(
        (
            await db_session.execute(
                text(
                    "SELECT count(*) FROM inventory_ledger.inventory_adjustment "
                    "WHERE tenant_id = :tenant AND import_batch_id = :batch"
                ),
                {"tenant": tenant, "batch": batch_id},
            )
        ).scalar_one()
    ) == 1
    await _assert_c12(db_session, tenant)

    # Replaying the repaired batch is a no-op.
    replay = await _post_batch(ledger_client, world, str(batch_id), key="legacy-fake-replay")
    assert replay.status_code == 200 and replay.json()["replayed"] is True
    assert replay.json()["posted_count"] == 0
    assert await _on_hand(ledger_client, world, world["location_id"]) == Decimal("6")


async def test_validate_after_post_failure_keeps_failed_row_and_consistent_counts(
    ledger_client, world, db_session
) -> None:
    """N1: validate after a PARTIAL batch with a FAILED row must not flip it VALID.

    Re-validating a FAILED row used to produce PARTIAL with error_count=0 (contradicting
    ``error_count = INVALID + FAILED`` and the C-12 helper). FAILED rows stay FAILED until a retry
    actually posts them.
    """
    tenant = world["tenant_id"]
    empty_location = await _insert_location(db_session, tenant, code=f"IMP-N1-{uuid.uuid4().hex[:5]}")
    created = await _create_import(
        ledger_client, world, import_type="ADJUSTMENT",
        rows=[
            _row(world, qty="4", unit_cost="2"),
            _row(world, qty="-9", location_id=empty_location, unit_cost="2"),
        ],
    )
    assert created.status_code == 201, created.text
    batch_id = created.json()["id"]
    assert (await _validate(ledger_client, world, batch_id)).status_code == 200
    posted = await _post_batch(ledger_client, world, batch_id)
    assert posted.status_code == 200 and posted.json()["status"] == "PARTIAL", posted.text
    rows = await _rows(ledger_client, world, batch_id)
    assert rows[1]["status"] == "POSTED" and rows[2]["status"] == "FAILED"

    # Re-validate the PARTIAL batch: row 2 stays FAILED; counts remain consistent.
    revalidated = await _validate(ledger_client, world, batch_id)
    assert revalidated.status_code == 200, revalidated.text
    body = revalidated.json()
    assert body["status"] == "PARTIAL"
    assert body["posted_count"] == 1 and body["row_count"] == 2
    assert body["error_count"] == 1 and body["invalid_count"] == 0
    rows2 = await _rows(ledger_client, world, batch_id)
    assert rows2[2]["status"] == "FAILED"
    assert rows2[1]["inventory_transaction_id"] == rows[1]["inventory_transaction_id"]
    batch = await _batch(ledger_client, world, batch_id)
    assert batch["status"] == "PARTIAL" and batch["success_count"] == 1 and batch["error_count"] == 1
    await _assert_c12(db_session, tenant)

    # The normal retry path still posts the FAILED row once stock exists.
    await _stock(ledger_client, world, qty="10", location_id=empty_location, key="imp-n1-restock")
    retried = await _retry_batch(ledger_client, world, batch_id)
    assert retried.status_code == 200 and retried.json()["status"] == "POSTED", retried.text
    assert retried.json()["success_count"] == 2 and retried.json()["error_count"] == 0
    await _assert_c12(db_session, tenant)


async def test_replay_post_does_not_bump_version_or_emit_duplicate_event(
    ledger_client, world, db_session
) -> None:
    """N3: a pure replay POST is a no-op (same version, no second import.posted event)."""
    tenant = world["tenant_id"]
    created = await _create_import(ledger_client, world, import_type="ADJUSTMENT", rows=[_row(world, qty="2")])
    assert created.status_code == 201, created.text
    batch_id = created.json()["id"]
    first = await _post_batch(ledger_client, world, batch_id)
    assert first.status_code == 200 and first.json()["status"] == "POSTED", first.text

    def _events():
        return db_session.execute(
            text(
                "SELECT count(*) FROM platform.outbox_event WHERE tenant_id = :tenant "
                "AND aggregate_id = :batch AND event_type = 'import.posted'"
            ),
            {"tenant": tenant, "batch": uuid.UUID(batch_id)},
        )

    before = await _batch(ledger_client, world, batch_id)
    event_count_before = int((await _events()).scalar_one())
    assert event_count_before == 1

    replay = await _post_batch(ledger_client, world, batch_id)
    assert replay.status_code == 200, replay.text
    replay_body = replay.json()
    assert replay_body["status"] == "POSTED" and replay_body["replayed"] is True
    assert replay_body["posted_count"] == 0
    after = await _batch(ledger_client, world, batch_id)
    assert after["version"] == before["version"], (before["version"], after["version"])
    assert after["finished_at"] == before["finished_at"]
    assert int((await _events()).scalar_one()) == event_count_before
    await _assert_c12(db_session, tenant)


async def test_reset_requires_full_c12_link_chain_not_just_same_batch_transaction(
    ledger_client, world, db_session
) -> None:
    """N2: a POSTED row whose C-12 link chain is broken (no entity link) is reset and re-posted.

    The old reset predicate only asked "does a same-batch transaction exist?", so a row with a
    same-batch txn but no linked IMPORT adjustment survived as POSTED and C-12 failed. The reset now
    requires the full row -> T-07 -> POSTED IMPORT adjustment -> row chain.
    """
    tenant = world["tenant_id"]
    created = await _create_import(ledger_client, world, import_type="ADJUSTMENT", rows=[_row(world, qty="3")])
    assert created.status_code == 201, created.text
    batch_id = created.json()["id"]
    first = await _post_batch(ledger_client, world, batch_id)
    assert first.status_code == 200 and first.json()["status"] == "POSTED", first.text
    row = (await _rows(ledger_client, world, batch_id))[1]
    txn_before = row["inventory_transaction_id"]
    assert txn_before is not None and row["entity_id"] is not None

    # Break the row -> adjustment link (the txn still exists with the same batch id).
    await db_session.execute(
        text("UPDATE inventory_ledger.import_batch_row SET entity_type = NULL, entity_id = NULL WHERE id = :id"),
        {"id": uuid.UUID(row["id"])},
    )
    repaired = await _post_batch(ledger_client, world, batch_id)
    assert repaired.status_code == 200, repaired.text
    body = repaired.json()
    assert body["status"] == "POSTED"
    assert body["reset_unlinked_rows"] == 1
    assert body["replayed"] is False
    fixed = (await _rows(ledger_client, world, batch_id))[1]
    assert fixed["status"] == "POSTED"
    assert fixed["entity_type"] == "INVENTORY_ADJUSTMENT" and fixed["entity_id"] is not None
    assert fixed["inventory_transaction_id"] == txn_before  # resumed the row's real transaction
    await _assert_c12(db_session, tenant)
