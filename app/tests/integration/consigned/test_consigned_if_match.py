"""FS-13 consigned If-Match optimistic concurrency enforcement on every PATCH route.

Covers: consignment-agreements/{agreement_id}, agreement items (primary + canonical ``{id}`` path),
and consignment/settings.
"""

from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy import text

from app.api.routers.consigned import ROUTE_SCOPES

pytestmark = pytest.mark.integration


async def _audit_count(db_session: Any, tenant_id: Any, action: str) -> int:
    value = await db_session.scalar(
        text("SELECT count(*) FROM platform.audit_event WHERE tenant_id = :t AND action = :action"),
        {"t": tenant_id, "action": action},
    )
    return int(value or 0)


def _setting_value(body: dict[str, Any], key: str) -> Any:
    return next(item["value"] for item in body["items"] if item["key"] == key)


async def _draft_agreement(client: Any, world: dict[str, Any]) -> dict[str, Any]:
    response = await client.post(
        "/api/v1/consignment-agreements",
        json={
            "vendor_id": str(world["vendor_id"]),
            "start_date": "2026-01-01",
            "payment_trigger": "ON_SALE",
            "currency_code": "USD",
        },
        headers=world["headers"],
    )
    assert response.status_code == 201, response.text
    return response.json()


async def _add_item(client: Any, world: dict[str, Any], agreement_id: str) -> dict[str, Any]:
    response = await client.post(
        f"/api/v1/consignment-agreements/{agreement_id}/items",
        json={
            "item_id": str(world["item_id"]),
            "location_id": str(world["location_id"]),
            "consigned_status_id": str(world["consigned_status_id"]),
            "owned_status_id": str(world["owned_status_id"]),
            "unit_cost": "5",
            "min_qty": 0,
            "max_qty": 100,
        },
        headers=world["headers"],
    )
    assert response.status_code == 201, response.text
    return response.json()


async def test_agreement_patch_if_match_and_body_version(
    client: Any, world: dict[str, Any]
) -> None:
    agreement = await _draft_agreement(client, world)
    agreement_id = agreement["id"]
    assert agreement["version"] == 1
    detail = await client.get(f"/api/v1/consignment-agreements/{agreement_id}", headers=world["headers"])
    assert detail.status_code == 200, detail.text
    assert detail.json()["version"] == 1
    assert detail.headers["etag"] == '"1"'

    ok = await client.patch(
        f"/api/v1/consignment-agreements/{agreement_id}",
        json={"payment_trigger": "ON_CONSUMPTION"},
        headers=world["headers"] | {"If-Match": detail.headers["etag"]},
    )
    assert ok.status_code == 200, ok.text
    assert ok.json()["version"] == 2 and ok.json()["payment_trigger"] == "ON_CONSUMPTION"

    stale = await client.patch(
        f"/api/v1/consignment-agreements/{agreement_id}",
        json={"payment_trigger": "ON_SALE"},
        headers=world["headers"] | {"If-Match": detail.headers["etag"]},
    )
    assert stale.status_code == 412, stale.text
    assert stale.json()["code"] == "STALE_VERSION"
    refreshed = await client.get(f"/api/v1/consignment-agreements/{agreement_id}", headers=world["headers"])
    assert refreshed.json()["version"] == 2
    assert refreshed.json()["payment_trigger"] == "ON_CONSUMPTION"
    assert refreshed.headers["etag"] == '"2"'

    for malformed in ("abc", "0", "-2", "1.5", '"1', "1,2"):
        bad = await client.patch(
            f"/api/v1/consignment-agreements/{agreement_id}",
            json={"end_date": "2027-01-01"},
            headers=world["headers"] | {"If-Match": malformed},
        )
        assert bad.status_code == 422, (malformed, bad.text)
        assert bad.json()["code"] == "PRECONDITION_INVALID"

    mismatch = await client.patch(
        f"/api/v1/consignment-agreements/{agreement_id}",
        json={"end_date": "2027-01-01", "version": 1},
        headers=world["headers"] | {"If-Match": '"2"'},
    )
    assert mismatch.status_code == 422 and mismatch.json()["code"] == "PRECONDITION_INVALID"

    body_stale = await client.patch(
        f"/api/v1/consignment-agreements/{agreement_id}",
        json={"end_date": "2027-01-01", "version": 1},
        headers=world["headers"],
    )
    assert body_stale.status_code == 412 and body_stale.json()["code"] == "STALE_VERSION"
    body_ok = await client.patch(
        f"/api/v1/consignment-agreements/{agreement_id}",
        json={"end_date": "2027-12-31", "version": 2},
        headers=world["headers"],
    )
    assert body_ok.status_code == 200 and body_ok.json()["version"] == 3

    absent = await client.patch(
        f"/api/v1/consignment-agreements/{agreement_id}",
        json={"end_date": "2028-01-01"},
        headers=world["headers"],
    )
    assert absent.status_code == 200 and absent.json()["version"] == 4
    assert absent.json()["end_date"] == "2028-01-01"


async def test_agreement_item_patch_primary_and_canonical_paths(
    client: Any, world: dict[str, Any], db_session: Any
) -> None:
    agreement = await _draft_agreement(client, world)
    agreement_id = agreement["id"]
    item = await _add_item(client, world, agreement_id)
    assert item["version"] == 1
    item_id = str(world["item_id"])

    assert ("PATCH", "/api/v1/consignment-agreements/{agreement_id}/items/{item_id}") in ROUTE_SCOPES
    assert ("PATCH", "/api/v1/consignment-agreements/{id}/items/{item_id}") in ROUTE_SCOPES

    listed = await client.get(f"/api/v1/consignment-agreements/{agreement_id}/items", headers=world["headers"])
    assert listed.status_code == 200, listed.text
    listed_item = next(entry for entry in listed.json()["items"] if entry["item_id"] == item_id)
    assert listed_item["version"] == 1

    primary = await client.patch(
        f"/api/v1/consignment-agreements/{agreement_id}/items/{item_id}",
        json={"unit_cost": "7"},
        headers=world["headers"] | {"If-Match": '"1"'},
    )
    assert primary.status_code == 200, primary.text
    assert primary.json()["version"] == 2 and primary.json()["unit_cost"].startswith("7")

    before_audit = await _audit_count(db_session, world["tenant_id"], "consigned.agreement_item.updated")
    stale = await client.patch(
        f"/api/v1/consignment-agreements/{agreement_id}/items/{item_id}",
        json={"unit_cost": "99"},
        headers=world["headers"] | {"If-Match": '"1"'},
    )
    assert stale.status_code == 412 and stale.json()["code"] == "STALE_VERSION"
    listed = await client.get(f"/api/v1/consignment-agreements/{agreement_id}/items", headers=world["headers"])
    listed_item = next(entry for entry in listed.json()["items"] if entry["item_id"] == item_id)
    assert listed_item["unit_cost"].startswith("7") and listed_item["version"] == 2
    assert await _audit_count(db_session, world["tenant_id"], "consigned.agreement_item.updated") == before_audit

    bad = await client.patch(
        f"/api/v1/consignment-agreements/{agreement_id}/items/{item_id}",
        json={"unit_cost": "8"},
        headers=world["headers"] | {"If-Match": "nope"},
    )
    assert bad.status_code == 422 and bad.json()["code"] == "PRECONDITION_INVALID"
    mismatch = await client.patch(
        f"/api/v1/consignment-agreements/{agreement_id}/items/{item_id}",
        json={"unit_cost": "8", "version": 1},
        headers=world["headers"] | {"If-Match": '"2"'},
    )
    assert mismatch.status_code == 422 and mismatch.json()["code"] == "PRECONDITION_INVALID"

    # Canonical ``{id}`` path (same concrete URL shape; both declarations are mounted and scoped).
    canonical = await client.patch(
        f"/api/v1/consignment-agreements/{agreement_id}/items/{item_id}",
        json={"min_qty": "3"},
        headers=world["headers"] | {"If-Match": '"2"'},
    )
    assert canonical.status_code == 200, canonical.text
    assert canonical.json()["version"] == 3 and canonical.json()["min_qty"].startswith("3")

    body_stale = await client.patch(
        f"/api/v1/consignment-agreements/{agreement_id}/items/{item_id}",
        json={"unit_cost": "9", "version": 1},
        headers=world["headers"],
    )
    assert body_stale.status_code == 412 and body_stale.json()["code"] == "STALE_VERSION"
    absent = await client.patch(
        f"/api/v1/consignment-agreements/{agreement_id}/items/{item_id}",
        json={"is_active": True},
        headers=world["headers"],
    )
    assert absent.status_code == 200 and absent.json()["version"] == 4


async def test_consignment_settings_if_match_and_version_row(
    client: Any, world: dict[str, Any], db_session: Any
) -> None:
    before = await client.get("/api/v1/consignment/settings", headers=world["headers"])
    assert before.status_code == 200, before.text
    assert before.json()["version"] == 1
    assert before.headers["etag"] == '"1"'

    ok = await client.patch(
        "/api/v1/consignment/settings",
        json={"payment_trigger_default": "ON_CONSUMPTION"},
        headers=world["headers"] | {"If-Match": before.headers["etag"]},
    )
    assert ok.status_code == 200, ok.text
    assert ok.json()["version"] == 2
    assert _setting_value(ok.json(), "payment_trigger_default") == "ON_CONSUMPTION"

    refreshed = await client.get("/api/v1/consignment/settings", headers=world["headers"])
    assert refreshed.headers["etag"] == '"2"'
    assert refreshed.json()["version"] == 2

    before_audit = await _audit_count(db_session, world["tenant_id"], "consigned.settings.updated")
    stale = await client.patch(
        "/api/v1/consignment/settings",
        json={"payment_trigger_default": "ON_SALE"},
        headers=world["headers"] | {"If-Match": before.headers["etag"]},
    )
    assert stale.status_code == 412 and stale.json()["code"] == "STALE_VERSION"
    after_stale = await client.get("/api/v1/consignment/settings", headers=world["headers"])
    assert after_stale.json()["version"] == 2
    assert _setting_value(after_stale.json(), "payment_trigger_default") == "ON_CONSUMPTION"
    assert await _audit_count(db_session, world["tenant_id"], "consigned.settings.updated") == before_audit

    bad = await client.patch(
        "/api/v1/consignment/settings",
        json={"reconcile_strict": True},
        headers=world["headers"] | {"If-Match": "bad"},
    )
    assert bad.status_code == 422 and bad.json()["code"] == "PRECONDITION_INVALID"
    mismatch = await client.patch(
        "/api/v1/consignment/settings",
        json={"reconcile_strict": True, "version": 1},
        headers=world["headers"] | {"If-Match": '"2"'},
    )
    assert mismatch.status_code == 422 and mismatch.json()["code"] == "PRECONDITION_INVALID"

    body_stale = await client.patch(
        "/api/v1/consignment/settings",
        json={"reconcile_strict": True, "version": 1},
        headers=world["headers"],
    )
    assert body_stale.status_code == 412 and body_stale.json()["code"] == "STALE_VERSION"

    both = await client.patch(
        "/api/v1/consignment/settings",
        json={"reconcile_strict": True, "version": 2},
        headers=world["headers"] | {"If-Match": '"2"'},
    )
    assert both.status_code == 200 and both.json()["version"] == 3
    assert _setting_value(both.json(), "reconcile_strict") is True

    absent = await client.patch(
        "/api/v1/consignment/settings",
        json={"auto_bill_on_consumption": True},
        headers=world["headers"],
    )
    assert absent.status_code == 200 and absent.json()["version"] == 4
    assert _setting_value(absent.json(), "auto_bill_on_consumption") is True
