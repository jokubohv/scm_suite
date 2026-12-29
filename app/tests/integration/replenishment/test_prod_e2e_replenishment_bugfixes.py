"""Regression tests for production E2E bug fixes in replenishment/planning."""

from __future__ import annotations

from decimal import Decimal
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.modules.item_master import tables as item_tables
from app.tests.integration.replenishment.conftest import (
    ITEM_A,
    ITEM_B,
    LOCATION_ID,
    TENANT_ID,
    idem,
)

pytestmark = pytest.mark.integration


async def test_duplicate_planning_rule_code_is_409(client: Any) -> None:
    """BUG-036: duplicate planning rule code returns 409 conflict, not a DB 500."""
    body = {"code": "DUP-RULE", "name": "Duplicate Rule"}
    first = await client.post("/api/v1/planning-rules", json=body, headers=idem())
    assert first.status_code == 201, first.text
    duplicate = await client.post("/api/v1/planning-rules", json=body, headers=idem())
    assert duplicate.status_code == 409, duplicate.text
    assert duplicate.json()["code"] == "DUPLICATE_DOCUMENT"
    listed = await client.get("/api/v1/planning-rules")
    assert listed.status_code == 200
    assert [row["code"] for row in listed.json()["items"]].count("DUP-RULE") == 1


async def test_demand_history_invalid_source_is_422_no_rows(client: Any) -> None:
    """BUG-036: invalid demand-history source is a 422 validation error (no partial write)."""
    bad = await client.post(
        "/api/v1/demand-history",
        json={
            "rows": [{
                "item_id": str(ITEM_A), "location_id": str(LOCATION_ID),
                "bucket_date": "2026-10-10", "qty": "5", "source": "MANUAL",
            }]
        },
        headers=idem(),
    )
    assert bad.status_code == 422, bad.text
    assert bad.json()["code"] == "VALIDATION_FAILED"
    listed = await client.get("/api/v1/demand-history", params={"item_id": str(ITEM_A)})
    assert listed.status_code == 200
    assert listed.json()["items"] == []

    # A valid source is still accepted and persisted.
    good = await client.post(
        "/api/v1/demand-history",
        json={
            "rows": [{
                "item_id": str(ITEM_A), "location_id": str(LOCATION_ID),
                "bucket_date": "2026-10-10", "qty": "5", "source": "SALES_ISSUE",
            }]
        },
        headers=idem(),
    )
    assert good.status_code == 201, good.text
    assert good.json()["accepted_count"] == 1


async def test_atp_non_numeric_qty_is_422(client: Any) -> None:
    """BUG-036: GET /atp?qty=abc is a 422 validation error, not a 500."""
    bad = await client.get(
        "/api/v1/atp",
        params={"item_id": str(ITEM_A), "location_id": str(LOCATION_ID), "qty": "abc"},
    )
    assert bad.status_code == 422, bad.text
    assert bad.json()["code"] == "VALIDATION_FAILED"
    # Valid qty still works.
    ok = await client.get(
        "/api/v1/atp",
        params={"item_id": str(ITEM_A), "location_id": str(LOCATION_ID), "qty": "5"},
    )
    assert ok.status_code == 200, ok.text


async def test_aim_classification_honours_per_item_auto_calculate_planning(
    client: Any, db_session: Any, seeded: dict[str, Any]
) -> None:
    """BUG-015: per-item auto_calculate_planning=false classifies SKIP_MANUAL and apply ignores it."""
    await db_session.execute(
        item_tables.item_location.insert().values(
            tenant_id=TENANT_ID,
            item_id=ITEM_A,
            location_id=LOCATION_ID,
            is_preferred=False,
            reorder_point=Decimal("10"),
            preferred_stock_level=Decimal("50"),
            safety_stock=Decimal("5"),
            lead_time_days=7,
            seasonal_demand=Decimal("0"),
            auto_calculate_planning=False,
            is_consigned_allowed=False,
            version=1,
        )
    )
    await db_session.execute(
        item_tables.item_location.insert().values(
            tenant_id=TENANT_ID,
            item_id=ITEM_B,
            location_id=LOCATION_ID,
            is_preferred=False,
            reorder_point=Decimal("10"),
            preferred_stock_level=Decimal("50"),
            safety_stock=Decimal("5"),
            lead_time_days=7,
            seasonal_demand=Decimal("0"),
            auto_calculate_planning=True,
            is_consigned_allowed=False,
            version=1,
        )
    )
    await db_session.flush()
    created = await client.post(
        "/api/v1/replenishment-calculations",
        json={
            "calculation_day": "2026-10-23",
            "scope": {"items": [seeded["item_a"], seeded["item_b"]], "locations": [seeded["location_id"]]},
        },
        headers=idem(),
    )
    assert created.status_code == 201, created.text
    calculation_id = created.json()["id"]
    lines = await client.get(f"/api/v1/replenishment-calculations/{calculation_id}/lines")
    assert lines.status_code == 200, lines.text
    by_item = {row["item_id"]: row for row in lines.json()["items"]}
    assert by_item[seeded["item_a"]]["action"] == "SKIP_MANUAL"
    # ITEM_B has per-item auto_calculate_planning=true -> APPLY (so apply succeeds for it).
    assert by_item[seeded["item_b"]]["action"] == "APPLY"

    applied = await client.post(
        f"/api/v1/replenishment-calculations/{calculation_id}/apply", json={"dry_run": False}, headers=idem()
    )
    assert applied.status_code == 200, applied.text
    assert applied.json()["applied_count"] == 1
    # The SKIP_MANUAL item was not updated by apply.
    row = (
        await db_session.execute(
            select(item_tables.item_location).where(
                item_tables.item_location.c.tenant_id == TENANT_ID,
                item_tables.item_location.c.item_id == ITEM_A,
                item_tables.item_location.c.location_id == LOCATION_ID,
            )
        )
    ).mappings().one()
    assert row["reorder_point"] == Decimal("10")
    assert row["auto_calculate_planning"] is False


async def test_atp_query_honours_begin_qty_on_hand_cover(client: Any, seeded: dict[str, Any]) -> None:
    """BUG-016: ATP query seeds cumulative from the projection begin_qty (on-hand 10 covers qty 5)."""
    rebuilt = await client.post(
        "/api/v1/atp/rebuild",
        json={"as_of": "2026-10-23", "scope": {"items": [seeded["item_a"]], "locations": [seeded["location_id"]]}},
        headers=idem(),
    )
    assert rebuilt.status_code == 202, rebuilt.text
    assert rebuilt.json()["rebuilt_count"] >= 1

    covered = await client.get(
        "/api/v1/atp",
        params={"item_id": seeded["item_a"], "location_id": seeded["location_id"], "qty": "5"},
    )
    assert covered.status_code == 200, covered.text
    body = covered.json()
    assert body["can_meet"] is True
    assert body["earliest_date"] == "2026-10-23"
    assert body["buckets"]
    assert Decimal(str(body["buckets"][0]["begin_qty"])) == Decimal("10")
    assert Decimal(str(body["buckets"][0]["projected_available"])) == Decimal("10")

    insufficient = await client.get(
        "/api/v1/atp",
        params={"item_id": seeded["item_a"], "location_id": seeded["location_id"], "qty": "15"},
    )
    assert insufficient.status_code == 200, insufficient.text
    assert insufficient.json()["can_meet"] is False
    assert insufficient.json()["earliest_date"] is None


async def test_distribution_category_members_create_and_replace(client: Any, seeded: dict[str, Any]) -> None:
    """BUG-018: composite-key distribution_category_member inserts work for create and replace."""
    created = await client.post(
        "/api/v1/distribution-categories",
        json={"code": f"DC-{uuid4().hex[:6]}", "name": "Distribution Category", "items": [seeded["item_a"]]},
        headers=idem(),
    )
    assert created.status_code == 201, created.text
    category_id = created.json()["id"]
    replaced = await client.put(
        f"/api/v1/distribution-categories/{category_id}/members",
        json={"items": [seeded["item_a"], seeded["item_b"]]},
        headers=idem(),
    )
    assert replaced.status_code == 200, replaced.text
    assert replaced.json()["count"] == 2
    assert set(replaced.json()["item_ids"]) == {seeded["item_a"], seeded["item_b"]}
    listed = await client.get("/api/v1/distribution-categories")
    assert listed.status_code == 200, listed.text
    assert any(row["id"] == category_id for row in listed.json()["items"])


async def test_reorder_reminders_count_matches_items(client: Any, seeded: dict[str, Any]) -> None:
    """BUG-041: reorder-reminders envelope count equals len(items) and includes the below-ROP item."""
    created = await client.post(
        "/api/v1/replenishment-calculations",
        json={
            "calculation_day": "2026-10-23",
            "scope": {"items": [seeded["item_a"], seeded["item_b"]], "locations": [seeded["location_id"]]},
        },
        headers=idem(),
    )
    assert created.status_code == 201, created.text
    reminders = await client.get("/api/v1/replenishment/reorder-reminders")
    assert reminders.status_code == 200, reminders.text
    body = reminders.json()
    assert body["count"] == len(body["items"])
    assert body["items"], "expected at least ITEM_B (0 on hand) below its reorder point"
    assert seeded["item_b"] in {row["item_id"] for row in body["items"]}
