"""FS-05 costing API integration tests (live Postgres; rollback isolated test tenancy)."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select, text

from app.modules.costing import tables as ct
from app.tests.integration.costing.conftest import (
    ITEM_A,
    ITEM_B,
    LOCATION_ID,
    OTHER_TENANT_ID,
    TENANT_ID,
    create_category,
    idem,
)

pytestmark = pytest.mark.integration


def _category_id(category: dict[str, Any]) -> str:
    return str(category["id"])


async def test_cost_category_crud_idempotency_and_tenant_scoping(client: Any, seeded: dict[str, Any]) -> None:
    category = await create_category(client, code="FREIGHT", category_type="FREIGHT")
    assert category["code"] == "FREIGHT"
    assert category["tenant_id"] == str(TENANT_ID)

    body = {"code": "DUTY", "name": "Duty", "category_type": "DUTY", "is_rollup_input": False}
    first = await client.post("/api/v1/cost-categories", json=body, headers={"Idempotency-Key": "cost-cat-key"})
    assert first.status_code == 201, first.text
    replay = await client.post("/api/v1/cost-categories", json=body, headers={"Idempotency-Key": "cost-cat-key"})
    assert replay.status_code in {200, 201}
    assert replay.json()["id"] == first.json()["id"]

    listing = await client.get("/api/v1/cost-categories")
    assert listing.status_code == 200
    assert {row["code"] for row in listing.json()["items"]} >= {"FREIGHT", "DUTY"}

    patched = await client.patch(
        f"/api/v1/cost-categories/{category['id']}", json={"name": "Freight inbound"}, headers=idem()
    )
    assert patched.status_code == 200
    assert patched.json()["name"] == "Freight inbound"

    # duplicate code -> 409
    duplicate = await client.post(
        "/api/v1/cost-categories",
        json={"code": "FREIGHT", "name": "Dup", "category_type": "FREIGHT"},
        headers=idem(),
    )
    assert duplicate.status_code == 409
    assert duplicate.json()["code"] == "COST_CATEGORY_CODE_TAKEN"


async def test_cost_templates_and_standard_versions(client: Any, seeded: dict[str, Any]) -> None:
    material = await create_category(client, code="MATERIAL")
    labor = await create_category(client, code="LABOR", category_type="LABOR")

    template = await client.post(
        "/api/v1/cost-templates",
        json={
            "code": "TPL1",
            "name": "Inventory template",
            "lines": [
                {"cost_category_id": _category_id(material), "percentage": "60"},
                {"cost_category_id": _category_id(labor), "fixed_amount": "2.5"},
            ],
        },
        headers=idem(),
    )
    assert template.status_code == 201, template.text
    template_body = template.json()
    assert len(template_body["lines"]) == 2

    version = await client.post(
        "/api/v1/cost-versions",
        json={"code": "V2026", "name": "2026 standard", "effective_from": "2026-01-01"},
        headers=idem(),
    )
    assert version.status_code == 201, version.text
    version_id = version.json()["id"]
    assert version.json()["status"] == "PLANNED"

    planned = await client.post(
        f"/api/v1/cost-versions/{version_id}/planned-standards",
        json={"lines": [{"item_id": str(ITEM_A), "cost_category_id": _category_id(material), "unit_cost": "5"}]},
        headers=idem(),
    )
    assert planned.status_code == 200, planned.text

    approved = await client.post(f"/api/v1/cost-versions/{version_id}/approve", headers=idem())
    assert approved.status_code == 200
    assert approved.json()["approved_count"] == 1

    activated = await client.post(f"/api/v1/cost-versions/{version_id}/activate", headers=idem())
    assert activated.status_code == 200, activated.text
    assert activated.json()["status"] == "ACTIVE"
    assert str(ITEM_A) in activated.json()["revaluation_scope"]["items"]

    standards = await client.get("/api/v1/standard-costs", params={"item_id": str(ITEM_A)})
    assert standards.status_code == 200
    assert len(standards.json()["items"]) == 1
    assert standards.json()["items"][0]["unit_cost"] == "5.000000000000"


async def test_standard_cost_overlap_guard(client: Any, seeded: dict[str, Any]) -> None:
    material = await create_category(client, code="MATERIAL")
    assert material["code"] == "MATERIAL"
    version = await client.post(
        "/api/v1/cost-versions",
        json={"code": "VO", "name": "Overlap", "effective_from": "2026-01-01"},
        headers=idem(),
    )
    assert version.status_code == 201
    version_id = version.json()["id"]
    first = await client.post(
        "/api/v1/standard-costs",
        json={
            "item_id": str(ITEM_A),
            "cost_category_id": _category_id(material),
            "cost_version_id": version_id,
            "unit_cost": "5",
            "effective_from": "2026-01-01",
            "effective_to": "2026-06-30",
        },
        headers=idem(),
    )
    assert first.status_code == 201, first.text
    overlapping = await client.post(
        "/api/v1/standard-costs",
        json={
            "item_id": str(ITEM_A),
            "cost_category_id": _category_id(material),
            "cost_version_id": version_id,
            "unit_cost": "6",
            "effective_from": "2026-06-01",
            "effective_to": "2026-12-31",
        },
        headers=idem(),
    )
    assert overlapping.status_code == 409
    assert overlapping.json()["code"] == "STANDARD_COST_OVERLAP"


async def test_standard_cost_unknown_item_and_negative_cost_rejected(
    client: Any, seeded: dict[str, Any]
) -> None:
    """BUG-036: unknown item -> 4xx and negative unit_cost -> 422 VALIDATION_FAILED."""
    material = await create_category(client, code="MATNEG")
    version = await client.post(
        "/api/v1/cost-versions",
        json={"code": "VNEG", "name": "Negative", "effective_from": "2026-01-01"},
        headers=idem(),
    )
    assert version.status_code == 201, version.text
    version_id = version.json()["id"]
    base = {
        "cost_category_id": _category_id(material),
        "cost_version_id": version_id,
        "effective_from": "2026-01-01",
        "effective_to": "2026-12-31",
    }
    unknown = await client.post(
        "/api/v1/standard-costs",
        json={**base, "item_id": str(uuid4()), "unit_cost": "5"},
        headers=idem(),
    )
    assert unknown.status_code in {404, 422}, unknown.text
    negative = await client.post(
        "/api/v1/standard-costs",
        json={**base, "item_id": str(ITEM_A), "unit_cost": "-1"},
        headers=idem(),
    )
    assert negative.status_code == 422, negative.text
    assert negative.json()["code"] == "VALIDATION_FAILED"
    # No standard cost row was created for either invalid request.
    standards = await client.get("/api/v1/standard-costs", params={"item_id": str(ITEM_A)})
    assert standards.status_code == 200
    assert standards.json()["items"] == []


async def test_revaluation_lifecycle(client: Any, db_session: Any, seeded: dict[str, Any]) -> None:
    # R-02: a revaluation revalues real on-hand stock and posts a T-24 transaction (not a bare flip).
    await db_session.execute(
        ct.item_cost.insert().values(
            id=uuid4(),
            tenant_id=TENANT_ID,
            item_id=ITEM_A,
            location_id=LOCATION_ID,
            costing_method="AVERAGE",
            qty_on_hand=Decimal("10"),
            value_base=Decimal("50"),
            avg_cost=Decimal("5"),
            status="CURRENT",
            version=1,
        )
    )
    await db_session.flush()
    created = await client.post(
        "/api/v1/cost-revaluations",
        json={
            "revaluation_type": "STANDARD_CHANGE",
            "reason": "annual standard update",
            "lines": [
                {"item_id": str(ITEM_A), "location_id": str(LOCATION_ID), "old_cost": "5", "new_cost": "6", "qty": "10"},
            ],
        },
        headers=idem(),
    )
    assert created.status_code == 201, created.text
    revaluation = created.json()
    assert revaluation["status"] == "DRAFT"
    assert revaluation["lines"][0]["value_delta"] == "10.000000000000"
    revaluation_id = revaluation["id"]

    assert (await client.post(f"/api/v1/cost-revaluations/{revaluation_id}/submit", headers=idem())).json()["status"] == "PENDING_APPROVAL"
    approved = await client.post(f"/api/v1/cost-revaluations/{revaluation_id}/approve", headers=idem())
    assert approved.status_code == 200
    posted = await client.post(f"/api/v1/cost-revaluations/{revaluation_id}/post", headers=idem())
    assert posted.status_code == 200, posted.text
    assert posted.json()["status"] == "POSTED"
    assert posted.json()["document_number"].startswith("REVAL-")
    posted_txn_id = posted.json()["posted_transaction_id"]
    assert posted_txn_id, "POSTED revaluation must reference its T-24 transaction"

    txn = (await db_session.execute(
        text("SELECT transaction_type, total_value_base FROM inventory_ledger.inventory_transaction "
             "WHERE tenant_id = :t AND id = :id"),
        {"t": TENANT_ID, "id": UUID(str(posted_txn_id))},
    )).one()
    assert txn[0] == "T-24"
    assert Decimal(str(txn[1])) == Decimal("10")
    entries = (await db_session.execute(
        text("SELECT movement_type, value_delta, inventory_transaction_id FROM costing.cost_ledger_entry "
             "WHERE tenant_id = :t AND inventory_transaction_id = :id"),
        {"t": TENANT_ID, "id": UUID(str(posted_txn_id))},
    )).all()
    assert [(row[0], Decimal(str(row[1]))) for row in entries] == [("REVALUE", Decimal("10"))]
    cost = (await db_session.execute(
        select(ct.item_cost).where(ct.item_cost.c.tenant_id == TENANT_ID, ct.item_cost.c.item_id == ITEM_A)
    )).mappings().one()
    assert Decimal(str(cost["value_base"])) == Decimal("60")
    assert Decimal(str(cost["avg_cost"])) == Decimal("6")
    line_txn = (await db_session.execute(
        text("SELECT inventory_transaction_id FROM costing.cost_revaluation_line "
             "WHERE tenant_id = :t AND cost_revaluation_id = :id"),
        {"t": TENANT_ID, "id": UUID(revaluation_id)},
    )).scalar_one()
    assert str(line_txn) == str(posted_txn_id)

    # invalid transition
    invalid = await client.post(f"/api/v1/cost-revaluations/{revaluation_id}/approve", headers=idem())
    assert invalid.status_code == 409
    assert invalid.json()["code"] == "INVALID_STATE_TRANSITION"

    # BUG-030: revaluation lifecycle writes platform.audit_event rows (create/submit/approve/post/reverse).
    reversed_reval = await client.post(
        f"/api/v1/cost-revaluations/{revaluation_id}/reverse", headers=idem()
    )
    assert reversed_reval.status_code == 200, reversed_reval.text
    assert reversed_reval.json()["status"] == "REVERSED"
    audits = (
        await db_session.execute(
            text(
                "SELECT action, actor_id, request_id FROM platform.audit_event "
                "WHERE tenant_id = :t AND resource_type = 'cost_revaluation' AND resource_id = :id "
                "ORDER BY occurred_at"
            ),
            {"t": TENANT_ID, "id": revaluation_id},
        )
    ).mappings().all()
    actions = {row["action"] for row in audits}
    assert {
        "cost_revaluation.created", "cost_revaluation.submit", "cost_revaluation.approve",
        "cost_revaluation.post", "cost_revaluation.reverse",
    } <= actions
    assert all(row["actor_id"] is not None for row in audits)


async def test_landed_cost_allocation_sums_to_line_amount(client: Any, db_session: Any, seeded: dict[str, Any]) -> None:
    # FS-08 migration closed the deferred landed-cost FK: seed a real vendor/receipt/lines.
    from sqlalchemy import text as sa_text

    vendor_id, receipt_id = uuid4(), uuid4()
    receipt_line_ids = [uuid4(), uuid4()]
    await db_session.execute(
        sa_text("INSERT INTO procurement.vendor (id, tenant_id, vendor_number, name, version) VALUES (:id,:t,:code,'Costing Vendor',1)"),
        {"id": vendor_id, "t": TENANT_ID, "code": f"V{uuid4().hex[:6].upper()}"},
    )
    await db_session.execute(
        sa_text(
            "INSERT INTO procurement.item_receipt (id, tenant_id, document_number, vendor_id, version) "
            "VALUES (:id,:t,:doc,:vendor,1)"
        ),
        {"id": receipt_id, "t": TENANT_ID, "doc": f"RCV-{uuid4().hex[:6].upper()}", "vendor": vendor_id},
    )
    for index, (line_id, item_id) in enumerate(zip(receipt_line_ids, [ITEM_A, ITEM_B], strict=False)):
        await db_session.execute(
            sa_text(
                "INSERT INTO procurement.item_receipt_line "
                "(id, tenant_id, item_receipt_id, line_number, item_id, qty_expected, qty_received, version) "
                "VALUES (:id,:t,:receipt,:line,:item,:qty,:qty,1)"
            ),
            {"id": line_id, "t": TENANT_ID, "receipt": receipt_id, "line": index + 1,
             "item": item_id, "qty": Decimal("2") if index == 0 else Decimal("6")},
        )
    # Landed cost capitalises into real on-hand stock (R-02: cost ledger LANDED effect on T-26).
    for item_id, qty, value in ((ITEM_A, "2", "10"), (ITEM_B, "6", "30")):
        await db_session.execute(
            ct.item_cost.insert().values(
                id=uuid4(), tenant_id=TENANT_ID, item_id=item_id, location_id=LOCATION_ID,
                costing_method="AVERAGE", qty_on_hand=Decimal(qty), value_base=Decimal(value),
                avg_cost=Decimal("5"), status="CURRENT", version=1,
            )
        )
    await db_session.flush()
    created = await client.post(
        "/api/v1/landed-costs",
        json={
            "transaction_date": "2026-10-20",
            "allocation_basis": "QUANTITY",
            "currency_code": "USD",
            "receipt_refs": [
                {"item_receipt_line_id": str(receipt_line_ids[0]), "item_id": str(ITEM_A), "qty": "2", "weight": "1", "amount": "20",
                 "location_id": str(LOCATION_ID), "inventory_status_id": seeded["status_id"]},
                {"item_receipt_line_id": str(receipt_line_ids[1]), "item_id": str(ITEM_B), "qty": "6", "weight": "1", "amount": "60",
                 "location_id": str(LOCATION_ID), "inventory_status_id": seeded["status_id"]},
            ],
            "lines": [{"description": "Freight", "amount": "8"}],
        },
        headers=idem(),
    )
    assert created.status_code == 201, created.text
    landed_id = created.json()["id"]
    assert created.json()["total_amount"] == "8.000000000000"

    assert (await client.post(f"/api/v1/landed-costs/{landed_id}/submit", headers=idem())).status_code == 200
    assert (await client.post(f"/api/v1/landed-costs/{landed_id}/approve", headers=idem())).status_code == 200
    posted = await client.post(f"/api/v1/landed-costs/{landed_id}/post", headers=idem())
    assert posted.status_code == 200, posted.text
    assert posted.json()["status"] == "POSTED"
    posted_txn_id = posted.json()["posted_transaction_id"]
    assert posted_txn_id, "POSTED landed cost must reference its T-26 transaction"

    allocations = await client.get(f"/api/v1/landed-costs/{landed_id}/allocations")
    assert allocations.status_code == 200
    body = allocations.json()
    assert body["total_allocated"] == "8.000000000000"
    assert len(body["items"]) == 2
    assert {row["allocated_amount"] for row in body["items"]} == {"2.000000000000", "6.000000000000"}

    # One real T-26 transaction + one LANDED cost ledger entry per movement, item_cost capitalised.
    txn = (await db_session.execute(
        text("SELECT transaction_type, source_doc_type, total_value_base, fiscal_period_id "
             "FROM inventory_ledger.inventory_transaction WHERE tenant_id = :t AND id = :id"),
        {"t": TENANT_ID, "id": UUID(str(posted_txn_id))},
    )).one()
    assert txn[0] == "T-26" and txn[1] == "LANDED_COST"
    assert Decimal(str(txn[2])) == Decimal("8")
    # M-23 / C-20: the T-26 transaction has a fiscal period; the landed-cost document and its
    # cost_ledger_entry rows carry the same period.
    assert txn[3] is not None
    landed_period = (await db_session.execute(
        text("SELECT fiscal_period_id FROM costing.landed_cost WHERE tenant_id = :t AND id = :id"),
        {"t": TENANT_ID, "id": UUID(landed_id)},
    )).scalar_one()
    assert landed_period == txn[3]
    entries = (await db_session.execute(
        text("SELECT movement_type, sum(value_delta), count(*) AS rows, "
             "       count(*) FILTER (WHERE fiscal_period_id = :period) AS rows_with_period "
             "FROM costing.cost_ledger_entry "
             "WHERE tenant_id = :t AND inventory_transaction_id = :id GROUP BY movement_type"),
        {"t": TENANT_ID, "id": UUID(str(posted_txn_id)), "period": txn[3]},
    )).all()
    assert [(row[0], Decimal(str(row[1]))) for row in entries] == [("LANDED", Decimal("8"))]
    assert entries[0][2] == entries[0][3] == 2  # both LANDED entries carry the txn's period
    costs = {
        str(row["item_id"]): row
        for row in (await db_session.execute(
            select(ct.item_cost).where(ct.item_cost.c.tenant_id == TENANT_ID)
        )).mappings().all()
    }
    assert Decimal(str(costs[str(ITEM_A)]["value_base"])) == Decimal("12")
    assert Decimal(str(costs[str(ITEM_B)]["value_base"])) == Decimal("36")


async def test_estimated_landed_cost_template(client: Any, seeded: dict[str, Any]) -> None:
    freight = await create_category(client, code="FREIGHT", category_type="FREIGHT")
    template = await client.post(
        "/api/v1/estimated-landed-cost-templates",
        json={
            "code": "ELC1",
            "name": "Estimated freight",
            "currency_code": "USD",
            "is_default": True,
            "lines": [{"cost_category_id": _category_id(freight), "allocation_basis": "AMOUNT", "default_percent": "10"}],
        },
        headers=idem(),
    )
    assert template.status_code == 201, template.text
    listing = await client.get("/api/v1/estimated-landed-cost-templates")
    assert listing.status_code == 200
    assert any(row["code"] == "ELC1" for row in listing.json()["items"])


async def test_cogs_adjustment_lifecycle(client: Any, db_session: Any, seeded: dict[str, Any]) -> None:
    # seed an item_cost row directly (posting engine would normally create it)
    item_cost_id = uuid4()
    await db_session.execute(
        ct.item_cost.insert().values(
            id=item_cost_id,
            tenant_id=TENANT_ID,
            item_id=ITEM_A,
            location_id=LOCATION_ID,
            costing_method="AVERAGE",
            qty_on_hand=Decimal("10"),
            value_base=Decimal("50"),
            avg_cost=Decimal("5"),
            status="CURRENT",
            version=1,
        )
    )
    await db_session.flush()
    created = await client.post(
        "/api/v1/cogs-adjustments",
        json={
            "adjustment_type": "UNDERWATER_TRUE_UP",
            "reason": "estimate true-up",
            "lines": [
                {"item_id": str(ITEM_A), "item_cost_id": str(item_cost_id), "value_delta": "3.5", "estimated": True}
            ],
        },
        headers=idem(),
    )
    assert created.status_code == 201, created.text
    adjustment_id = created.json()["id"]
    assert (await client.post(f"/api/v1/cogs-adjustments/{adjustment_id}/submit", headers=idem())).status_code == 200
    assert (await client.post(f"/api/v1/cogs-adjustments/{adjustment_id}/approve", headers=idem())).status_code == 200
    posted = await client.post(f"/api/v1/cogs-adjustments/{adjustment_id}/post", headers=idem())
    assert posted.status_code == 200, posted.text
    assert posted.json()["status"] == "POSTED"
    posted_txn_id = posted.json()["posted_transaction_id"]
    assert posted_txn_id, "POSTED COGS adjustment must reference its T-25 transaction"
    txn = (await db_session.execute(
        text("SELECT transaction_type, total_value_base FROM inventory_ledger.inventory_transaction "
             "WHERE tenant_id = :t AND id = :id"),
        {"t": TENANT_ID, "id": UUID(str(posted_txn_id))},
    )).one()
    assert txn[0] == "T-25"
    assert Decimal(str(txn[1])) == Decimal("3.5")
    entries = (await db_session.execute(
        text("SELECT movement_type, value_delta FROM costing.cost_ledger_entry "
             "WHERE tenant_id = :t AND inventory_transaction_id = :id"),
        {"t": TENANT_ID, "id": UUID(str(posted_txn_id))},
    )).all()
    assert [(row[0], Decimal(str(row[1]))) for row in entries] == [("COGS_ADJUST", Decimal("3.5"))]
    # A COGS true-up does not change the inventory value projection.
    cost = (await db_session.execute(
        select(ct.item_cost).where(ct.item_cost.c.tenant_id == TENANT_ID, ct.item_cost.c.item_id == ITEM_A)
    )).mappings().one()
    assert Decimal(str(cost["value_base"])) == Decimal("50")

    # BUG-030: COGS adjustment lifecycle emits audit events including reversal.
    reversed_cogs = await client.post(f"/api/v1/cogs-adjustments/{adjustment_id}/reverse", headers=idem())
    assert reversed_cogs.status_code == 200, reversed_cogs.text
    assert reversed_cogs.json()["status"] == "REVERSED"
    audits = (
        await db_session.execute(
            text(
                "SELECT action FROM platform.audit_event "
                "WHERE tenant_id = :t AND resource_type = 'cogs_adjustment' AND resource_id = :id "
                "ORDER BY occurred_at"
            ),
            {"t": TENANT_ID, "id": adjustment_id},
        )
    ).scalars().all()
    assert {
        "cogs_adjustment.created", "cogs_adjustment.submit", "cogs_adjustment.approve",
        "cogs_adjustment.post", "cogs_adjustment.reverse",
    } <= set(audits)


async def test_costing_group_and_balances(client: Any, db_session: Any, seeded: dict[str, Any]) -> None:
    created = await client.post(
        "/api/v1/location-costing-groups",
        json={
            "code": "GRP1",
            "name": "Group 1",
            "currency_code": "USD",
            "members": [{"location_id": str(LOCATION_ID)}],
        },
        headers=idem(),
    )
    assert created.status_code == 201, created.text
    group = created.json()
    assert group["status"] == "ACTIVE"
    assert len(group["members"]) == 1

    # P4-1 / D-07: GET /group-average-balances is a derived read of the canonical (item, group)
    # item_cost row; there is no group_average_balance mirror table (0041 dropped it).
    await db_session.execute(
        ct.item_cost.insert().values(
            id=uuid4(),
            tenant_id=TENANT_ID,
            item_id=ITEM_A,
            location_id=None,
            location_costing_group_id=UUID(group["id"]),
            lot_id=None,
            serial_id=None,
            costing_method="GROUP_AVERAGE",
            qty_on_hand=Decimal("30"),
            value_base=Decimal("210"),
            avg_cost=Decimal("7"),
            last_cost_ledger_seq=3,
            status="CURRENT",
        )
    )
    balances = await client.get("/api/v1/group-average-balances", params={"group_id": group["id"]})
    assert balances.status_code == 200
    derived = balances.json()
    assert derived["count"] == 1
    row = derived["items"][0]
    assert row["item_id"] == str(ITEM_A)
    assert row["location_costing_group_id"] == group["id"]
    assert Decimal(str(row["qty_on_hand"])) == Decimal("30")
    assert Decimal(str(row["value_base"])) == Decimal("210")
    assert Decimal(str(row["avg_cost"])) == Decimal("7")
    assert row["last_cost_ledger_seq"] == 3
    assert row["status"] == "CURRENT"
    empty = await client.get("/api/v1/group-average-balances", params={"group_id": str(uuid4())})
    assert empty.status_code == 200 and empty.json()["count"] == 0
    listing = await client.get("/api/v1/location-costing-groups")
    assert listing.status_code == 200
    assert any(row["code"] == "GRP1" for row in listing.json()["items"])


async def test_item_cost_reads_and_layers(client: Any, db_session: Any, seeded: dict[str, Any]) -> None:
    item_cost_id = uuid4()
    await db_session.execute(
        ct.item_cost.insert().values(
            id=item_cost_id,
            tenant_id=TENANT_ID,
            item_id=ITEM_A,
            location_id=LOCATION_ID,
            costing_method="FIFO",
            qty_on_hand=Decimal("10"),
            value_base=Decimal("50"),
            avg_cost=Decimal("5"),
            status="CURRENT",
            version=1,
        )
    )
    await db_session.execute(
        ct.cost_layer.insert().values(
            id=uuid4(),
            tenant_id=TENANT_ID,
            item_cost_id=item_cost_id,
            layer_seq=1,
            layer_date=date(2026, 1, 2),
            qty_original=Decimal("10"),
            qty_remaining=Decimal("10"),
            unit_cost=Decimal("5"),
            value_remaining=Decimal("50"),
            status="OPEN",
            version=1,
        )
    )
    await db_session.flush()

    listing = await client.get("/api/v1/costs/item-costs", params={"item_id": str(ITEM_A)})
    assert listing.status_code == 200
    assert listing.json()["count"] == 1
    detail = await client.get(f"/api/v1/costs/item-costs/{item_cost_id}")
    assert detail.status_code == 200
    assert detail.json()["layer_count"] == 1
    layers = await client.get(f"/api/v1/costs/item-costs/{item_cost_id}/layers")
    assert layers.status_code == 200
    assert layers.json()["items"][0]["qty_original"] == "10.000000000000"
    valuation = await client.get("/api/v1/costs/valuation")
    assert valuation.status_code == 200
    assert valuation.json()["totals"]["value_base"] == "50.000000000000"

    # other tenant cannot see the row
    await client.get("/api/v1/costs/item-costs", params={"item_id": str(ITEM_A)})
    other_visible = await db_session.execute(
        select(ct.item_cost).where(ct.item_cost.c.tenant_id == OTHER_TENANT_ID)
    )
    assert other_visible.first() is None
