"""BUG-036 regression: manufacturing invalid inputs return 4xx problem+json (never 500)."""

from __future__ import annotations

from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import func, select

from app.modules.manufacturing import tables as mfg_tables

pytestmark = pytest.mark.integration


async def test_work_center_missing_required_fields_is_422(client: Any, world: dict[str, Any]) -> None:
    headers = world["headers"]
    missing_code = await client.post("/api/v1/work-centers", json={"name": "No Code"}, headers=headers)
    assert missing_code.status_code in {400, 422}, missing_code.text
    assert missing_code.json()["code"] == "VALIDATION_FAILED"
    missing_name = await client.post("/api/v1/work-centers", json={"code": "WC-NONAME"}, headers=headers)
    assert missing_name.status_code in {400, 422}, missing_name.text
    assert missing_name.json()["code"] == "VALIDATION_FAILED"
    # No partial row exists for either failed request.
    listed = await client.get("/api/v1/work-centers", headers=headers)
    codes = {row["code"] for row in listed.json()["items"]}
    assert "WC-NONAME" not in codes
    assert all(row["code"] for row in listed.json()["items"])


async def test_bom_component_unknown_item_and_non_positive_qty_rejected(client: Any, world: dict[str, Any]) -> None:
    headers = world["headers"]
    bom = await client.post(
        "/api/v1/boms",
        json={"assembly_item_id": str(world["assembly_item_id"]), "bom_code": "NEG-BOM", "name": "Neg BOM"},
        headers=headers,
    )
    assert bom.status_code == 201, bom.text
    bom_id = bom.json()["bom"]["id"]
    revision = await client.post(
        f"/api/v1/boms/{bom_id}/revisions",
        json={"revision_code": "R1", "effective_from": "2020-01-01"},
        headers=headers,
    )
    assert revision.status_code == 201, revision.text
    revision_id = revision.json()["revision"]["id"]
    base = {"line_number": 1, "uom_id": str(world["uom_id"])}

    unknown = await client.post(
        f"/api/v1/bom-revisions/{revision_id}/components",
        json={**base, "component_item_id": str(uuid4()), "qty_per": "1"},
        headers=headers,
    )
    assert unknown.status_code == 404, unknown.text
    assert unknown.json()["code"] == "NOT_FOUND"
    for qty in ("0", "-2"):
        bad_qty = await client.post(
            f"/api/v1/bom-revisions/{revision_id}/components",
            json={**base, "component_item_id": str(world["component_item_id"]), "qty_per": qty},
            headers=headers,
        )
        assert bad_qty.status_code == 422, (qty, bad_qty.text)
        assert bad_qty.json()["code"] == "VALIDATION_FAILED"
    components = await client.get(f"/api/v1/bom-revisions/{revision_id}/components", headers=headers)
    assert components.status_code == 200
    assert components.json()["items"] == []


async def test_routing_step_unknown_work_center_and_duplicate_sequence_rejected(
    client: Any, world: dict[str, Any], db_session: Any
) -> None:
    headers = world["headers"]
    work_center = await client.post(
        "/api/v1/work-centers",
        json={
            "code": "RT-WC", "name": "Routing WC", "location_id": str(world["location_id"]),
            "capacity_hours_per_day": "8",
        },
        headers=headers,
    )
    assert work_center.status_code == 201, work_center.text
    work_center_id = work_center.json()["work_center"]["id"]
    routing = await client.post(
        "/api/v1/routings",
        json={
            "item_id": str(world["assembly_item_master_id"]), "routing_code": "RT-NEG",
            "name": "Routing Neg", "effective_from": "2020-01-01",
        },
        headers=headers,
    )
    assert routing.status_code == 201, routing.text
    routing_id = routing.json()["routing"]["id"]

    unknown_wc = await client.post(
        f"/api/v1/routings/{routing_id}/steps",
        json={"sequence": 10, "operation_code": "OP10", "work_center_id": str(uuid4())},
        headers=headers,
    )
    assert unknown_wc.status_code == 404, unknown_wc.text
    assert unknown_wc.json()["code"] == "NOT_FOUND"

    first = await client.post(
        f"/api/v1/routings/{routing_id}/steps",
        json={"sequence": 10, "operation_code": "OP10", "work_center_id": work_center_id},
        headers=headers,
    )
    assert first.status_code == 201, first.text
    duplicate = await client.post(
        f"/api/v1/routings/{routing_id}/steps",
        json={"sequence": 10, "operation_code": "OP10B", "work_center_id": work_center_id},
        headers=headers,
    )
    assert duplicate.status_code == 409, duplicate.text
    assert duplicate.json()["code"] == "DUPLICATE_DOCUMENT"
    step_count = await db_session.scalar(
        select(func.count()).select_from(mfg_tables.routing_step).where(
            mfg_tables.routing_step.c.tenant_id == world["tenant_id"],
            mfg_tables.routing_step.c.routing_id == routing_id,
        )
    )
    assert step_count == 1


async def test_assembly_build_unknown_location_is_4xx(client: Any, world: dict[str, Any]) -> None:
    headers = world["headers"]
    bad = await client.post(
        "/api/v1/assembly-builds",
        json={
            "assembly_item_id": str(world["assembly_item_id"]),
            "qty_built": "1",
            "location_id": str(uuid4()),
        },
        headers=headers,
    )
    assert bad.status_code == 404, bad.text
    assert bad.json()["code"] == "NOT_FOUND"
    builds = await client.get("/api/v1/assembly-builds", headers=headers)
    assert builds.status_code == 200
    assert builds.json()["items"] == []
