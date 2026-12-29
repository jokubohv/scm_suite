"""M-24 / C-21: atomic cost-version supersede + T-24 standard revaluation for on-hand stock.

* Activating a PLANNED version moves the prior ACTIVE version to SUPERSEDED in the same transaction
  (exactly one ACTIVE version remains) and creates the new ``standard_cost`` rows.
* For STANDARD-method cost objects that hold on-hand stock, activation creates and posts a T-24
  ``cost_revaluation`` through the one posting service (real T-24 transaction + REVALUE cost entry).
  The item cost is revalued old -> new standard (sum of the item's category standards).
* With no on-hand STANDARD stock (or non-STANDARD items only) no T-24 document is created.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import select, text

from app.modules.costing import tables as ct
from app.tests.integration.costing.conftest import ITEM_A, LOCATION_ID, TENANT_ID, create_category, idem

pytestmark = pytest.mark.integration


async def _standard_item(db_session: Any, *, number: str | None = None) -> uuid.UUID:
    from app.modules.item_master.service import ItemMasterService

    item = await ItemMasterService(db_session, TENANT_ID).create_item(
        {
            "item_number": number or f"STD-{uuid.uuid4().hex[:8].upper()}",
            "display_name": "Standard cost item",
            "item_type_code": "INVENTORY",
            "inventory": {"costing_method": "STANDARD"},
        }
    )
    return uuid.UUID(str(item["id"]))


async def _seed_on_hand(db_session: Any, item_id: uuid.UUID, *, qty: str = "10", value: str = "50", avg: str = "5") -> None:
    await db_session.execute(
        ct.item_cost.insert().values(
            id=uuid.uuid4(),
            tenant_id=TENANT_ID,
            item_id=item_id,
            location_id=LOCATION_ID,
            costing_method="STANDARD",
            qty_on_hand=Decimal(qty),
            value_base=Decimal(value),
            avg_cost=Decimal(avg),
            status="CURRENT",
            version=1,
        )
    )
    await db_session.flush()


async def _create_version(client: Any, code: str, *, effective_from: str = "2026-01-01") -> str:
    response = await client.post(
        "/api/v1/cost-versions",
        json={"code": code, "name": code, "effective_from": effective_from},
        headers=idem(),
    )
    assert response.status_code == 201, response.text
    return response.json()["id"]


async def _plan(client: Any, version_id: str, lines: list[dict[str, Any]]) -> None:
    planned = await client.post(
        f"/api/v1/cost-versions/{version_id}/planned-standards",
        json={"lines": lines},
        headers=idem(),
    )
    assert planned.status_code == 200, planned.text
    approved = await client.post(f"/api/v1/cost-versions/{version_id}/approve", headers=idem())
    assert approved.status_code == 200, approved.text


async def _txns(db_session: Any, *, source_doc_type: str | None = None) -> list[dict[str, Any]]:
    sql = (
        "SELECT id, transaction_type, total_value_base, source_doc_id, source_doc_type "
        "FROM inventory_ledger.inventory_transaction WHERE tenant_id = :t AND transaction_type = 'T-24'"
    )
    params: dict[str, Any] = {"t": TENANT_ID}
    if source_doc_type is not None:
        sql += " AND source_doc_type = :src"
        params["src"] = source_doc_type
    rows = await db_session.execute(text(sql + " ORDER BY created_at"), params)
    return [dict(row._mapping) for row in rows]


async def test_activation_supersedes_prior_active_and_posts_t24_for_on_hand(client: Any, db_session: Any, seeded: dict[str, Any]) -> None:
    material = await create_category(client, code="MATERIAL")
    item_id = await _standard_item(db_session)
    await _seed_on_hand(db_session, item_id)

    # ---- V1: old standard 5; on-hand is already at 5 so no value-changing T-24 is needed.
    v1 = await _create_version(client, "V2026")
    await _plan(client, v1, [{"item_id": str(item_id), "cost_category_id": material["id"], "unit_cost": "5"}])
    first = await client.post(f"/api/v1/cost-versions/{v1}/activate", headers=idem())
    assert first.status_code == 200, first.text
    assert first.json()["status"] == "ACTIVE"
    assert first.json()["revaluation_id"] is None
    assert first.json()["revaluation_transaction_id"] is None
    assert await _txns(db_session) == []

    # ---- V2: new standard 6; atomic supersede + T-24 revaluation for the 10 on-hand units.
    v2 = await _create_version(client, "V2027", effective_from=datetime.now(UTC).date().isoformat())
    await _plan(client, v2, [{"item_id": str(item_id), "cost_category_id": material["id"], "unit_cost": "6"}])
    second = await client.post(f"/api/v1/cost-versions/{v2}/activate", headers=idem())
    assert second.status_code == 200, second.text
    body = second.json()
    assert body["status"] == "ACTIVE"
    assert body["superseded_version_ids"] == [v1]
    assert body["revaluation_id"] is not None
    assert body["revaluation_transaction_id"] is not None

    # Exactly one ACTIVE version; the prior one is SUPERSEDED.
    versions = (await client.get("/api/v1/cost-versions", params={"status": "ACTIVE"})).json()["items"]
    assert [row["id"] for row in versions] == [v2]
    old = (await client.get(f"/api/v1/cost-versions/{v1}")).json()
    assert old["status"] == "SUPERSEDED"
    new = (await client.get(f"/api/v1/cost-versions/{v2}")).json()
    assert new["status"] == "ACTIVE" and new["activated_at"] is not None

    # One real T-24 transaction sourced from the revaluation document, one REVALUE cost entry.
    txns = await _txns(db_session)
    assert len(txns) == 1
    txn = txns[0]
    assert txn["id"] == uuid.UUID(str(body["revaluation_transaction_id"]))
    assert txn["source_doc_type"] == "COST_REVALUATION"
    assert str(txn["source_doc_id"]) == body["revaluation_id"]
    assert Decimal(str(txn["total_value_base"])) == Decimal("10")
    entries = (
        await db_session.execute(
            text(
                "SELECT movement_type, value_delta, qty_delta FROM costing.cost_ledger_entry "
                "WHERE tenant_id = :t AND inventory_transaction_id = :txn"
            ),
            {"t": TENANT_ID, "txn": txn["id"]},
        )
    ).mappings().all()
    assert [(row["movement_type"], Decimal(str(row["value_delta"]))) for row in entries] == [("REVALUE", Decimal("10"))]

    # Revaluation document is POSTED, linked to the version and to the T-24 transaction.
    reval = (await client.get(f"/api/v1/cost-revaluations/{body['revaluation_id']}")).json()
    assert reval["status"] == "POSTED"
    assert reval["revaluation_type"] == "STANDARD_CHANGE"
    assert reval["cost_version_id"] == v2
    assert reval["posted_transaction_id"] == body["revaluation_transaction_id"]
    assert reval["lines"][0]["inventory_transaction_id"] == body["revaluation_transaction_id"]

    # Item cost revalued 5 -> 6: value 50 -> 60, avg 5 -> 6.
    cost = (await db_session.execute(
        select(ct.item_cost).where(ct.item_cost.c.tenant_id == TENANT_ID, ct.item_cost.c.item_id == item_id)
    )).mappings().one()
    assert Decimal(str(cost["value_base"])) == Decimal("60")
    assert Decimal(str(cost["avg_cost"])) == Decimal("6")

    # Old standard window closed before the new one; exactly one row effective today at 6.
    standards = (await client.get("/api/v1/standard-costs", params={"item_id": str(item_id)})).json()["items"]
    assert len(standards) == 2
    by_version = {row["cost_version_id"]: row for row in standards}
    assert by_version[v2]["unit_cost"] == "6.000000000000"
    assert by_version[v2]["effective_from"] == datetime.now(UTC).date().isoformat()
    assert by_version[v1]["effective_to"] < by_version[v2]["effective_from"]

    # Activation event carries the supersede + revaluation linkage (outbox, same transaction).
    events = (
        await db_session.execute(
            text(
                "SELECT payload FROM platform.outbox_event WHERE tenant_id = :t "
                "AND event_type = 'standard_cost.revalued' ORDER BY occurred_at"
            ),
            {"t": TENANT_ID},
        )
    ).scalars().all()
    assert len(events) == 2
    latest = events[-1] if isinstance(events[-1], dict) else __import__("json").loads(events[-1])
    data = latest.get("data", latest)
    scope = data.get("scope", data)
    assert scope["superseded_version_ids"] == [v1]
    assert scope["revaluation_transaction_id"] == body["revaluation_transaction_id"]

    # An ACTIVE version cannot be activated again.
    again = await client.post(f"/api/v1/cost-versions/{v2}/activate", headers=idem())
    assert again.status_code == 409
    assert again.json()["code"] == "INVALID_STATE_TRANSITION"


async def test_activation_without_on_hand_standard_stock_posts_no_t24(client: Any, db_session: Any, seeded: dict[str, Any]) -> None:
    material = await create_category(client, code="MATERIAL")
    # Standard item with no on-hand; AVERAGE item (ITEM_A) with on-hand must not be revalued by a
    # standard cost version.
    std_item = await _standard_item(db_session)
    await db_session.execute(
        ct.item_cost.insert().values(
            id=uuid.uuid4(), tenant_id=TENANT_ID, item_id=ITEM_A, location_id=LOCATION_ID,
            costing_method="AVERAGE", qty_on_hand=Decimal("10"), value_base=Decimal("50"),
            avg_cost=Decimal("5"), status="CURRENT", version=1,
        )
    )
    await db_session.flush()

    version = await _create_version(client, "VNOONHAND")
    await _plan(
        client,
        version,
        [
            {"item_id": str(std_item), "cost_category_id": material["id"], "unit_cost": "7"},
            {"item_id": str(ITEM_A), "cost_category_id": material["id"], "unit_cost": "8"},
        ],
    )
    activated = await client.post(f"/api/v1/cost-versions/{version}/activate", headers=idem())
    assert activated.status_code == 200, activated.text
    body = activated.json()
    assert body["status"] == "ACTIVE"
    assert body["revaluation_id"] is None
    assert body["revaluation_transaction_id"] is None
    assert await _txns(db_session) == []

    # No item_cost row was created for the no-on-hand standard item; the AVERAGE item is untouched.
    costs = (await db_session.execute(
        select(ct.item_cost).where(ct.item_cost.c.tenant_id == TENANT_ID)
    )).mappings().all()
    assert len(costs) == 1
    assert costs[0]["item_id"] == ITEM_A
    assert Decimal(str(costs[0]["value_base"])) == Decimal("50")
    assert Decimal(str(costs[0]["avg_cost"])) == Decimal("5")
    # The standard costs were still activated for both items.
    standards = (await client.get("/api/v1/standard-costs", params={"item_id": str(std_item)})).json()["items"]
    assert len(standards) == 1 and standards[0]["unit_cost"] == "7.000000000000"

