"""Phase 3 counts acceptance tests (D-05/D-12/D-15) on a disposable Postgres.

Covers: snapshot UoM/qty_class, IN_TRANSIT exclusion, one signed T-20 for owned variance,
zero-variance POSTED + NULL txn, approval zero/negative guard without partial state, reject/recalc/
recount, CYCLE plan scope fidelity, consigned counts posting T-23 (never T-20), and no public cancel.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import select, text

from app.api.routers.counts import ROUTE_SCOPES
from app.core.models import platform as p
from app.modules.consigned.service import ConsignedService
from app.modules.counts.service import CountsService
from app.tests.integration.counts.conftest import (
    APPROVER_APP_USER_ID,
    ITEM_A,
    ITEM_B,
    LOCATION_ID,
    OTHER_LOCATION_ID,
    OTHER_STATUS_ID,
    STATUS_ID,
    TENANT_ID,
    _seed_location_status,
    idem,
    seed_balance,
)

pytestmark = pytest.mark.integration


# --------------------------------------------------------------------------- helpers -----------
async def _create_count(
    client: Any,
    *,
    item_ids: list[str] | None = None,
    count_type: str = "MANUAL",
    approval_required: bool = False,
    count_date: str = "2026-10-23",
    scope: dict[str, Any] | None = None,
) -> dict[str, Any]:
    response = await client.post(
        "/api/v1/inventory-counts",
        json={
            "count_type": count_type,
            "count_date": count_date,
            "approval_required": approval_required,
            "scope": scope if scope is not None else {"items": item_ids or [str(ITEM_A)]},
        },
        headers=idem(),
    )
    assert response.status_code == 201, response.text
    return response.json()


async def _start(client: Any, count_id: str) -> dict[str, Any]:
    response = await client.post(f"/api/v1/inventory-counts/{count_id}/start", headers=idem())
    assert response.status_code == 200, response.text
    return response.json()


async def _lines(client: Any, count_id: str) -> list[dict[str, Any]]:
    response = await client.get(f"/api/v1/inventory-counts/{count_id}/lines", params={"limit": 500})
    assert response.status_code == 200, response.text
    return response.json()["items"]


async def _capture(client: Any, count_id: str, lines: list[dict[str, Any]]) -> dict[str, Any]:
    response = await client.post(
        f"/api/v1/inventory-counts/{count_id}/lines",
        json={"client_batch_id": uuid4().hex, "lines": lines},
        headers=idem(),
    )
    assert response.status_code == 200, response.text
    return response.json()


async def _submit(client: Any, count_id: str) -> dict[str, Any]:
    response = await client.post(f"/api/v1/inventory-counts/{count_id}/submit", headers=idem())
    assert response.status_code == 200, response.text
    return response.json()


async def _approve(client: Any, count_id: str, **body: Any) -> Any:
    return await client.post(
        f"/api/v1/inventory-counts/{count_id}/approve", json=body or None, headers=idem()
    )


async def _count_txn_links(db_session: Any, count_id: str) -> list[dict[str, Any]]:
    """Provenance edges from the count to its posted transaction(s), incl. D-09 LEDGER_SOURCE."""
    rows = await db_session.execute(
        text(
            "SELECT link_type, from_type, from_id, to_type, to_id, qty, amount_base "
            "FROM platform.document_link WHERE tenant_id = :t AND from_type = 'INVENTORY_COUNT' "
            "AND from_id = :c AND to_type = 'INVENTORY_TRANSACTION' ORDER BY link_type, to_id"
        ),
        {"t": TENANT_ID, "c": count_id},
    )
    return [dict(row._mapping) for row in rows.all()]


async def _transactions(db_session: Any, count_id: str) -> list[dict[str, Any]]:
    rows = await db_session.execute(
        text(
            "SELECT id, transaction_type, ledger_sequence, total_qty_base, total_value_base "
            "FROM inventory_ledger.inventory_transaction "
            "WHERE tenant_id = :t AND source_doc_type = 'INVENTORY_COUNT' AND source_doc_id = :c "
            "ORDER BY ledger_sequence"
        ),
        {"t": TENANT_ID, "c": count_id},
    )
    return [dict(row) for row in rows.mappings().all()]


async def _txn_lines(db_session: Any, txn_id: Any) -> list[dict[str, Any]]:
    rows = await db_session.execute(
        text(
            "SELECT item_id, ownership, qty_class, qty_base, movement_type, inventory_status_id, uom_id "
            "FROM inventory_ledger.inventory_transaction_line "
            "WHERE tenant_id = :t AND inventory_transaction_id = :x ORDER BY line_number"
        ),
        {"t": TENANT_ID, "x": txn_id},
    )
    return [dict(row) for row in rows.mappings().all()]


async def _balance(db_session: Any, item_id: Any, ownership: str = "OWNED") -> Decimal | None:
    row = (
        await db_session.execute(
            text(
                "SELECT qty_on_hand FROM inventory_ledger.inventory_balance "
                "WHERE tenant_id = :t AND item_id = :i AND ownership = :o AND qty_class = 'ON_HAND'"
            ),
            {"t": TENANT_ID, "i": item_id, "o": ownership},
        )
    ).mappings().first()
    return Decimal(str(row["qty_on_hand"])) if row is not None else None


async def _snapshots(db_session: Any, count_id: str) -> list[dict[str, Any]]:
    rows = await db_session.execute(
        text(
            "SELECT id, item_id, ownership, uom_id, qty_class, snapshot_qty, snapshot_at, recalculated_from_id "
            "FROM counts.inventory_count_snapshot "
            "WHERE tenant_id = :t AND inventory_count_id = :c ORDER BY snapshot_at, item_id"
        ),
        {"t": TENANT_ID, "c": count_id},
    )
    return [dict(row) for row in rows.mappings().all()]


async def _line_rows(db_session: Any, count_id: str) -> list[dict[str, Any]]:
    rows = await db_session.execute(
        text(
            "SELECT id, ownership, snapshot_qty, counted_qty, uom_id FROM counts.inventory_count_line "
            "WHERE tenant_id = :t AND inventory_count_id = :c ORDER BY line_number"
        ),
        {"t": TENANT_ID, "c": count_id},
    )
    return [dict(row) for row in rows.mappings().all()]


async def _count_event_payload(db_session: Any, count_id: str) -> dict[str, Any]:
    row = (
        await db_session.execute(
            select(p.outbox_event.c.payload)
            .where(
                p.outbox_event.c.tenant_id == TENANT_ID,
                p.outbox_event.c.event_type == "count.variance_posted",
                p.outbox_event.c.aggregate_id == count_id,
            )
            .order_by(p.outbox_event.c.occurred_at.desc())
        )
    ).scalars().first()
    assert row is not None
    return dict(dict(row).get("data") or {})


# --------------------------------------------------------------------------- snapshot ---------
async def test_snapshot_uom_qty_class_and_in_transit_excluded(client: Any, db_session: Any) -> None:
    """M-17: only ON_HAND balances are counted; new snapshots carry UoM + qty_class ON_HAND."""
    await seed_balance(
        db_session, tenant_id=TENANT_ID, item_id=ITEM_A, location_id=LOCATION_ID, status_id=STATUS_ID,
        qty="4", value="16", qty_class="IN_TRANSIT",
    )
    await db_session.flush()
    uom_id = (
        await db_session.execute(
            text("SELECT base_uom_id FROM item_master.item WHERE tenant_id = :t AND id = :i"),
            {"t": TENANT_ID, "i": ITEM_A},
        )
    ).scalar_one()

    count = await _create_count(client)
    started = await _start(client, count["count_id"])
    assert started["line_count"] == 1
    lines = await _lines(client, count["count_id"])
    assert len(lines) == 1
    line = lines[0]
    assert Decimal(str(line["snapshot_qty"])) == Decimal("10")
    assert str(line["uom_id"]) == str(uom_id)
    assert line["ownership"] == "OWNED"

    snapshots = await _snapshots(db_session, count["count_id"])
    assert len(snapshots) == 1
    assert str(snapshots[0]["uom_id"]) == str(uom_id)
    assert snapshots[0]["qty_class"] == "ON_HAND"
    assert Decimal(str(snapshots[0]["snapshot_qty"])) == Decimal("10")

    await _capture(client, count["count_id"], [{"line_id": line["id"], "counted_qty": "7"}])
    await _submit(client, count["count_id"])
    approved = await _approve(client, count["count_id"])
    assert approved.status_code == 200, approved.text
    assert await _balance(db_session, ITEM_A) == Decimal("7")
    in_transit = (
        await db_session.execute(
            text(
                "SELECT qty_on_hand FROM inventory_ledger.inventory_balance "
                "WHERE tenant_id = :t AND item_id = :i AND qty_class = 'IN_TRANSIT'"
            ),
            {"t": TENANT_ID, "i": ITEM_A},
        )
    ).scalar_one()
    assert Decimal(str(in_transit)) == Decimal("4")
    transit_lines = [
        row for row in await _txn_lines(db_session, (await _transactions(db_session, count["count_id"]))[0]["id"])
        if row["qty_class"] != "ON_HAND"
    ]
    assert transit_lines == []


# --------------------------------------------------------------------------- owned T-20 --------
async def test_owned_signed_variance_posts_one_t20(client: Any, db_session: Any) -> None:
    count = await _create_count(client, item_ids=[str(ITEM_A), str(ITEM_B)])
    await _start(client, count["count_id"])
    lines = {line["item_id"]: line for line in await _lines(client, count["count_id"])}
    assert set(lines) == {str(ITEM_A), str(ITEM_B)}
    await _capture(
        client,
        count["count_id"],
        [
            {"line_id": lines[str(ITEM_A)]["id"], "counted_qty": "7"},
            {"line_id": lines[str(ITEM_B)]["id"], "counted_qty": "8"},
        ],
    )
    await _submit(client, count["count_id"])
    approved = await _approve(client, count["count_id"])
    assert approved.status_code == 200, approved.text
    body = approved.json()
    assert body["status"] == "POSTED"

    txns = await _transactions(db_session, count["count_id"])
    assert len(txns) == 1 and txns[0]["transaction_type"] == "T-20"
    assert str(body["posted_transaction_id"]) == str(txns[0]["id"])
    txn_lines = await _txn_lines(db_session, txns[0]["id"])
    assert len(txn_lines) == 2
    assert {Decimal(str(row["qty_base"])) for row in txn_lines} == {Decimal("-3"), Decimal("3")}
    assert all(
        row["movement_type"] == "COUNT_VARIANCE"
        and row["ownership"] == "OWNED"
        and row["qty_class"] == "ON_HAND"
        for row in txn_lines
    )
    assert await _balance(db_session, ITEM_A) == Decimal("7")
    assert await _balance(db_session, ITEM_B) == Decimal("8")

    detail = (await client.get(f"/api/v1/inventory-counts/{count['count_id']}")).json()
    assert detail["status"] == "POSTED"
    assert detail["posted_transaction_id"] == body["posted_transaction_id"]
    link_rows = await _count_txn_links(db_session, count["count_id"])
    # Existing count-domain link + the D-09 ledger provenance edge (same count -> same T-20).
    assert {row["link_type"] for row in link_rows} == {"INVENTORY_COUNT_VARIANCE", "LEDGER_SOURCE"}
    source_links = [row for row in link_rows if row["link_type"] == "LEDGER_SOURCE"]
    assert len(source_links) == 1 and str(source_links[0]["to_id"]) == str(txns[0]["id"])
    assert source_links[0]["from_type"] == "INVENTORY_COUNT" and source_links[0]["to_type"] == "INVENTORY_TRANSACTION"
    assert Decimal(str(source_links[0]["qty"])) == abs(Decimal(str(txns[0]["total_qty_base"])))
    assert Decimal(str(source_links[0]["amount_base"])) == abs(Decimal(str(txns[0]["total_value_base"])))


async def test_zero_variance_count_finishes_posted_with_null_txn(client: Any, db_session: Any) -> None:
    count = await _create_count(client)
    await _start(client, count["count_id"])
    line = (await _lines(client, count["count_id"]))[0]
    await _capture(client, count["count_id"], [{"line_id": line["id"], "counted_qty": "10"}])
    await _submit(client, count["count_id"])
    approved = await _approve(client, count["count_id"])
    assert approved.status_code == 200, approved.text
    body = approved.json()
    assert body["status"] == "POSTED"
    assert body["posted_transaction_id"] is None
    assert await _transactions(db_session, count["count_id"]) == []

    detail = (await client.get(f"/api/v1/inventory-counts/{count['count_id']}")).json()
    assert detail["status"] == "POSTED" and detail["posted_transaction_id"] is None
    payload = await _count_event_payload(db_session, count["count_id"])
    assert payload["inventory_transaction_id"] is None and payload["zero_variance"] is True
    assert await _balance(db_session, ITEM_A) == Decimal("10")


async def test_zero_position_zero_variance_count_finishes_posted_with_null_txn(
    client: Any, db_session: Any
) -> None:
    """Review 11 M2 regression: snapshot 0 / counted 0 on a depleted position is zero variance, not a guard hit."""
    await db_session.execute(
        text(
            "UPDATE inventory_ledger.inventory_balance SET qty_on_hand = 0 "
            "WHERE tenant_id = :t AND item_id = :i AND ownership = 'OWNED' AND qty_class = 'ON_HAND'"
        ),
        {"t": TENANT_ID, "i": ITEM_A},
    )
    await db_session.flush()
    count = await _create_count(client)
    started = await _start(client, count["count_id"])
    assert started["line_count"] == 1  # a zero-qty balance row is still in manual count scope
    line = (await _lines(client, count["count_id"]))[0]
    assert Decimal(str(line["snapshot_qty"])) == Decimal("0")
    await _capture(client, count["count_id"], [{"line_id": line["id"], "counted_qty": "0"}])
    await _submit(client, count["count_id"])
    approved = await _approve(client, count["count_id"])
    assert approved.status_code == 200, approved.text
    body = approved.json()
    assert body["status"] == "POSTED"
    assert body["posted_transaction_id"] is None
    assert await _transactions(db_session, count["count_id"]) == []
    assert await _balance(db_session, ITEM_A) == Decimal("0")
    detail = (await client.get(f"/api/v1/inventory-counts/{count['count_id']}")).json()
    assert detail["status"] == "POSTED" and detail["posted_transaction_id"] is None
    payload = await _count_event_payload(db_session, count["count_id"])
    assert payload["zero_variance"] is True and payload["inventory_transaction_id"] is None


async def test_zero_position_zero_variance_allowed_on_separate_post_path(
    client: Any, db_session: Any
) -> None:
    """The /post guard must also skip zero-variance lines (review 11 M2: both call sites)."""
    await db_session.execute(
        p.metadata.tables["platform.tenant_setting"].insert().values(
            id=uuid4(), tenant_id=TENANT_ID, namespace="inventory", key="counts.post_on_approve",
            value=False, value_type="boolean", is_default=True, version=1,
        )
    )
    await db_session.execute(
        text(
            "UPDATE inventory_ledger.inventory_balance SET qty_on_hand = 0 "
            "WHERE tenant_id = :t AND item_id = :i AND ownership = 'OWNED' AND qty_class = 'ON_HAND'"
        ),
        {"t": TENANT_ID, "i": ITEM_A},
    )
    await db_session.flush()
    count = await _create_count(client)
    await _start(client, count["count_id"])
    line = (await _lines(client, count["count_id"]))[0]
    assert Decimal(str(line["snapshot_qty"])) == Decimal("0")
    await _capture(client, count["count_id"], [{"line_id": line["id"], "counted_qty": "0"}])
    await _submit(client, count["count_id"])
    approved = await _approve(client, count["count_id"])
    assert approved.status_code == 200, approved.text
    assert approved.json()["status"] == "APPROVED"
    assert approved.json()["auto_posted"] is False
    posted = await client.post(f"/api/v1/inventory-counts/{count['count_id']}/post", headers=idem())
    assert posted.status_code == 200, posted.text
    assert posted.json()["status"] == "POSTED"
    assert posted.json()["posted_transaction_id"] is None
    assert await _transactions(db_session, count["count_id"]) == []
    assert await _balance(db_session, ITEM_A) == Decimal("0")


async def test_multiple_zero_variance_counts_can_both_post_with_null_txn(client: Any, db_session: Any) -> None:
    """0031 partial unique index: many POSTED counts with NULL posted_transaction_id per tenant."""
    count_ids: list[str] = []
    for _ in range(2):
        count = await _create_count(client)
        await _start(client, count["count_id"])
        line = (await _lines(client, count["count_id"]))[0]
        await _capture(client, count["count_id"], [{"line_id": line["id"], "counted_qty": "10"}])
        await _submit(client, count["count_id"])
        count_ids.append(count["count_id"])
    for count_id in count_ids:
        approved = await _approve(client, count_id)
        assert approved.status_code == 200, approved.text
        assert approved.json()["status"] == "POSTED"
        assert approved.json()["posted_transaction_id"] is None
    for count_id in count_ids:
        detail = (await client.get(f"/api/v1/inventory-counts/{count_id}")).json()
        assert detail["status"] == "POSTED" and detail["posted_transaction_id"] is None


# --------------------------------------------------------------------------- approval guard ---
async def test_approval_blocks_zero_result_without_partial_state(client: Any, db_session: Any) -> None:
    count = await _create_count(client, approval_required=True)
    await _start(client, count["count_id"])
    line = (await _lines(client, count["count_id"]))[0]
    await _capture(client, count["count_id"], [{"line_id": line["id"], "counted_qty": "0"}])
    submitted = await _submit(client, count["count_id"])
    request_id = submitted["approval_request_id"]
    assert request_id is not None

    approved = await _approve(
        client, count["count_id"], approved_by=str(APPROVER_APP_USER_ID), comment="try approve zero"
    )
    assert approved.status_code == 409, approved.text
    body = approved.json()
    assert body["code"] == "COUNT_RESULT_NOT_POSITIVE"
    assert "zero or negative" in body["message"]
    positions = body["details"][0]["positions"]
    assert positions[0]["resulting_on_hand"] == "0.000000000000"
    assert positions[0]["current_on_hand"] == "10.000000000000"

    # No partial state: approval request stays PENDING, count stays PENDING_REVIEW, no txn, stock intact.
    request_status = (
        await db_session.execute(
            select(p.approval_request.c.status).where(p.approval_request.c.id == str(request_id))
        )
    ).scalar_one()
    assert request_status == "PENDING"
    detail = (await client.get(f"/api/v1/inventory-counts/{count['count_id']}")).json()
    assert detail["status"] == "PENDING_REVIEW"
    assert detail["posted_transaction_id"] is None
    assert await _transactions(db_session, count["count_id"]) == []
    assert await _balance(db_session, ITEM_A) == Decimal("10")


async def test_approval_blocks_negative_result_when_balance_moved_after_snapshot(
    client: Any, db_session: Any
) -> None:
    count = await _create_count(client)
    await _start(client, count["count_id"])  # snapshot 10
    line = (await _lines(client, count["count_id"]))[0]
    await _capture(client, count["count_id"], [{"line_id": line["id"], "counted_qty": "5"}])
    # A movement after Start means the snapshot is stale: current 2 + variance (5-10) = -3.
    await db_session.execute(
        text(
            "UPDATE inventory_ledger.inventory_balance SET qty_on_hand = 2 "
            "WHERE tenant_id = :t AND item_id = :i AND ownership = 'OWNED' AND qty_class = 'ON_HAND'"
        ),
        {"t": TENANT_ID, "i": ITEM_A},
    )
    await db_session.flush()
    await _submit(client, count["count_id"])

    approved = await _approve(client, count["count_id"])
    assert approved.status_code == 409, approved.text
    body = approved.json()
    assert body["code"] == "COUNT_RESULT_NOT_POSITIVE"
    position = body["details"][0]["positions"][0]
    assert position["current_on_hand"] == "2.000000000000"
    assert position["variance_qty"] == "-5.000000000000"
    assert position["resulting_on_hand"] == "-3.000000000000"
    assert await _transactions(db_session, count["count_id"]) == []
    assert await _balance(db_session, ITEM_A) == Decimal("2")
    detail = (await client.get(f"/api/v1/inventory-counts/{count['count_id']}")).json()
    assert detail["status"] == "PENDING_REVIEW" and detail["posted_transaction_id"] is None


async def test_nonzero_negative_result_still_blocked_on_zero_onhand(client: Any, db_session: Any) -> None:
    """Review 11 M2 counterpart: skipping zero-variance lines must not allow a real negative result."""
    count = await _create_count(client)
    await _start(client, count["count_id"])  # snapshot 10
    line = (await _lines(client, count["count_id"]))[0]
    await _capture(client, count["count_id"], [{"line_id": line["id"], "counted_qty": "3"}])  # variance -7
    await db_session.execute(
        text(
            "UPDATE inventory_ledger.inventory_balance SET qty_on_hand = 0 "
            "WHERE tenant_id = :t AND item_id = :i AND ownership = 'OWNED' AND qty_class = 'ON_HAND'"
        ),
        {"t": TENANT_ID, "i": ITEM_A},
    )
    await db_session.flush()
    await _submit(client, count["count_id"])
    approved = await _approve(client, count["count_id"])
    assert approved.status_code == 409, approved.text
    body = approved.json()
    assert body["code"] == "COUNT_RESULT_NOT_POSITIVE"
    position = body["details"][0]["positions"][0]
    assert position["current_on_hand"] == "0.000000000000"
    assert position["variance_qty"] == "-7.000000000000"
    assert position["resulting_on_hand"] == "-7.000000000000"
    assert await _transactions(db_session, count["count_id"]) == []
    assert await _balance(db_session, ITEM_A) == Decimal("0")
    detail = (await client.get(f"/api/v1/inventory-counts/{count['count_id']}")).json()
    assert detail["status"] == "PENDING_REVIEW" and detail["posted_transaction_id"] is None


# --------------------------------------------------------------------------- reject/recount ----
async def test_reject_recalculates_snapshot_then_recount_and_approve(client: Any, db_session: Any) -> None:
    count = await _create_count(client)
    await _start(client, count["count_id"])  # snapshot 10
    line = (await _lines(client, count["count_id"]))[0]
    await _capture(client, count["count_id"], [{"line_id": line["id"], "counted_qty": "7"}])
    # Stock moved after Start: the recalculation on reject must refresh to the current 9.
    await db_session.execute(
        text(
            "UPDATE inventory_ledger.inventory_balance SET qty_on_hand = 9 "
            "WHERE tenant_id = :t AND item_id = :i AND ownership = 'OWNED' AND qty_class = 'ON_HAND'"
        ),
        {"t": TENANT_ID, "i": ITEM_A},
    )
    await db_session.flush()
    await _submit(client, count["count_id"])

    rejected = await client.post(
        f"/api/v1/inventory-counts/{count['count_id']}/reject",
        json={"reason": "recount required", "recalc_snapshot": True},
        headers=idem(),
    )
    assert rejected.status_code == 200, rejected.text
    assert rejected.json()["status"] == "REJECTED"
    assert rejected.json()["snapshot_revision"] == 2

    snapshots = await _snapshots(db_session, count["count_id"])
    assert len(snapshots) == 2
    assert {row["qty_class"] for row in snapshots} == {"ON_HAND"}
    assert all(row["uom_id"] is not None for row in snapshots)
    old = next(row for row in snapshots if row["recalculated_from_id"] is None)
    new = next(row for row in snapshots if row["recalculated_from_id"] is not None)
    assert str(new["recalculated_from_id"]) == str(old["id"])
    assert Decimal(str(old["snapshot_qty"])) == Decimal("10")
    assert Decimal(str(new["snapshot_qty"])) == Decimal("9")
    lines_after_reject = await _line_rows(db_session, count["count_id"])
    assert Decimal(str(lines_after_reject[0]["snapshot_qty"])) == Decimal("9")

    recounted = await client.post(
        f"/api/v1/inventory-counts/{count['count_id']}/recount",
        json={"lines": [{"line_id": line["id"], "counted_qty": "8"}]},
        headers=idem(),
    )
    assert recounted.status_code == 200, recounted.text
    assert recounted.json()["recounts"][0]["attempt"] == 1
    detail = (await client.get(f"/api/v1/inventory-counts/{count['count_id']}")).json()
    assert detail["status"] == "COUNTING"

    await _submit(client, count["count_id"])
    approved = await _approve(client, count["count_id"])
    assert approved.status_code == 200, approved.text
    assert approved.json()["status"] == "POSTED"
    txns = await _transactions(db_session, count["count_id"])
    assert len(txns) == 1 and txns[0]["transaction_type"] == "T-20"
    txn_lines = await _txn_lines(db_session, txns[0]["id"])
    assert len(txn_lines) == 1
    assert Decimal(str(txn_lines[0]["qty_base"])) == Decimal("-1")  # counted 8 - recalculated snapshot 9
    assert await _balance(db_session, ITEM_A) == Decimal("8")


async def test_reject_without_recalc_keeps_snapshot_and_allows_recount(client: Any, db_session: Any) -> None:
    count = await _create_count(client)
    await _start(client, count["count_id"])  # snapshot 10
    line = (await _lines(client, count["count_id"]))[0]
    await _capture(client, count["count_id"], [{"line_id": line["id"], "counted_qty": "7"}])
    await _submit(client, count["count_id"])
    rejected = await client.post(
        f"/api/v1/inventory-counts/{count['count_id']}/reject",
        json={"reason": "recount", "recalc_snapshot": False},
        headers=idem(),
    )
    assert rejected.status_code == 200, rejected.text
    assert rejected.json()["status"] == "REJECTED"
    assert len(await _snapshots(db_session, count["count_id"])) == 1
    recounted = await client.post(
        f"/api/v1/inventory-counts/{count['count_id']}/recount",
        json={"lines": [{"line_id": line["id"], "counted_qty": "8"}]},
        headers=idem(),
    )
    assert recounted.status_code == 200, recounted.text
    await _submit(client, count["count_id"])
    approved = await _approve(client, count["count_id"])
    assert approved.status_code == 200, approved.text
    assert approved.json()["status"] == "POSTED"
    txns = await _transactions(db_session, count["count_id"])
    assert len(txns) == 1 and txns[0]["transaction_type"] == "T-20"
    txn_lines = await _txn_lines(db_session, txns[0]["id"])
    assert Decimal(str(txn_lines[0]["qty_base"])) == Decimal("-2")  # counted 8 - original snapshot 10
    assert await _balance(db_session, ITEM_A) == Decimal("8")


async def test_submit_rejects_line_snapshot_drift(client: Any, db_session: Any) -> None:
    """DM-CNT-01 is enforced: a line whose snapshot differs from the latest revision cannot submit."""
    count = await _create_count(client)
    await _start(client, count["count_id"])  # snapshot 10
    line = (await _lines(client, count["count_id"]))[0]
    await _capture(client, count["count_id"], [{"line_id": line["id"], "counted_qty": "7"}])
    await db_session.execute(
        text(
            "UPDATE counts.inventory_count_line SET snapshot_qty = 9 "
            "WHERE tenant_id = :t AND id = :l"
        ),
        {"t": TENANT_ID, "l": line["id"]},
    )
    await db_session.flush()
    submitted = await client.post(f"/api/v1/inventory-counts/{count['count_id']}/submit", headers=idem())
    assert submitted.status_code == 422, submitted.text
    assert submitted.json()["code"] == "VALIDATION_FAILED"
    assert "snapshot" in submitted.json()["message"]
    detail = (await client.get(f"/api/v1/inventory-counts/{count['count_id']}")).json()
    assert detail["status"] == "COUNTING"


# --------------------------------------------------------------------------- consigned T-23 ----
async def test_mixed_owned_and_consigned_count_posts_t20_and_t23(client: Any, db_session: Any) -> None:
    await seed_balance(
        db_session, tenant_id=TENANT_ID, item_id=ITEM_A, location_id=LOCATION_ID, status_id=STATUS_ID,
        qty="2", value="8", ownership="CONSIGNED",
    )
    await db_session.flush()
    count = await _create_count(client)
    await _start(client, count["count_id"])
    lines = await _lines(client, count["count_id"])
    assert len(lines) == 2
    by_owner = {line["ownership"]: line for line in lines}
    assert set(by_owner) == {"OWNED", "CONSIGNED"}
    assert Decimal(str(by_owner["OWNED"]["snapshot_qty"])) == Decimal("10")
    assert Decimal(str(by_owner["CONSIGNED"]["snapshot_qty"])) == Decimal("2")
    assert by_owner["OWNED"]["id"] != by_owner["CONSIGNED"]["id"]
    await _capture(
        client,
        count["count_id"],
        [
            {"line_id": by_owner["OWNED"]["id"], "counted_qty": "7"},
            {"line_id": by_owner["CONSIGNED"]["id"], "counted_qty": "1"},
        ],
    )
    await _submit(client, count["count_id"])
    approved = await _approve(client, count["count_id"])
    assert approved.status_code == 200, approved.text
    body = approved.json()
    assert body["status"] == "POSTED"

    txns = await _transactions(db_session, count["count_id"])
    by_type = {row["transaction_type"]: row for row in txns}
    assert set(by_type) == {"T-20", "T-23"}
    # Owned T-20 is the primary posted link for a mixed count; the T-23 is linked additionally.
    assert str(body["posted_transaction_id"]) == str(by_type["T-20"]["id"])

    t20_lines = await _txn_lines(db_session, by_type["T-20"]["id"])
    t23_lines = await _txn_lines(db_session, by_type["T-23"]["id"])
    assert len(t20_lines) == 1
    assert t20_lines[0]["ownership"] == "OWNED"
    assert t20_lines[0]["movement_type"] == "COUNT_VARIANCE"
    assert t20_lines[0]["qty_class"] == "ON_HAND"
    assert Decimal(str(t20_lines[0]["qty_base"])) == Decimal("-3")
    assert len(t23_lines) == 1
    assert t23_lines[0]["ownership"] == "CONSIGNED"
    assert t23_lines[0]["movement_type"] == "CONSIGNED_ADJUST"
    assert t23_lines[0]["qty_class"] == "ON_HAND"
    assert Decimal(str(t23_lines[0]["qty_base"])) == Decimal("-1")
    assert str(t23_lines[0]["inventory_status_id"]) == str(STATUS_ID)

    assert await _balance(db_session, ITEM_A, "OWNED") == Decimal("7")
    assert await _balance(db_session, ITEM_A, "CONSIGNED") == Decimal("1")
    consigned_view = await ConsignedService(db_session, TENANT_ID).balances(item_id=str(ITEM_A))
    assert sum(Decimal(str(row["qty_on_hand"])) for row in consigned_view["consigned"]) == Decimal("1")
    assert sum(Decimal(str(row["qty_on_hand"])) for row in consigned_view["owned"]) == Decimal("7")

    link_rows = await _count_txn_links(db_session, count["count_id"])
    assert {row["link_type"] for row in link_rows} == {
        "INVENTORY_COUNT_VARIANCE", "INVENTORY_COUNT_CONSIGNED_ADJUSTMENT", "LEDGER_SOURCE",
    }
    source_targets = {
        str(row["to_id"]) for row in link_rows if row["link_type"] == "LEDGER_SOURCE"
    }
    assert source_targets == {str(by_type["T-20"]["id"]), str(by_type["T-23"]["id"])}
    for row in link_rows:
        if row["link_type"] == "LEDGER_SOURCE":
            txn = by_type["T-20"] if str(row["to_id"]) == str(by_type["T-20"]["id"]) else by_type["T-23"]
            assert Decimal(str(row["qty"])) == abs(Decimal(str(txn["total_qty_base"])))
            assert Decimal(str(row["amount_base"])) == abs(Decimal(str(txn["total_value_base"])))

    payload = await _count_event_payload(db_session, count["count_id"])
    assert set(payload["posting_types"]) == {"T-20", "T-23"}
    assert str(payload["consigned_inventory_transaction_id"]) == str(by_type["T-23"]["id"])
    assert payload["inventory_transaction_id"] == str(by_type["T-20"]["id"])

    detail = (
        await client.get(f"/api/v1/inventory-counts/{count['count_id']}", params={"include_lines": True})
    ).json()
    assert detail["status"] == "POSTED"
    assert detail["posted_transaction_id"] == body["posted_transaction_id"]
    assert {line["ownership"] for line in detail["lines"]} == {"OWNED", "CONSIGNED"}
    assert all(line["uom_id"] for line in detail["lines"])


async def test_consigned_only_variance_posts_single_t23_and_links_count(client: Any, db_session: Any) -> None:
    await seed_balance(
        db_session, tenant_id=TENANT_ID, item_id=ITEM_A, location_id=LOCATION_ID, status_id=STATUS_ID,
        qty="2", value="8", ownership="CONSIGNED",
    )
    await db_session.flush()
    count = await _create_count(client)
    await _start(client, count["count_id"])
    by_owner = {line["ownership"]: line for line in await _lines(client, count["count_id"])}
    await _capture(
        client,
        count["count_id"],
        [
            {"line_id": by_owner["OWNED"]["id"], "counted_qty": "10"},  # zero variance: no T-20
            {"line_id": by_owner["CONSIGNED"]["id"], "counted_qty": "1"},
        ],
    )
    await _submit(client, count["count_id"])
    approved = await _approve(client, count["count_id"])
    assert approved.status_code == 200, approved.text
    body = approved.json()
    assert body["status"] == "POSTED"

    txns = await _transactions(db_session, count["count_id"])
    assert len(txns) == 1 and txns[0]["transaction_type"] == "T-23"
    assert str(body["posted_transaction_id"]) == str(txns[0]["id"])
    txn_lines = await _txn_lines(db_session, txns[0]["id"])
    assert len(txn_lines) == 1
    assert txn_lines[0]["ownership"] == "CONSIGNED"
    assert txn_lines[0]["movement_type"] == "CONSIGNED_ADJUST"
    assert txn_lines[0]["qty_class"] == "ON_HAND"
    assert Decimal(str(txn_lines[0]["qty_base"])) == Decimal("-1")
    assert await _balance(db_session, ITEM_A, "OWNED") == Decimal("10")
    assert await _balance(db_session, ITEM_A, "CONSIGNED") == Decimal("1")

    detail = (await client.get(f"/api/v1/inventory-counts/{count['count_id']}")).json()
    assert detail["status"] == "POSTED"
    assert str(detail["posted_transaction_id"]) == str(txns[0]["id"])
    link_rows = await _count_txn_links(db_session, count["count_id"])
    assert {row["link_type"] for row in link_rows} == {"INVENTORY_COUNT_CONSIGNED_ADJUSTMENT", "LEDGER_SOURCE"}
    source_link = next(row for row in link_rows if row["link_type"] == "LEDGER_SOURCE")
    assert str(source_link["to_id"]) == str(txns[0]["id"])
    # The edge carries the absolute T-23 header totals: single -1 qty line => qty 1; this consigned
    # adjustment is quantity-only at the ledger header (total_value_base 0), so amount_base is 0.
    assert Decimal(str(source_link["qty"])) == Decimal("1")
    assert Decimal(str(source_link["qty"])) == abs(Decimal(str(txns[0]["total_qty_base"])))
    assert Decimal(str(source_link["amount_base"])) == abs(Decimal(str(txns[0]["total_value_base"])))
    assert Decimal(str(source_link["amount_base"])) == Decimal("0")
    payload = await _count_event_payload(db_session, count["count_id"])
    assert payload["posting_types"] == ["T-23"]
    assert str(payload["consigned_inventory_transaction_id"]) == str(txns[0]["id"])


async def test_zero_variance_consigned_count_finishes_posted_with_null_txn(client: Any, db_session: Any) -> None:
    await seed_balance(
        db_session, tenant_id=TENANT_ID, item_id=ITEM_A, location_id=LOCATION_ID, status_id=STATUS_ID,
        qty="2", value="8", ownership="CONSIGNED",
    )
    await db_session.flush()
    count = await _create_count(client)
    await _start(client, count["count_id"])
    by_owner = {line["ownership"]: line for line in await _lines(client, count["count_id"])}
    await _capture(
        client,
        count["count_id"],
        [
            {"line_id": by_owner["OWNED"]["id"], "counted_qty": "10"},
            {"line_id": by_owner["CONSIGNED"]["id"], "counted_qty": "2"},
        ],
    )
    await _submit(client, count["count_id"])
    approved = await _approve(client, count["count_id"])
    assert approved.status_code == 200, approved.text
    assert approved.json()["status"] == "POSTED"
    assert approved.json()["posted_transaction_id"] is None
    assert await _transactions(db_session, count["count_id"]) == []
    assert await _balance(db_session, ITEM_A, "CONSIGNED") == Decimal("2")


async def test_separate_post_path_with_auto_post_disabled_posts_t20_and_t23(
    client: Any, db_session: Any
) -> None:
    """`/post` is a real second entry point: approve keeps APPROVED until POSTED via the same split."""
    await db_session.execute(
        p.metadata.tables["platform.tenant_setting"].insert().values(
            id=uuid4(), tenant_id=TENANT_ID, namespace="inventory", key="counts.post_on_approve",
            value=False, value_type="boolean", is_default=True, version=1,
        )
    )
    await seed_balance(
        db_session, tenant_id=TENANT_ID, item_id=ITEM_A, location_id=LOCATION_ID, status_id=STATUS_ID,
        qty="2", value="8", ownership="CONSIGNED",
    )
    await db_session.flush()
    count = await _create_count(client)
    await _start(client, count["count_id"])
    by_owner = {line["ownership"]: line for line in await _lines(client, count["count_id"])}
    await _capture(
        client,
        count["count_id"],
        [
            {"line_id": by_owner["OWNED"]["id"], "counted_qty": "7"},
            {"line_id": by_owner["CONSIGNED"]["id"], "counted_qty": "1"},
        ],
    )
    await _submit(client, count["count_id"])
    approved = await _approve(client, count["count_id"])
    assert approved.status_code == 200, approved.text
    body = approved.json()
    assert body["status"] == "APPROVED"
    assert body["auto_posted"] is False
    assert body["posted_transaction_id"] is None
    assert await _transactions(db_session, count["count_id"]) == []

    posted = await client.post(f"/api/v1/inventory-counts/{count['count_id']}/post", headers=idem())
    assert posted.status_code == 200, posted.text
    assert posted.json()["status"] == "POSTED"
    txns = await _transactions(db_session, count["count_id"])
    assert {row["transaction_type"] for row in txns} == {"T-20", "T-23"}
    assert await _balance(db_session, ITEM_A, "OWNED") == Decimal("7")
    assert await _balance(db_session, ITEM_A, "CONSIGNED") == Decimal("1")
    detail = (await client.get(f"/api/v1/inventory-counts/{count['count_id']}")).json()
    assert detail["status"] == "POSTED" and detail["posted_transaction_id"] is not None


# --------------------------------------------------------------------------- CYCLE / cancel ----
async def test_cycle_count_from_plan_scopes_start_to_plan_location(client: Any, db_session: Any) -> None:
    await _seed_location_status(
        db_session, TENANT_ID, location_id=OTHER_LOCATION_ID, status_id=OTHER_STATUS_ID, suffix="P3",
        is_default=False,
    )
    await seed_balance(
        db_session, tenant_id=TENANT_ID, item_id=ITEM_A, location_id=OTHER_LOCATION_ID,
        status_id=OTHER_STATUS_ID, qty="3", value="12",
    )
    await db_session.flush()
    plan_response = await client.post(
        "/api/v1/count-plans",
        json={
            "code": "P3CYCLE",
            "name": "Phase 3 cycle plan",
            "frequency": "WEEKLY",
            "next_run_date": "2026-10-24",
            "blind_count": False,
            "approval_required": False,
            "include_zero_qty": False,
            "filters": [
                {"filter_type": "LOCATION", "filter_operator": "INCLUDE", "value_uuid": str(LOCATION_ID)}
            ],
        },
        headers=idem(),
    )
    assert plan_response.status_code == 201, plan_response.text
    plan = plan_response.json()
    generated = await client.post(
        f"/api/v1/count-plans/{plan['id']}/generate", json={"count_date": "2026-10-23"}, headers=idem()
    )
    assert generated.status_code == 201, generated.text
    count = generated.json()
    assert count["count_type"] == "CYCLE"
    started = await _start(client, count["count_id"])
    assert started["line_count"] == 2  # ITEM_A/ITEM_B at LOCATION_ID only; OTHER_LOCATION_ID excluded
    lines = await _lines(client, count["count_id"])
    assert {line["location_id"] for line in lines} == {str(LOCATION_ID)}
    assert {line["item_id"] for line in lines} == {str(ITEM_A), str(ITEM_B)}


async def test_manual_cycle_create_type_is_accepted(client: Any) -> None:
    count = await _create_count(client, count_type="CYCLE")
    assert count["count_type"] == "CYCLE"
    started = await _start(client, count["count_id"])
    assert started["line_count"] == 1


async def test_no_public_cancel_and_stale_cleanup_is_internal_draft_only(client: Any, db_session: Any) -> None:
    assert not any(path.endswith("/cancel") for _, path in ROUTE_SCOPES)
    draft = await _create_count(client, count_date="2000-01-01")
    started = await _create_count(client, count_date="2000-01-01")
    await _start(client, started["count_id"])

    cancel = await client.post(f"/api/v1/inventory-counts/{draft['count_id']}/cancel", headers=idem())
    assert cancel.status_code in {404, 405}

    result = await CountsService(db_session, TENANT_ID).stale_cleanup(dry_run=False)
    assert result["cancelled"] == 1
    assert (await client.get(f"/api/v1/inventory-counts/{draft['count_id']}")).json()["status"] == "CANCELLED"
    assert (await client.get(f"/api/v1/inventory-counts/{started['count_id']}")).json()["status"] == "OPEN"
