"""FS-09 If-Match optimistic-concurrency enforcement on manufacturing PATCH routes.

Covers representative core master-data/work-order + compatibility/condition-code resources:
GET ETag round trip and version increment, stale 412 ``STALE_VERSION`` with no mutation/
audit/outbox write, malformed/conflicting preconditions 422 ``PRECONDITION_INVALID``, and
absent-header behaviour preserved.
"""

from __future__ import annotations

from datetime import date
from typing import Any

import pytest
from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.routers.manufacturing.router import (
    Body,
    patch_assemblies_id_alias,
    patch_manufacturing_compat_attributes_id_alias,
)

pytestmark = pytest.mark.integration

TODAY = date.today().isoformat()


def _headers(world: dict[str, Any], **extra: str) -> dict[str, str]:
    return {**world["headers"], **extra}


async def _get_with_etag(client: Any, path: str, world: dict[str, Any]) -> Any:
    response = await client.get(path, headers=world["headers"])
    assert response.status_code == 200, (path, response.text)
    return response


async def _audit_counts(db_session: AsyncSession, tenant_id: Any) -> tuple[int, int]:
    outbox = (
        await db_session.execute(
            text("SELECT count(*) FROM platform.outbox_event WHERE tenant_id = :tenant_id"),
            {"tenant_id": tenant_id},
        )
    ).scalar_one()
    audit = (
        await db_session.execute(
            text("SELECT count(*) FROM platform.audit_event WHERE tenant_id = :tenant_id"),
            {"tenant_id": tenant_id},
        )
    ).scalar_one()
    return int(outbox), int(audit)


async def _active_bom(client: Any, world: dict[str, Any], code: str) -> str:
    headers = world["headers"]
    bom = await client.post(
        "/api/v1/boms",
        json={"assembly_item_id": str(world["assembly_item_id"]), "bom_code": code, "name": code},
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
    component = await client.post(
        f"/api/v1/bom-revisions/{revision_id}/components",
        json={
            "line_number": 1,
            "component_item_id": str(world["component_item_id"]),
            "qty_per": "2",
            "uom_id": str(world["uom_id"]),
        },
        headers=headers,
    )
    assert component.status_code == 201, component.text
    assert (await client.post(f"/api/v1/boms/{bom_id}/activate", headers=headers)).status_code == 200
    assert (await client.post(f"/api/v1/bom-revisions/{revision_id}/activate", headers=headers)).status_code == 200
    return bom_id


async def _routing_with_step(client: Any, world: dict[str, Any], code: str) -> dict[str, Any]:
    headers = world["headers"]
    work_center = await client.post(
        "/api/v1/work-centers",
        json={
            "code": f"{code}-WC",
            "name": f"{code} WC",
            "location_id": str(world["location_id"]),
            "capacity_hours_per_day": "8",
        },
        headers=headers,
    )
    assert work_center.status_code == 201, work_center.text
    work_center_id = work_center.json()["work_center"]["id"]
    routing = await client.post(
        "/api/v1/routings",
        json={
            "item_id": str(world["assembly_item_master_id"]),
            "routing_code": f"{code}-RT",
            "name": f"{code} Routing",
            "effective_from": "2020-01-01",
        },
        headers=headers,
    )
    assert routing.status_code == 201, routing.text
    routing_id = routing.json()["routing"]["id"]
    step = await client.post(
        f"/api/v1/routings/{routing_id}/steps",
        json={"sequence": 10, "operation_code": "OP10", "work_center_id": work_center_id},
        headers=headers,
    )
    assert step.status_code == 201, step.text
    return {
        "work_center_id": work_center_id,
        "routing_id": routing_id,
        "step_id": step.json()["step"]["id"],
    }


async def test_assembly_if_match_round_trip_stale_no_write_and_malformed(
    client: Any, world: dict[str, Any], db_session: AsyncSession
) -> None:
    headers = world["headers"]
    path = f"/api/v1/assemblies/{world['assembly_item_id']}"
    detail = await _get_with_etag(client, path, world)
    assert detail.json()["version"] == detail.json()["assembly"]["version"] == 1
    assert detail.headers["etag"] == '"1"'

    patched = await client.patch(
        path,
        json={"backflush_default": True},
        headers=_headers(world, **{"If-Match": detail.headers["etag"]}),
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["assembly"]["version"] == 2
    assert patched.json()["assembly"]["backflush_default"] is True

    refreshed = await _get_with_etag(client, path, world)
    assert refreshed.json()["version"] == 2
    assert refreshed.headers["etag"] == '"2"'

    # Weak quoted ETags are tolerated.
    weak = await client.patch(
        path,
        json={"backflush_default": False},
        headers=_headers(world, **{"If-Match": f'W/{refreshed.headers["etag"]}'}),
    )
    assert weak.status_code == 200, weak.text
    assert weak.json()["assembly"]["version"] == 3

    # Stale precondition: 412, no row mutation, no audit/outbox writes.
    row_sql = text(
        "SELECT version, backflush_default, updated_at FROM manufacturing.assembly_item "
        "WHERE tenant_id = :tenant_id AND id = :id"
    )
    params = {"tenant_id": world["tenant_id"], "id": world["assembly_item_id"]}
    before_row = tuple((await db_session.execute(row_sql, params)).one())
    before_counts = await _audit_counts(db_session, world["tenant_id"])
    stale = await client.patch(
        path,
        json={"backflush_default": True},
        headers=_headers(world, **{"If-Match": detail.headers["etag"]}),
    )
    assert stale.status_code == 412, stale.text
    assert stale.json()["code"] == "STALE_VERSION"
    after_row = tuple((await db_session.execute(row_sql, params)).one())
    assert after_row == before_row
    assert await _audit_counts(db_session, world["tenant_id"]) == before_counts

    # Body version conflicting with If-Match is 422 (and writes nothing).
    latest = await _get_with_etag(client, path, world)
    mismatch = await client.patch(
        path,
        json={"version": 99, "backflush_default": False},
        headers=_headers(world, **{"If-Match": latest.headers["etag"]}),
    )
    assert mismatch.status_code == 422, mismatch.text
    assert mismatch.json()["code"] == "PRECONDITION_INVALID"
    still = await _get_with_etag(client, path, world)
    assert still.json()["version"] == 3
    assert still.json()["assembly"]["backflush_default"] is False

    # Matching body version is accepted.
    matching = await client.patch(
        path,
        json={"version": 3, "backflush_default": True},
        headers=_headers(world, **{"If-Match": latest.headers["etag"]}),
    )
    assert matching.status_code == 200, matching.text
    assert matching.json()["assembly"]["version"] == 4

    # Malformed preconditions are 422 without mutation.
    before_malformed = await _get_with_etag(client, path, world)
    for bad in ("abc", "0", "-1", "1.5", "*", '""'):
        malformed = await client.patch(
            path,
            json={"backflush_default": False},
            headers=_headers(world, **{"If-Match": bad}),
        )
        assert malformed.status_code == 422, (bad, malformed.text)
        assert malformed.json()["code"] == "PRECONDITION_INVALID"
    check = await _get_with_etag(client, path, world)
    assert check.json()["version"] == 4 == before_malformed.json()["version"]

    # Absent header preserves existing (unconditional) behaviour.
    absent = await client.patch(path, json={"backflush_default": False}, headers=headers)
    assert absent.status_code == 200, absent.text
    assert absent.json()["assembly"]["version"] == 5
    assert absent.json()["assembly"]["backflush_default"] is False


async def test_bom_revision_and_component_if_match(client: Any, world: dict[str, Any]) -> None:
    headers = world["headers"]
    created = await client.post(
        "/api/v1/boms",
        json={
            "assembly_item_id": str(world["assembly_item_id"]),
            "bom_code": "IFMATCH-BOM",
            "name": "IfMatch BOM",
        },
        headers=headers,
    )
    assert created.status_code == 201, created.text
    bom_id = created.json()["bom"]["id"]

    bom_detail = await _get_with_etag(client, f"/api/v1/boms/{bom_id}", world)
    assert bom_detail.json()["version"] == bom_detail.json()["bom"]["version"] == 1
    assert bom_detail.headers["etag"] == '"1"'
    bom_patch = await client.patch(
        f"/api/v1/boms/{bom_id}",
        json={"name": "IfMatch BOM v2"},
        headers=_headers(world, **{"If-Match": bom_detail.headers["etag"]}),
    )
    assert bom_patch.status_code == 200, bom_patch.text
    assert bom_patch.json()["bom"]["version"] == 2
    bom_stale = await client.patch(
        f"/api/v1/boms/{bom_id}",
        json={"name": "Stale BOM name"},
        headers=_headers(world, **{"If-Match": bom_detail.headers["etag"]}),
    )
    assert bom_stale.status_code == 412, bom_stale.text
    assert bom_stale.json()["code"] == "STALE_VERSION"
    assert (await _get_with_etag(client, f"/api/v1/boms/{bom_id}", world)).json()["bom"]["name"] == "IfMatch BOM v2"

    revision = await client.post(
        f"/api/v1/boms/{bom_id}/revisions",
        json={"revision_code": "R1", "effective_from": "2020-01-01"},
        headers=headers,
    )
    assert revision.status_code == 201, revision.text
    revision_id = revision.json()["revision"]["id"]
    rev_detail = await _get_with_etag(client, f"/api/v1/bom-revisions/{revision_id}", world)
    assert rev_detail.json()["version"] == rev_detail.json()["revision"]["version"] == 1
    assert rev_detail.headers["etag"] == '"1"'
    rev_patch = await client.patch(
        f"/api/v1/bom-revisions/{revision_id}",
        json={"notes": "revision v2"},
        headers=_headers(world, **{"If-Match": '"1"'}),
    )
    assert rev_patch.status_code == 200, rev_patch.text
    assert rev_patch.json()["revision"]["version"] == 2
    rev_stale = await client.patch(
        f"/api/v1/bom-revisions/{revision_id}",
        json={"notes": "stale notes"},
        headers=_headers(world, **{"If-Match": '"1"'}),
    )
    assert rev_stale.status_code == 412, rev_stale.text
    assert rev_stale.json()["code"] == "STALE_VERSION"

    component = await client.post(
        f"/api/v1/bom-revisions/{revision_id}/components",
        json={
            "line_number": 1,
            "component_item_id": str(world["component_item_id"]),
            "qty_per": "2",
            "uom_id": str(world["uom_id"]),
        },
        headers=headers,
    )
    assert component.status_code == 201, component.text
    component_id = component.json()["component"]["id"]
    listed = await client.get(f"/api/v1/bom-revisions/{revision_id}/components", headers=headers)
    assert listed.status_code == 200, listed.text
    component_map = {item["id"]: item for item in listed.json()["items"]}
    assert component_map[component_id]["version"] == 1
    component_path = f"/api/v1/bom-components/{component_id}"
    patched = await client.patch(
        component_path,
        json={"qty_per": "3"},
        headers=_headers(world, **{"If-Match": str(component_map[component_id]["version"])}),
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["component"]["version"] == 2
    stale = await client.patch(
        component_path,
        json={"qty_per": "4"},
        headers=_headers(world, **{"If-Match": "1"}),
    )
    assert stale.status_code == 412, stale.text
    assert stale.json()["code"] == "STALE_VERSION"


async def test_routing_work_center_step_and_charge_if_match(client: Any, world: dict[str, Any]) -> None:
    headers = world["headers"]
    work_center = await client.post(
        "/api/v1/work-centers",
        json={
            "code": "IFMATCH-WC",
            "name": "IfMatch WC",
            "location_id": str(world["location_id"]),
            "capacity_hours_per_day": "8",
        },
        headers=headers,
    )
    assert work_center.status_code == 201, work_center.text
    work_center_id = work_center.json()["work_center"]["id"]
    centers = await client.get("/api/v1/work-centers", headers=headers)
    assert centers.status_code == 200
    center_map = {item["id"]: item for item in centers.json()["items"]}
    assert center_map[work_center_id]["version"] == 1
    wc_patch = await client.patch(
        f"/api/v1/work-centers/{work_center_id}",
        json={"name": "IfMatch WC v2"},
        headers=_headers(world, **{"If-Match": str(center_map[work_center_id]["version"])}),
    )
    assert wc_patch.status_code == 200, wc_patch.text
    assert wc_patch.json()["work_center"]["version"] == 2
    wc_stale = await client.patch(
        f"/api/v1/work-centers/{work_center_id}",
        json={"name": "stale"},
        headers=_headers(world, **{"If-Match": "1"}),
    )
    assert wc_stale.status_code == 412, wc_stale.text
    assert wc_stale.json()["code"] == "STALE_VERSION"

    routing = await client.post(
        "/api/v1/routings",
        json={
            "item_id": str(world["assembly_item_master_id"]),
            "routing_code": "IFMATCH-RT",
            "name": "IfMatch Routing",
            "effective_from": "2020-01-01",
        },
        headers=headers,
    )
    assert routing.status_code == 201, routing.text
    routing_id = routing.json()["routing"]["id"]
    routing_detail = await _get_with_etag(client, f"/api/v1/routings/{routing_id}", world)
    assert routing_detail.json()["version"] == routing_detail.json()["routing"]["version"] == 1
    assert routing_detail.headers["etag"] == '"1"'
    routing_patch = await client.patch(
        f"/api/v1/routings/{routing_id}",
        json={"name": "IfMatch Routing v2"},
        headers=_headers(world, **{"If-Match": routing_detail.headers["etag"]}),
    )
    assert routing_patch.status_code == 200, routing_patch.text
    assert routing_patch.json()["routing"]["version"] == 2
    routing_stale = await client.patch(
        f"/api/v1/routings/{routing_id}",
        json={"name": "stale routing"},
        headers=_headers(world, **{"If-Match": '"1"'}),
    )
    assert routing_stale.status_code == 412, routing_stale.text
    assert routing_stale.json()["code"] == "STALE_VERSION"

    step = await client.post(
        f"/api/v1/routings/{routing_id}/steps",
        json={"sequence": 10, "operation_code": "OP10", "work_center_id": work_center_id},
        headers=headers,
    )
    assert step.status_code == 201, step.text
    step_id = step.json()["step"]["id"]
    routing_with_steps = await _get_with_etag(client, f"/api/v1/routings/{routing_id}", world)
    step_versions = {item["id"]: item["version"] for item in routing_with_steps.json()["routing"]["steps"]}
    assert step_versions[step_id] == 1
    step_path = f"/api/v1/routing-steps/{step_id}"
    step_patch = await client.patch(
        step_path,
        json={"description": "Step v2"},
        headers=_headers(world, **{"If-Match": str(step_versions[step_id])}),
    )
    assert step_patch.status_code == 200, step_patch.text
    assert step_patch.json()["step"]["version"] == 2
    step_stale = await client.patch(
        step_path,
        json={"description": "stale step"},
        headers=_headers(world, **{"If-Match": "1"}),
    )
    assert step_stale.status_code == 412, step_stale.text
    assert step_stale.json()["code"] == "STALE_VERSION"

    charge = await client.post(
        f"/api/v1/routing-steps/{step_id}/charges",
        json={
            "charge_item_id": str(world["component_item_id"]),
            "cost_category_id": str(world["cost_category_id"]),
            "rate": "5",
            "rate_uom": "HOUR",
        },
        headers=headers,
    )
    assert charge.status_code == 201, charge.text
    charge_body = charge.json()["charge"]
    assert charge_body["version"] == 1
    charge_patch = await client.patch(
        f"/api/v1/routing-step-charges/{charge_body['id']}",
        json={"rate": "7"},
        headers=_headers(world, **{"If-Match": str(charge_body["version"])}),
    )
    assert charge_patch.status_code == 200, charge_patch.text
    assert charge_patch.json()["charge"]["version"] == 2
    charge_stale = await client.patch(
        f"/api/v1/routing-step-charges/{charge_body['id']}",
        json={"rate": "9"},
        headers=_headers(world, **{"If-Match": "1"}),
    )
    assert charge_stale.status_code == 412, charge_stale.text
    assert charge_stale.json()["code"] == "STALE_VERSION"


async def test_work_order_component_and_operation_if_match(client: Any, world: dict[str, Any]) -> None:
    headers = world["headers"]
    await _active_bom(client, world, "IFMATCH-WO-BOM")
    routing = await _routing_with_step(client, world, "IFMATCH-WO")
    created = await client.post(
        "/api/v1/work-orders",
        json={
            "assembly_item_id": str(world["assembly_item_id"]),
            "qty_ordered": "2",
            "start_date": TODAY,
            "end_date": TODAY,
            "routing_id": routing["routing_id"],
        },
        headers=headers,
    )
    assert created.status_code == 201, created.text
    work_order_id = created.json()["work_order"]["id"]

    detail = await _get_with_etag(client, f"/api/v1/work-orders/{work_order_id}", world)
    assert detail.json()["version"] == detail.json()["work_order"]["version"] == 1
    assert detail.headers["etag"] == '"1"'
    wo_patch = await client.patch(
        f"/api/v1/work-orders/{work_order_id}",
        json={"memo": "WO updated"},
        headers=_headers(world, **{"If-Match": detail.headers["etag"]}),
    )
    assert wo_patch.status_code == 200, wo_patch.text
    assert wo_patch.json()["work_order"]["version"] == 2
    assert wo_patch.json()["work_order"]["memo"] == "WO updated"
    wo_stale = await client.patch(
        f"/api/v1/work-orders/{work_order_id}",
        json={"memo": "stale WO memo"},
        headers=_headers(world, **{"If-Match": detail.headers["etag"]}),
    )
    assert wo_stale.status_code == 412, wo_stale.text
    assert wo_stale.json()["code"] == "STALE_VERSION"
    after_stale = await _get_with_etag(client, f"/api/v1/work-orders/{work_order_id}", world)
    assert after_stale.json()["work_order"]["memo"] == "WO updated"
    assert after_stale.json()["work_order"]["version"] == 2

    components = await client.get(f"/api/v1/work-orders/{work_order_id}/components", headers=headers)
    assert components.status_code == 200, components.text
    component = components.json()["items"][0]
    assert component["version"] == 1
    component_patch = await client.patch(
        f"/api/v1/work-order-components/{component['id']}",
        json={"qty_required": "5"},
        headers=_headers(world, **{"If-Match": str(component["version"])}),
    )
    assert component_patch.status_code == 200, component_patch.text
    assert component_patch.json()["component"]["version"] == 2
    component_stale = await client.patch(
        f"/api/v1/work-order-components/{component['id']}",
        json={"qty_required": "6"},
        headers=_headers(world, **{"If-Match": "1"}),
    )
    assert component_stale.status_code == 412, component_stale.text
    assert component_stale.json()["code"] == "STALE_VERSION"
    refreshed_components = await client.get(f"/api/v1/work-orders/{work_order_id}/components", headers=headers)
    refreshed_map = {item["id"]: item for item in refreshed_components.json()["items"]}
    assert refreshed_map[component["id"]]["version"] == 2
    assert refreshed_map[component["id"]]["qty_required"].startswith("5")

    operations = await client.get(f"/api/v1/work-orders/{work_order_id}/operations", headers=headers)
    assert operations.status_code == 200, operations.text
    operation = operations.json()["items"][0]
    assert operation["version"] == 1
    operation_patch = await client.patch(
        f"/api/v1/work-order-operations/{operation['id']}",
        json={"status": "IN_PROGRESS"},
        headers=_headers(world, **{"If-Match": str(operation["version"])}),
    )
    assert operation_patch.status_code == 200, operation_patch.text
    assert operation_patch.json()["operation"]["version"] == 2
    operation_stale = await client.patch(
        f"/api/v1/work-order-operations/{operation['id']}",
        json={"status": "COMPLETED"},
        headers=_headers(world, **{"If-Match": "1"}),
    )
    assert operation_stale.status_code == 412, operation_stale.text
    assert operation_stale.json()["code"] == "STALE_VERSION"
    refreshed_operations = await client.get(f"/api/v1/work-orders/{work_order_id}/operations", headers=headers)
    refreshed_operations_map = {item["id"]: item for item in refreshed_operations.json()["items"]}
    assert refreshed_operations_map[operation["id"]]["status"] == "IN_PROGRESS"
    assert refreshed_operations_map[operation["id"]]["version"] == 2


async def test_compat_resources_if_match(client: Any, world: dict[str, Any]) -> None:
    headers = world["headers"]
    attribute = await client.post(
        "/api/v1/manufacturing/compat/attributes",
        json={"code": "ifmatch-socket", "name": "IfMatch Socket", "data_type": "TEXT"},
        headers=headers,
    )
    assert attribute.status_code == 201, attribute.text
    attribute_id = attribute.json()["attribute"]["id"]
    attribute_detail = await _get_with_etag(client, f"/api/v1/manufacturing/compat/attributes/{attribute_id}", world)
    assert attribute_detail.json()["version"] == attribute_detail.json()["attribute"]["version"] == 1
    assert attribute_detail.headers["etag"] == '"1"'
    attribute_patch = await client.patch(
        f"/api/v1/manufacturing/compat/attributes/{attribute_id}",
        json={"name": "IfMatch Socket v2"},
        headers=_headers(world, **{"If-Match": attribute_detail.headers["etag"]}),
    )
    assert attribute_patch.status_code == 200, attribute_patch.text
    assert attribute_patch.json()["attribute"]["version"] == 2
    attribute_stale = await client.patch(
        f"/api/v1/manufacturing/compat/attributes/{attribute_id}",
        json={"name": "stale attribute"},
        headers=_headers(world, **{"If-Match": '"1"'}),
    )
    assert attribute_stale.status_code == 412, attribute_stale.text
    assert attribute_stale.json()["code"] == "STALE_VERSION"
    attribute_malformed = await client.patch(
        f"/api/v1/manufacturing/compat/attributes/{attribute_id}",
        json={"name": "bad precondition"},
        headers=_headers(world, **{"If-Match": "bogus"}),
    )
    assert attribute_malformed.status_code == 422, attribute_malformed.text
    assert attribute_malformed.json()["code"] == "PRECONDITION_INVALID"
    # Absent header keeps the previous unconditional behaviour.
    attribute_absent = await client.patch(
        f"/api/v1/manufacturing/compat/attributes/{attribute_id}",
        json={"name": "IfMatch Socket v3"},
        headers=headers,
    )
    assert attribute_absent.status_code == 200, attribute_absent.text
    assert attribute_absent.json()["attribute"]["version"] == 3

    rule_set = await client.post(
        "/api/v1/manufacturing/compat/rule-sets",
        json={
            "code": "IFMATCH-RS",
            "name": "IfMatch Rule Set",
            "scope_type": "ASSEMBLY",
            "scope_ref_id": str(world["assembly_item_id"]),
            "effective_from": "2020-01-01",
        },
        headers=headers,
    )
    assert rule_set.status_code == 201, rule_set.text
    rule_set_id = rule_set.json()["rule_set"]["id"]
    rs_detail = await _get_with_etag(client, f"/api/v1/manufacturing/compat/rule-sets/{rule_set_id}", world)
    assert rs_detail.json()["version"] == rs_detail.json()["rule_set"]["version"] == 1
    assert rs_detail.headers["etag"] == '"1"'
    rule = await client.post(
        f"/api/v1/manufacturing/compat/rule-sets/{rule_set_id}/rules",
        json={
            "code": "IFMATCH-RULE",
            "rule_type": "ATTR_EQ",
            "subject_type": "ATTRIBUTE",
            "constraint_expr": {"attribute": "ifmatch-socket", "value": "X"},
            "effective_from": "2020-01-01",
        },
        headers=headers,
    )
    assert rule.status_code == 201, rule.text
    rule_id = rule.json()["rule"]["id"]
    rs_patch = await client.patch(
        f"/api/v1/manufacturing/compat/rule-sets/{rule_set_id}",
        json={"name": "IfMatch Rule Set v2"},
        headers=_headers(world, **{"If-Match": rs_detail.headers["etag"]}),
    )
    assert rs_patch.status_code == 200, rs_patch.text
    assert rs_patch.json()["rule_set"]["version"] == 2
    rs_stale = await client.patch(
        f"/api/v1/manufacturing/compat/rule-sets/{rule_set_id}",
        json={"name": "stale rule set"},
        headers=_headers(world, **{"If-Match": '"1"'}),
    )
    assert rs_stale.status_code == 412, rs_stale.text
    assert rs_stale.json()["code"] == "STALE_VERSION"

    rules_list = await client.get(f"/api/v1/manufacturing/compat/rule-sets/{rule_set_id}/rules", headers=headers)
    assert rules_list.status_code == 200, rules_list.text
    rule_map = {item["id"]: item for item in rules_list.json()["items"]}
    assert rule_map[rule_id]["version"] == 1
    rule_patch = await client.patch(
        f"/api/v1/manufacturing/compat/rules/{rule_id}",
        json={"priority": 5},
        headers=_headers(world, **{"If-Match": str(rule_map[rule_id]["version"])}),
    )
    assert rule_patch.status_code == 200, rule_patch.text
    assert rule_patch.json()["rule"]["version"] == 2
    rule_stale = await client.patch(
        f"/api/v1/manufacturing/compat/rules/{rule_id}",
        json={"priority": 6},
        headers=_headers(world, **{"If-Match": "1"}),
    )
    assert rule_stale.status_code == 412, rule_stale.text
    assert rule_stale.json()["code"] == "STALE_VERSION"

    slot = await client.post(
        "/api/v1/manufacturing/compat/slots",
        json={
            "assembly_item_id": str(world["assembly_item_id"]),
            "slot_code": "IFMATCH-SLOT",
            "slot_type": "OTHER",
            "capacity": "2",
        },
        headers=headers,
    )
    assert slot.status_code == 201, slot.text
    slot_id = slot.json()["slot"]["id"]
    slots = await client.get("/api/v1/manufacturing/compat/slots", headers=headers)
    assert slots.status_code == 200, slots.text
    slot_map = {item["id"]: item for item in slots.json()["items"]}
    assert slot_map[slot_id]["version"] == 1
    slot_patch = await client.patch(
        f"/api/v1/manufacturing/compat/slots/{slot_id}",
        json={"capacity": "3"},
        headers=_headers(world, **{"If-Match": str(slot_map[slot_id]["version"])}),
    )
    assert slot_patch.status_code == 200, slot_patch.text
    assert slot_patch.json()["slot"]["version"] == 2
    slot_stale = await client.patch(
        f"/api/v1/manufacturing/compat/slots/{slot_id}",
        json={"capacity": "4"},
        headers=_headers(world, **{"If-Match": "1"}),
    )
    assert slot_stale.status_code == 412, slot_stale.text
    assert slot_stale.json()["code"] == "STALE_VERSION"
    slots_after = await client.get("/api/v1/manufacturing/compat/slots", headers=headers)
    slot_after_map = {item["id"]: item for item in slots_after.json()["items"]}
    assert slot_after_map[slot_id]["version"] == 2
    assert slot_after_map[slot_id]["capacity"].startswith("3")


async def test_condition_codes_if_match(client: Any, world: dict[str, Any]) -> None:
    headers = world["headers"]
    listed = await client.get("/api/v1/manufacturing/condition-codes", headers=headers)
    assert listed.status_code == 200, listed.text
    codes = {item["code"]: item for item in listed.json()["items"]}
    new_code = codes["NEW"]
    assert new_code["version"] == 1
    patched = await client.patch(
        f"/api/v1/manufacturing/condition-codes/{new_code['id']}",
        json={"sort_order": 15},
        headers=_headers(world, **{"If-Match": str(new_code["version"])}),
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["condition"]["version"] == 2
    assert patched.json()["condition"]["sort_order"] == 15
    stale = await client.patch(
        f"/api/v1/manufacturing/condition-codes/{new_code['id']}",
        json={"sort_order": 99},
        headers=_headers(world, **{"If-Match": "1"}),
    )
    assert stale.status_code == 412, stale.text
    assert stale.json()["code"] == "STALE_VERSION"
    refreshed = await client.get("/api/v1/manufacturing/condition-codes", headers=headers)
    refreshed_map = {item["code"]: item for item in refreshed.json()["items"]}
    assert refreshed_map["NEW"]["version"] == 2
    assert refreshed_map["NEW"]["sort_order"] == 15


async def test_manufacturing_preferences_if_match(client: Any, world: dict[str, Any]) -> None:
    headers = world["headers"]
    initial = await _get_with_etag(client, "/api/v1/manufacturing-preferences", world)
    assert initial.json()["version"] == 1
    assert initial.headers["etag"] == '"1"'

    patched = await client.patch(
        "/api/v1/manufacturing-preferences",
        json={"wo.create_from_sales_order": True},
        headers=_headers(world, **{"If-Match": initial.headers["etag"]}),
    )
    assert patched.status_code == 200, patched.text
    body = patched.json()
    assert body["version"] == 2
    assert body["settings"]["wo.create_from_sales_order"] is True
    refreshed = await _get_with_etag(client, "/api/v1/manufacturing-preferences", world)
    assert refreshed.json()["version"] == 2
    assert refreshed.headers["etag"] == '"2"'

    # Stale attempt writes nothing.
    stale = await client.patch(
        "/api/v1/manufacturing-preferences",
        json={"wo.create_from_sales_order": False},
        headers=_headers(world, **{"If-Match": '"1"'}),
    )
    assert stale.status_code == 412, stale.text
    assert stale.json()["code"] == "STALE_VERSION"
    after_stale = await _get_with_etag(client, "/api/v1/manufacturing-preferences", world)
    assert after_stale.json()["version"] == 2
    assert after_stale.json()["settings"]["wo.create_from_sales_order"] is True

    malformed = await client.patch(
        "/api/v1/manufacturing-preferences",
        json={"wo.create_from_sales_order": False},
        headers=_headers(world, **{"If-Match": "not-a-version"}),
    )
    assert malformed.status_code == 422, malformed.text
    assert malformed.json()["code"] == "PRECONDITION_INVALID"

    mismatch = await client.patch(
        "/api/v1/manufacturing-preferences",
        json={"version": 99, "backflush.explicit_enabled": True},
        headers=_headers(world, **{"If-Match": refreshed.headers["etag"]}),
    )
    assert mismatch.status_code == 422, mismatch.text
    assert mismatch.json()["code"] == "PRECONDITION_INVALID"
    assert (await _get_with_etag(client, "/api/v1/manufacturing-preferences", world)).json()["version"] == 2

    # Matching body version is accepted and the control field is never persisted as a setting.
    matching = await client.patch(
        "/api/v1/manufacturing-preferences",
        json={"version": 2, "backflush.explicit_enabled": True},
        headers=_headers(world, **{"If-Match": refreshed.headers["etag"]}),
    )
    assert matching.status_code == 200, matching.text
    matching_body = matching.json()
    assert matching_body["version"] == 3  # row A(1) + new row B(1): 1 + 1 + 1
    assert "version" not in matching_body["settings"]
    assert matching_body["settings"]["backflush.explicit_enabled"] is True
    assert matching_body["settings"]["wo.create_from_sales_order"] is True

    ahead = await _get_with_etag(client, "/api/v1/manufacturing-preferences", world)
    stale_after_two_keys = await client.patch(
        "/api/v1/manufacturing-preferences",
        json={"wo.create_from_sales_order": False},
        headers=_headers(world, **{"If-Match": refreshed.headers["etag"]}),
    )
    assert stale_after_two_keys.status_code == 412, stale_after_two_keys.text
    assert stale_after_two_keys.json()["code"] == "STALE_VERSION"

    # Absent header preserves unconditional updates.
    absent = await client.patch(
        "/api/v1/manufacturing-preferences",
        json={"unbuild.require_original_build": True},
        headers=headers,
    )
    assert absent.status_code == 200, absent.text
    assert absent.json()["version"] > ahead.json()["version"]
    assert absent.json()["settings"]["unbuild.require_original_build"] is True


async def test_shadowed_alias_patch_handlers_enforce_if_match(client: Any, world: dict[str, Any]) -> None:
    """The canonical ``{id}`` alias handlers share the guarded service path (also via direct call)."""
    headers = world["headers"]
    # Assembly alias handler: version 1 -> 2, then stale 1 -> 412.
    updated = await patch_assemblies_id_alias(
        str(world["assembly_item_id"]), Body(backflush_default=True), world["service"], if_match='"1"'
    )
    assert updated["assembly"]["version"] == 2
    with pytest.raises(HTTPException) as stale_exc:
        await patch_assemblies_id_alias(
            str(world["assembly_item_id"]), Body(backflush_default=False), world["service"], if_match='"1"'
        )
    assert stale_exc.value.status_code == 412
    assert stale_exc.value.detail["code"] == "STALE_VERSION"

    # Compat attribute alias handler: version 1 -> 2, then stale 1 -> 412.
    attribute = await client.post(
        "/api/v1/manufacturing/compat/attributes",
        json={"code": "ifmatch-alias", "name": "IfMatch Alias", "data_type": "TEXT"},
        headers=headers,
    )
    assert attribute.status_code == 201, attribute.text
    attribute_id = attribute.json()["attribute"]["id"]
    alias_update = await patch_manufacturing_compat_attributes_id_alias(
        attribute_id, Body(name="IfMatch Alias v2"), world["service"], if_match='"1"'
    )
    assert alias_update["attribute"]["version"] == 2
    with pytest.raises(HTTPException) as alias_stale:
        await patch_manufacturing_compat_attributes_id_alias(
            attribute_id, Body(name="stale alias"), world["service"], if_match='"1"'
        )
    assert alias_stale.value.status_code == 412
    assert alias_stale.value.detail["code"] == "STALE_VERSION"
