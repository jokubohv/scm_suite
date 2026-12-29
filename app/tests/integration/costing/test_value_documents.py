"""R-02: value documents post through the one posting service (real txn + cost ledger + effect).

* A revaluation/COGS adjustment only becomes POSTED after its T-24/T-25 transaction exists; a failed
  post leaves the document APPROVED with ``posted_transaction_id`` NULL and no transaction.
* One value document => one inventory transaction => one cost ledger entry per line, in the same
  database transaction (LedgerService's ``record_value_document`` hook).
* Reversal posts a compensating value transaction through the same service (negated value lines).
* COGS true-ups do not change the inventory value projection; landed/revaluation do.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select, text

from app.modules.costing import tables as ct
from app.tests.integration.costing.conftest import (
    ITEM_A,
    LOCATION_ID,
    TENANT_ID,
    idem,
)

pytestmark = pytest.mark.integration


async def _seed_cost(db_session: Any, *, item_id: UUID, qty: str = "10", value: str = "50", avg: str = "5") -> UUID:
    item_cost_id = uuid4()
    await db_session.execute(
        ct.item_cost.insert().values(
            id=item_cost_id,
            tenant_id=TENANT_ID,
            item_id=item_id,
            location_id=LOCATION_ID,
            costing_method="AVERAGE",
            qty_on_hand=Decimal(qty),
            value_base=Decimal(value),
            avg_cost=Decimal(avg),
            status="CURRENT",
            version=1,
        )
    )
    await db_session.flush()
    return item_cost_id


async def _provenance_links(db_session: Any, *, to_id: Any) -> list[dict[str, Any]]:
    """D-09 provenance edges pointing at a posted value-document transaction."""
    rows = await db_session.execute(
        text(
            "SELECT link_type, from_type, from_id, to_type, to_id, qty, amount_base "
            "FROM platform.document_link WHERE tenant_id = :t AND to_id = :to "
            "ORDER BY link_type, from_type"
        ),
        {"t": TENANT_ID, "to": UUID(str(to_id))},
    )
    return [dict(row._mapping) for row in rows.all()]


async def _txn_types_for_doc(db_session: Any, doc_id: str) -> list[dict[str, Any]]:
    rows = await db_session.execute(
        text(
            "SELECT id, transaction_type, total_value_base, source_doc_type FROM inventory_ledger.inventory_transaction "
            "WHERE tenant_id = :t AND source_doc_id = :doc ORDER BY created_at"
        ),
        {"t": TENANT_ID, "doc": UUID(doc_id)},
    )
    return [dict(row._mapping) for row in rows]


async def _cost_entries(db_session: Any, txn_id: Any) -> list[dict[str, Any]]:
    rows = await db_session.execute(
        text(
            "SELECT movement_type, value_delta, qty_delta, item_cost_id FROM costing.cost_ledger_entry "
            "WHERE tenant_id = :t AND inventory_transaction_id = :txn"
        ),
        {"t": TENANT_ID, "txn": txn_id},
    )
    return [dict(row._mapping) for row in rows]


async def test_revaluation_post_failure_leaves_document_approved_and_no_transaction(client: Any, db_session: Any, seeded: dict[str, Any]) -> None:
    # (a) no location: T-24 needs a stock position.
    created = await client.post(
        "/api/v1/cost-revaluations",
        json={"revaluation_type": "COST_CORRECTION", "reason": "no location", "lines": [
            {"item_id": str(ITEM_A), "old_cost": "5", "new_cost": "6", "qty": "10"}
        ]},
        headers=idem(),
    )
    assert created.status_code == 201, created.text
    doc_id = created.json()["id"]
    assert (await client.post(f"/api/v1/cost-revaluations/{doc_id}/submit", headers=idem())).status_code == 200
    assert (await client.post(f"/api/v1/cost-revaluations/{doc_id}/approve", headers=idem())).status_code == 200
    failed = await client.post(f"/api/v1/cost-revaluations/{doc_id}/post", headers=idem())
    assert failed.status_code in {409, 422}, failed.text
    detail = (await client.get(f"/api/v1/cost-revaluations/{doc_id}")).json()
    assert detail["status"] == "APPROVED"
    assert detail["posted_transaction_id"] is None
    assert await _txn_types_for_doc(db_session, doc_id) == []

    # (b) location present but no on-hand stock at the cost object: still not POSTED, no T-24.
    created = await client.post(
        "/api/v1/cost-revaluations",
        json={"revaluation_type": "COST_CORRECTION", "reason": "nothing on hand", "lines": [
            {"item_id": str(ITEM_A), "location_id": str(LOCATION_ID), "old_cost": "5", "new_cost": "6", "qty": "10"}
        ]},
        headers=idem(),
    )
    assert created.status_code == 201, created.text
    doc_id = created.json()["id"]
    await client.post(f"/api/v1/cost-revaluations/{doc_id}/submit", headers=idem())
    await client.post(f"/api/v1/cost-revaluations/{doc_id}/approve", headers=idem())
    failed = await client.post(f"/api/v1/cost-revaluations/{doc_id}/post", headers=idem())
    assert failed.status_code == 409, failed.text
    assert failed.json()["code"] in {"REVALUATION_NO_ON_HAND", "COSTING_ERROR"}
    detail = (await client.get(f"/api/v1/cost-revaluations/{doc_id}")).json()
    assert detail["status"] == "APPROVED"
    assert detail["posted_transaction_id"] is None
    assert await _txn_types_for_doc(db_session, doc_id) == []

    # (c) once stock is on hand the same APPROVED document posts exactly one T-24 + one cost entry.
    await _seed_cost(db_session, item_id=ITEM_A)
    posted = await client.post(f"/api/v1/cost-revaluations/{doc_id}/post", headers=idem())
    assert posted.status_code == 200, posted.text
    body = posted.json()
    assert body["status"] == "POSTED" and body["posted_transaction_id"]
    txns = await _txn_types_for_doc(db_session, doc_id)
    assert len(txns) == 1 and txns[0]["transaction_type"] == "T-24"
    assert txns[0]["id"] == UUID(str(body["posted_transaction_id"]))
    assert Decimal(str(txns[0]["total_value_base"])) == Decimal("10")
    entries = await _cost_entries(db_session, UUID(str(body["posted_transaction_id"])))
    assert [(row["movement_type"], Decimal(str(row["value_delta"]))) for row in entries] == [("REVALUE", Decimal("10"))]
    cost = (await db_session.execute(
        select(ct.item_cost).where(ct.item_cost.c.tenant_id == TENANT_ID, ct.item_cost.c.item_id == ITEM_A)
    )).mappings().one()
    assert Decimal(str(cost["value_base"])) == Decimal("60")
    assert Decimal(str(cost["avg_cost"])) == Decimal("6")


async def test_revaluation_reverse_posts_compensating_t24(client: Any, db_session: Any, seeded: dict[str, Any]) -> None:
    await _seed_cost(db_session, item_id=ITEM_A)
    created = await client.post(
        "/api/v1/cost-revaluations",
        json={"revaluation_type": "COST_CORRECTION", "reason": "revalue", "lines": [
            {"item_id": str(ITEM_A), "location_id": str(seeded["location_id"]), "old_cost": "5", "new_cost": "6", "qty": "10"}
        ]},
        headers=idem(),
    )
    doc_id = created.json()["id"]
    await client.post(f"/api/v1/cost-revaluations/{doc_id}/submit", headers=idem())
    await client.post(f"/api/v1/cost-revaluations/{doc_id}/approve", headers=idem())
    posted = await client.post(f"/api/v1/cost-revaluations/{doc_id}/post", headers=idem())
    assert posted.status_code == 200, posted.text
    original_txn = UUID(str(posted.json()["posted_transaction_id"]))

    reversed_resp = await client.post(f"/api/v1/cost-revaluations/{doc_id}/reverse", headers=idem())
    assert reversed_resp.status_code == 200, reversed_resp.text
    body = reversed_resp.json()
    assert body["status"] == "REVERSED"
    reversal_txn = body["scope"]["reversal_transaction_id"]
    assert reversal_txn and UUID(str(reversal_txn)) != original_txn
    txns = await _txn_types_for_doc(db_session, doc_id)
    assert sorted(row["transaction_type"] for row in txns) == ["T-24", "T-24"]
    values = sorted(Decimal(str(row["total_value_base"])) for row in txns)
    assert values == [Decimal("-10"), Decimal("10")]
    entries = await _cost_entries(db_session, original_txn) + await _cost_entries(db_session, UUID(str(reversal_txn)))
    assert sum((Decimal(str(row["value_delta"])) for row in entries), Decimal("0")) == Decimal("0")
    assert sum((Decimal(str(row["qty_delta"])) for row in entries), Decimal("0")) == Decimal("0")
    # D-09/P4-3 provenance: the original T-24 is sourced from COST_REVALUATION; the compensating
    # reversal T-24 is a *new* value document sourced from COST_REVALUATION_REVERSAL (same doc id),
    # so each transaction has one LEDGER_SOURCE edge (abs value 10, qty 0). Value-document reversal
    # is a compensating document, not LedgerService.reverse(), so there is no txn->txn LEDGER_REVERSAL.
    original_links = await _provenance_links(db_session, to_id=original_txn)
    assert len(original_links) == 1, original_links
    assert original_links[0]["link_type"] == "LEDGER_SOURCE"
    assert original_links[0]["from_type"] == "COST_REVALUATION" and str(original_links[0]["from_id"]) == doc_id
    assert Decimal(str(original_links[0]["qty"])) == Decimal("0")
    assert Decimal(str(original_links[0]["amount_base"])) == Decimal("10")
    reversal_links = await _provenance_links(db_session, to_id=reversal_txn)
    assert len(reversal_links) == 1 and reversal_links[0]["link_type"] == "LEDGER_SOURCE"
    assert reversal_links[0]["from_type"] == "COST_REVALUATION_REVERSAL"
    assert str(reversal_links[0]["from_id"]) == doc_id
    assert reversal_links[0]["to_type"] == "INVENTORY_TRANSACTION"
    assert str(reversal_links[0]["to_id"]) == str(reversal_txn)
    assert Decimal(str(reversal_links[0]["qty"])) == Decimal("0")
    assert Decimal(str(reversal_links[0]["amount_base"])) == Decimal("10")
    cost = (await db_session.execute(
        select(ct.item_cost).where(ct.item_cost.c.tenant_id == TENANT_ID, ct.item_cost.c.item_id == ITEM_A)
    )).mappings().one()
    assert Decimal(str(cost["value_base"])) == Decimal("50")
    assert Decimal(str(cost["avg_cost"])) == Decimal("5")


async def test_cogs_adjustment_reverse_posts_compensating_t25(client: Any, db_session: Any, seeded: dict[str, Any]) -> None:
    item_cost_id = await _seed_cost(db_session, item_id=ITEM_A)
    created = await client.post(
        "/api/v1/cogs-adjustments",
        json={"adjustment_type": "UNDERWATER_TRUE_UP", "reason": "true up", "lines": [
            {"item_id": str(ITEM_A), "item_cost_id": str(item_cost_id), "value_delta": "3.5", "estimated": True}
        ]},
        headers=idem(),
    )
    assert created.status_code == 201, created.text
    doc_id = created.json()["id"]
    await client.post(f"/api/v1/cogs-adjustments/{doc_id}/submit", headers=idem())
    await client.post(f"/api/v1/cogs-adjustments/{doc_id}/approve", headers=idem())
    posted = await client.post(f"/api/v1/cogs-adjustments/{doc_id}/post", headers=idem())
    assert posted.status_code == 200, posted.text
    original_txn = UUID(str(posted.json()["posted_transaction_id"]))
    reversed_resp = await client.post(f"/api/v1/cogs-adjustments/{doc_id}/reverse", headers=idem())
    assert reversed_resp.status_code == 200, reversed_resp.text
    assert reversed_resp.json()["status"] == "REVERSED"
    txns = await _txn_types_for_doc(db_session, doc_id)
    assert [row["transaction_type"] for row in txns] == ["T-25", "T-25"]
    assert sorted(Decimal(str(row["total_value_base"])) for row in txns) == [Decimal("-3.5"), Decimal("3.5")]
    entries = await _cost_entries(db_session, original_txn)
    assert [(row["movement_type"], Decimal(str(row["value_delta"]))) for row in entries] == [("COGS_ADJUST", Decimal("3.5"))]
    # D-09/P4-3 provenance: COGS_ADJUSTMENT -> original T-25; the compensating reversal T-25 is a
    # new COGS_ADJUSTMENT_REVERSAL value document -> its own LEDGER_SOURCE edge (abs value 3.5, qty 0).
    reversal_txn = next(row["id"] for row in txns if Decimal(str(row["total_value_base"])) < 0)
    original_links = await _provenance_links(db_session, to_id=original_txn)
    assert len(original_links) == 1 and original_links[0]["link_type"] == "LEDGER_SOURCE"
    assert original_links[0]["from_type"] == "COGS_ADJUSTMENT" and str(original_links[0]["from_id"]) == doc_id
    assert Decimal(str(original_links[0]["qty"])) == Decimal("0")
    assert Decimal(str(original_links[0]["amount_base"])) == Decimal("3.5")
    reversal_links = await _provenance_links(db_session, to_id=reversal_txn)
    assert len(reversal_links) == 1 and reversal_links[0]["link_type"] == "LEDGER_SOURCE"
    assert reversal_links[0]["from_type"] == "COGS_ADJUSTMENT_REVERSAL"
    assert str(reversal_links[0]["from_id"]) == doc_id
    assert str(reversal_links[0]["to_id"]) == str(reversal_txn)
    assert Decimal(str(reversal_links[0]["qty"])) == Decimal("0")
    assert Decimal(str(reversal_links[0]["amount_base"])) == Decimal("3.5")
    # A COGS true-up (and its reversal) never changes the inventory value projection.
    cost = (await db_session.execute(
        select(ct.item_cost).where(ct.item_cost.c.tenant_id == TENANT_ID, ct.item_cost.c.item_id == ITEM_A)
    )).mappings().one()
    assert Decimal(str(cost["value_base"])) == Decimal("50")
    assert Decimal(str(cost["avg_cost"])) == Decimal("5")
