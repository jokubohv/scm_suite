"""R-12 item-master GET ETag / If-Match round-trips for the 5 additive detail routes.

Covers ``GET /uom-types/{id}``, ``GET /uoms/{id}``, ``GET /items/{item_id}/barcodes/{barcode_id}``,
``GET /items/{item_id}/kit-members/{member_id}`` and
``GET /items/{item_id}/locations/{location_id}``:

* 200 body carries a top-level integer ``version`` and the GET ``ETag`` equals ``"<version>"``;
* the GET ``ETag`` is accepted as ``If-Match`` on the matching PATCH/POST and a stale value is 412
  ``STALE_VERSION``; malformed values are 422 ``VALIDATION_FAILED``;
* the UoM getters select ``version`` (the list SELECTs omit it, so the ETag would be missing on a
  naive reuse of the list helper);
* locations expose the same row version used by ``POST .../locations/{location_id}/planning-values``;
* absent rows are 404, ``items.read`` is required, and rows are tenant-isolated;
* ``KitMembersOut`` stays free of a top-level version (list GET emits no ETag).
"""

from __future__ import annotations

import uuid

import pytest

from app.core.models import platform as p
from app.modules.traceability.tables import location as trace_location
from app.tests.integration.item_master.conftest import ITEM_SCOPES, create_member

pytestmark = pytest.mark.integration


async def _create_item(client, ctx, **overrides):
    payload = {
        "item_number": f"ETAG-{uuid.uuid4().hex[:10].upper()}",
        "display_name": "ETag Item",
        "item_type_code": "INVENTORY",
        "inventory": {"costing_method": "AVERAGE", "initial_cost": "10"},
    }
    payload.update(overrides)
    return await client.post(
        "/api/v1/items", json=payload, headers=ctx["headers"] | {"Idempotency-Key": payload["item_number"]}
    )


async def _create_location(db_session, ctx) -> uuid.UUID:
    location_id = uuid.uuid4()
    await db_session.execute(
        trace_location.insert().values(
            id=location_id,
            tenant_id=ctx["tenant_id"],
            code=f"LOC-{str(location_id)[:8]}",
            name="ETag Location",
            location_type="WAREHOUSE",
            is_bins_enabled=False,
            is_statuses_enabled=False,
            is_consignment_allowed=False,
            allow_commit_from_non_available=False,
            timezone="UTC",
            is_unallocated=False,
            is_inactive=False,
        )
    )
    return location_id


async def test_uom_type_and_uom_get_etag_round_trip(item_client, tenant_ctx) -> None:
    item = await _create_item(item_client, tenant_ctx)
    assert item.status_code == 201, item.text
    item_body = item.json()
    type_id, uom_id = item_body["units_type_id"], item_body["base_uom_id"]

    uom_type = await item_client.get(f"/api/v1/uom-types/{type_id}", headers=tenant_ctx["headers"])
    assert uom_type.status_code == 200, uom_type.text
    assert uom_type.json()["version"] == 1
    assert uom_type.headers["etag"] == '"1"'
    patched_type = await item_client.patch(
        f"/api/v1/uom-types/{type_id}",
        json={"name": "Renamed units type"},
        headers=tenant_ctx["headers"] | {"If-Match": uom_type.headers["etag"]},
    )
    assert patched_type.status_code == 200, patched_type.text
    assert patched_type.json()["version"] == 2
    refreshed_type = await item_client.get(f"/api/v1/uom-types/{type_id}", headers=tenant_ctx["headers"])
    assert refreshed_type.json()["version"] == 2 and refreshed_type.headers["etag"] == '"2"'
    stale_type = await item_client.patch(
        f"/api/v1/uom-types/{type_id}",
        json={"name": "Stale units type"},
        headers=tenant_ctx["headers"] | {"If-Match": uom_type.headers["etag"]},
    )
    assert stale_type.status_code == 412 and stale_type.json()["code"] == "STALE_VERSION"
    malformed_type = await item_client.patch(
        f"/api/v1/uom-types/{type_id}",
        json={"name": "Malformed"},
        headers=tenant_ctx["headers"] | {"If-Match": "not-a-version"},
    )
    assert malformed_type.status_code == 422 and malformed_type.json()["code"] == "VALIDATION_FAILED"

    uom = await item_client.get(f"/api/v1/uoms/{uom_id}", headers=tenant_ctx["headers"])
    assert uom.status_code == 200, uom.text
    assert uom.json()["version"] == 1
    assert uom.headers["etag"] == '"1"'
    patched_uom = await item_client.patch(
        f"/api/v1/uoms/{uom_id}",
        json={"name": "Each (renamed)"},
        headers=tenant_ctx["headers"] | {"If-Match": uom.headers["etag"]},
    )
    assert patched_uom.status_code == 200, patched_uom.text
    assert patched_uom.json()["version"] == 2
    refreshed_uom = await item_client.get(f"/api/v1/uoms/{uom_id}", headers=tenant_ctx["headers"])
    assert refreshed_uom.json()["version"] == 2 and refreshed_uom.headers["etag"] == '"2"'
    stale_uom = await item_client.patch(
        f"/api/v1/uoms/{uom_id}",
        json={"name": "Stale UoM"},
        headers=tenant_ctx["headers"] | {"If-Match": uom.headers["etag"]},
    )
    assert stale_uom.status_code == 412 and stale_uom.json()["code"] == "STALE_VERSION"

    for path in (f"/api/v1/uom-types/{uuid.uuid4()}", f"/api/v1/uoms/{uuid.uuid4()}"):
        missing = await item_client.get(path, headers=tenant_ctx["headers"])
        assert missing.status_code == 404, missing.text
        assert missing.json()["code"] == "ITEM_NOT_FOUND"


async def test_barcode_get_etag_round_trip(item_client, tenant_ctx) -> None:
    item = await _create_item(item_client, tenant_ctx)
    assert item.status_code == 201, item.text
    item_id = item.json()["id"]
    created = await item_client.post(
        f"/api/v1/items/{item_id}/barcodes",
        json={"barcode": f"BC-{uuid.uuid4().hex[:12].upper()}"},
        headers=tenant_ctx["headers"] | {"Idempotency-Key": uuid.uuid4().hex},
    )
    assert created.status_code == 201, created.text
    barcode_id = created.json()["id"]

    fetched = await item_client.get(
        f"/api/v1/items/{item_id}/barcodes/{barcode_id}", headers=tenant_ctx["headers"]
    )
    assert fetched.status_code == 200, fetched.text
    assert fetched.json()["version"] == 1
    assert fetched.headers["etag"] == '"1"'
    patched = await item_client.patch(
        f"/api/v1/items/{item_id}/barcodes/{barcode_id}",
        json={"is_active": False},
        headers=tenant_ctx["headers"] | {"If-Match": fetched.headers["etag"]},
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["version"] == 2
    refreshed = await item_client.get(
        f"/api/v1/items/{item_id}/barcodes/{barcode_id}", headers=tenant_ctx["headers"]
    )
    assert refreshed.json()["version"] == 2 and refreshed.headers["etag"] == '"2"'
    stale = await item_client.patch(
        f"/api/v1/items/{item_id}/barcodes/{barcode_id}",
        json={"is_active": True},
        headers=tenant_ctx["headers"] | {"If-Match": fetched.headers["etag"]},
    )
    assert stale.status_code == 412 and stale.json()["code"] == "STALE_VERSION"

    missing = await item_client.get(
        f"/api/v1/items/{item_id}/barcodes/{uuid.uuid4()}", headers=tenant_ctx["headers"]
    )
    assert missing.status_code == 404 and missing.json()["code"] == "ITEM_NOT_FOUND"


async def test_kit_member_get_etag_round_trip_and_list_has_no_top_level_version(
    item_client, tenant_ctx
) -> None:
    component = await _create_item(item_client, tenant_ctx)
    assert component.status_code == 201, component.text
    kit = await _create_item(item_client, tenant_ctx, item_type_code="KIT")
    assert kit.status_code == 201, kit.text
    kit_id = kit.json()["id"]
    component_id = component.json()["id"]
    created = await item_client.post(
        f"/api/v1/items/{kit_id}/kit-members",
        json={"member_item_id": component_id, "qty": "2", "uom_id": component.json()["base_uom_id"]},
        headers=tenant_ctx["headers"] | {"Idempotency-Key": uuid.uuid4().hex},
    )
    assert created.status_code == 201, created.text
    member = created.json()["members"][0]
    member_id = member["id"]

    fetched = await item_client.get(
        f"/api/v1/items/{kit_id}/kit-members/{member_id}", headers=tenant_ctx["headers"]
    )
    assert fetched.status_code == 200, fetched.text
    assert fetched.json()["version"] == 1
    assert fetched.json()["member_item_number"] == component.json()["item_number"]
    assert fetched.headers["etag"] == '"1"'

    listed = await item_client.get(f"/api/v1/items/{kit_id}/kit-members", headers=tenant_ctx["headers"])
    assert listed.status_code == 200 and "version" not in listed.json()
    assert "etag" not in listed.headers

    patched = await item_client.patch(
        f"/api/v1/items/{kit_id}/kit-members/{member_id}",
        json={"qty": "3"},
        headers=tenant_ctx["headers"] | {"If-Match": fetched.headers["etag"]},
    )
    assert patched.status_code == 200, patched.text
    updated = next(entry for entry in patched.json()["members"] if entry["id"] == member_id)
    assert updated["version"] == 2
    refreshed = await item_client.get(
        f"/api/v1/items/{kit_id}/kit-members/{member_id}", headers=tenant_ctx["headers"]
    )
    assert refreshed.json()["version"] == 2 and refreshed.headers["etag"] == '"2"'
    stale = await item_client.patch(
        f"/api/v1/items/{kit_id}/kit-members/{member_id}",
        json={"qty": "4"},
        headers=tenant_ctx["headers"] | {"If-Match": fetched.headers["etag"]},
    )
    assert stale.status_code == 412 and stale.json()["code"] == "STALE_VERSION"

    missing = await item_client.get(
        f"/api/v1/items/{kit_id}/kit-members/{uuid.uuid4()}", headers=tenant_ctx["headers"]
    )
    assert missing.status_code == 404 and missing.json()["code"] == "ITEM_NOT_FOUND"


async def test_location_get_etag_round_trip_and_planning_values_cross_path(
    item_client, tenant_ctx, db_session
) -> None:
    item = await _create_item(item_client, tenant_ctx)
    assert item.status_code == 201, item.text
    item_id = item.json()["id"]
    location_id = await _create_location(db_session, tenant_ctx)
    put = await item_client.put(
        f"/api/v1/items/{item_id}/locations",
        json={"locations": [{"location_id": str(location_id)}]},
        headers=tenant_ctx["headers"] | {"Idempotency-Key": uuid.uuid4().hex},
    )
    assert put.status_code == 200, put.text
    path = f"/api/v1/items/{item_id}/locations/{location_id}"

    fetched = await item_client.get(path, headers=tenant_ctx["headers"])
    assert fetched.status_code == 200, fetched.text
    assert fetched.json()["version"] == 1
    assert fetched.headers["etag"] == '"1"'

    # R-12 gap #8: exact-path planning-values GET uses the same item_location row version/ETag.
    planning_get = await item_client.get(f"{path}/planning-values", headers=tenant_ctx["headers"])
    assert planning_get.status_code == 200, planning_get.text
    assert planning_get.json()["item_id"] == item_id
    assert planning_get.json()["location_id"] == str(location_id)
    assert planning_get.json()["version"] == 1 and planning_get.headers["etag"] == '"1"'
    assert planning_get.json()["values"]["reorder_point"] == "0"

    # Cross-path: the location GET ETag is the If-Match precondition for planning-values.
    planned = await item_client.post(
        f"{path}/planning-values",
        json={"reorder_point": "7", "source": "MANUAL"},
        headers=tenant_ctx["headers"] | {
            "If-Match": fetched.headers["etag"],
            "Idempotency-Key": uuid.uuid4().hex,
        },
    )
    assert planned.status_code == 200, planned.text
    assert planned.json()["version"] == 2
    refreshed = await item_client.get(path, headers=tenant_ctx["headers"])
    assert refreshed.json()["version"] == 2 and refreshed.headers["etag"] == '"2"'
    stale_planning = await item_client.post(
        f"{path}/planning-values",
        json={"reorder_point": "9", "source": "MANUAL"},
        headers=tenant_ctx["headers"] | {
            "If-Match": fetched.headers["etag"],
            "Idempotency-Key": uuid.uuid4().hex,
        },
    )
    assert stale_planning.status_code == 412 and stale_planning.json()["code"] == "STALE_VERSION"

    patched = await item_client.patch(
        path,
        json={"lead_time_days": 5},
        headers=tenant_ctx["headers"] | {"If-Match": refreshed.headers["etag"]},
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["version"] == 3
    after_patch = await item_client.get(path, headers=tenant_ctx["headers"])
    assert after_patch.json()["version"] == 3 and after_patch.headers["etag"] == '"3"'
    stale_patch = await item_client.patch(
        path,
        json={"lead_time_days": 6},
        headers=tenant_ctx["headers"] | {"If-Match": fetched.headers["etag"]},
    )
    assert stale_patch.status_code == 412 and stale_patch.json()["code"] == "STALE_VERSION"

    missing = await item_client.get(
        f"/api/v1/items/{item_id}/locations/{uuid.uuid4()}", headers=tenant_ctx["headers"]
    )
    assert missing.status_code == 404 and missing.json()["code"] == "ITEM_LOCATION_NOT_FOUND"

    # Data-scope check: restricting the caller to a different location hides this row as 404.
    other_location = await _create_location(db_session, tenant_ctx)
    await db_session.execute(
        p.user_data_scope.insert().values(
            id=uuid.uuid4(),
            tenant_id=tenant_ctx["tenant_id"],
            user_id=tenant_ctx["app_user_id"],
            scope_type="LOCATION",
            scope_value=str(other_location),
            include_descendants=False,
        )
    )
    scoped = await item_client.get(path, headers=tenant_ctx["headers"])
    assert scoped.status_code == 404 and scoped.json()["code"] == "ITEM_LOCATION_NOT_FOUND"
    scoped_planning = await item_client.get(f"{path}/planning-values", headers=tenant_ctx["headers"])
    assert scoped_planning.status_code == 404 and scoped_planning.json()["code"] == "ITEM_LOCATION_NOT_FOUND"


async def test_new_get_routes_require_items_read_and_are_tenant_isolated(
    item_client, tenant_ctx, second_tenant_ctx, db_session
) -> None:
    # Seed one row for each of the five new GET resources.
    component = await _create_item(item_client, tenant_ctx)
    assert component.status_code == 201, component.text
    component_body = component.json()
    item_id = component_body["id"]
    uom_type_id, uom_id = component_body["units_type_id"], component_body["base_uom_id"]
    barcode = await item_client.post(
        f"/api/v1/items/{item_id}/barcodes",
        json={"barcode": f"BC-{uuid.uuid4().hex[:12].upper()}"},
        headers=tenant_ctx["headers"] | {"Idempotency-Key": uuid.uuid4().hex},
    )
    assert barcode.status_code == 201, barcode.text
    kit = await _create_item(item_client, tenant_ctx, item_type_code="KIT")
    assert kit.status_code == 201, kit.text
    kit_id = kit.json()["id"]
    member = await item_client.post(
        f"/api/v1/items/{kit_id}/kit-members",
        json={"member_item_id": item_id, "qty": "1", "uom_id": component_body["base_uom_id"]},
        headers=tenant_ctx["headers"] | {"Idempotency-Key": uuid.uuid4().hex},
    )
    assert member.status_code == 201, member.text
    member_id = member.json()["members"][0]["id"]
    location_id = await _create_location(db_session, tenant_ctx)
    put = await item_client.put(
        f"/api/v1/items/{item_id}/locations",
        json={"locations": [{"location_id": str(location_id)}]},
        headers=tenant_ctx["headers"] | {"Idempotency-Key": uuid.uuid4().hex},
    )
    assert put.status_code == 200, put.text

    paths = [
        f"/api/v1/uom-types/{uom_type_id}",
        f"/api/v1/uoms/{uom_id}",
        f"/api/v1/items/{item_id}/barcodes/{barcode.json()['id']}",
        f"/api/v1/items/{kit_id}/kit-members/{member_id}",
        f"/api/v1/items/{item_id}/locations/{location_id}",
    ]
    # A member with every item-master scope except items.read is forbidden on all five routes.
    no_read_ctx = await create_member(
        db_session,
        tenant_id=tenant_ctx["tenant_id"],
        email=f"noread-{uuid.uuid4().hex[:8]}@fs01.test",
        scopes=ITEM_SCOPES - {"items.read"},
    )
    for path in paths:
        denied = await item_client.get(path, headers=no_read_ctx["headers"])
        assert denied.status_code == 403, (path, denied.text)
        assert denied.json()["code"] == "FORBIDDEN_SCOPE"
        assert denied.json()["details"][0]["required_scope"] == "items.read"

    # Another tenant sees none of these rows (tenant-scoped SELECTs -> 404).
    for path in paths:
        other = await item_client.get(path, headers=second_tenant_ctx["headers"])
        assert other.status_code == 404, (path, other.text)
    # The owning tenant still reads all five with the ETag header.
    for path in paths:
        ok = await item_client.get(path, headers=tenant_ctx["headers"])
        assert ok.status_code == 200, (path, ok.text)
        assert ok.headers["etag"] == f'"{ok.json()["version"]}"'


async def test_item_planning_values_get_etag_round_trip(item_client, tenant_ctx) -> None:
    """R-12 gap #9: exact-path item planning-values GET exposes item_inventory.version + ETag."""

    created = await _create_item(item_client, tenant_ctx)
    assert created.status_code == 201, created.text
    item_id = created.json()["id"]
    path = f"/api/v1/items/{item_id}/planning-values"

    fetched = await item_client.get(path, headers=tenant_ctx["headers"])
    assert fetched.status_code == 200, fetched.text
    body = fetched.json()
    assert body["item_id"] == item_id and body["location_id"] is None
    assert body["version"] == 1 and fetched.headers["etag"] == '"1"'
    assert body["values"]["reorder_point"] == "0"

    posted = await item_client.post(
        path,
        json={"reorder_point": "7", "safety_stock": "2", "source": "MANUAL"},
        headers=tenant_ctx["headers"] | {
            "If-Match": fetched.headers["etag"],
            "Idempotency-Key": uuid.uuid4().hex,
        },
    )
    assert posted.status_code == 200, posted.text
    assert posted.json()["version"] == 2

    refreshed = await item_client.get(path, headers=tenant_ctx["headers"])
    assert refreshed.status_code == 200
    assert refreshed.json()["version"] == 2 and refreshed.headers["etag"] == '"2"'
    assert refreshed.json()["values"]["reorder_point"] == "7"

    stale = await item_client.post(
        path,
        json={"reorder_point": "9", "source": "MANUAL"},
        headers=tenant_ctx["headers"] | {
            "If-Match": fetched.headers["etag"],
            "Idempotency-Key": uuid.uuid4().hex,
        },
    )
    assert stale.status_code == 412 and stale.json()["code"] == "STALE_VERSION"

    missing = await item_client.get(f"/api/v1/items/{uuid.uuid4()}/planning-values", headers=tenant_ctx["headers"])
    assert missing.status_code == 404
