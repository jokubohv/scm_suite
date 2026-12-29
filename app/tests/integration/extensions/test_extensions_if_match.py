"""FS-14 extensions If-Match optimistic concurrency enforcement on every PATCH route.

Covers: customer-parts/{mapping_id} (+ canonical {id}), warranty repair orders (by-id + collection),
and extensions/settings.
"""

from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy import text

from app.api.routers.extensions import ROUTE_SCOPES

pytestmark = pytest.mark.integration


async def _audit_count(db_session: Any, tenant_id: Any, action: str) -> int:
    value = await db_session.scalar(
        text("SELECT count(*) FROM platform.audit_event WHERE tenant_id = :t AND action = :action"),
        {"t": tenant_id, "action": action},
    )
    return int(value or 0)


async def _outbox_count(db_session: Any, tenant_id: Any, aggregate_type: str) -> int:
    value = await db_session.scalar(
        text(
            "SELECT count(*) FROM platform.outbox_event "
            "WHERE tenant_id = :t AND aggregate_type = :aggregate_type"
        ),
        {"t": tenant_id, "aggregate_type": aggregate_type},
    )
    return int(value or 0)


def _setting_value(body: dict[str, Any], key: str) -> Any:
    return next(item["value"] for item in body["items"] if item["key"] == key)


async def _create_customer_part(client: Any, world: dict[str, Any]) -> dict[str, Any]:
    response = await client.post(
        "/api/v1/customer-parts",
        json={
            "item_id": str(world["item_id"]),
            "external_customer_ref": "CUST-IM",
            "customer_part_number": "CP-IM-1",
            "description": "v1",
        },
        headers=world["headers"],
    )
    assert response.status_code == 201, response.text
    return response.json()


async def _create_repair_order(client: Any, world: dict[str, Any]) -> dict[str, Any]:
    response = await client.post(
        "/api/v1/warranty/repair-orders",
        json={"item_id": str(world["item_id"]), "labor_cost": "10", "notes": "rma"},
        headers=world["headers"],
    )
    assert response.status_code == 201, response.text
    return response.json()


async def test_customer_part_if_match_alias_stale_and_body_version(
    client: Any, world: dict[str, Any], db_session: Any
) -> None:
    part = await _create_customer_part(client, world)
    mapping_id = part["id"]
    assert part["version"] == 1
    assert ("PATCH", "/api/v1/customer-parts/{mapping_id}") in ROUTE_SCOPES
    assert ("PATCH", "/api/v1/customer-parts/{id}") in ROUTE_SCOPES

    detail = await client.get(f"/api/v1/customer-parts/{mapping_id}", headers=world["headers"])
    assert detail.status_code == 200, detail.text
    assert detail.json()["version"] == 1
    assert detail.headers["etag"] == '"1"'

    ok = await client.patch(
        f"/api/v1/customer-parts/{mapping_id}",
        json={"description": "v2"},
        headers=world["headers"] | {"If-Match": detail.headers["etag"]},
    )
    assert ok.status_code == 200, ok.text
    assert ok.json()["version"] == 2 and ok.json()["description"] == "v2"
    assert (await client.get(f"/api/v1/customer-parts/{mapping_id}", headers=world["headers"])).headers[
        "etag"
    ] == '"2"'

    before_audit = await _audit_count(db_session, world["tenant_id"], "extensions.customer_part.updated")
    before_outbox = await _outbox_count(db_session, world["tenant_id"], "customer_part")
    stale = await client.patch(
        f"/api/v1/customer-parts/{mapping_id}",
        json={"description": "STALE"},
        headers=world["headers"] | {"If-Match": '"1"'},
    )
    assert stale.status_code == 412 and stale.json()["code"] == "STALE_VERSION"
    after_stale = await client.get(f"/api/v1/customer-parts/{mapping_id}", headers=world["headers"])
    assert after_stale.json()["description"] == "v2" and after_stale.json()["version"] == 2
    assert await _audit_count(db_session, world["tenant_id"], "extensions.customer_part.updated") == before_audit
    assert await _outbox_count(db_session, world["tenant_id"], "customer_part") == before_outbox

    bad = await client.patch(
        f"/api/v1/customer-parts/{mapping_id}",
        json={"description": "x"},
        headers=world["headers"] | {"If-Match": "not-a-version"},
    )
    assert bad.status_code == 422 and bad.json()["code"] == "PRECONDITION_INVALID"
    mismatch = await client.patch(
        f"/api/v1/customer-parts/{mapping_id}",
        json={"description": "x", "version": 1},
        headers=world["headers"] | {"If-Match": '"2"'},
    )
    assert mismatch.status_code == 422 and mismatch.json()["code"] == "PRECONDITION_INVALID"

    body_stale = await client.patch(
        f"/api/v1/customer-parts/{mapping_id}",
        json={"description": "x", "version": 1},
        headers=world["headers"],
    )
    assert body_stale.status_code == 412 and body_stale.json()["code"] == "STALE_VERSION"

    # Canonical ``{id}`` path declaration (same concrete URL shape; both are mounted/scoped).
    canonical = await client.patch(
        f"/api/v1/customer-parts/{mapping_id}",
        json={"description": "v3"},
        headers=world["headers"] | {"If-Match": '"2"'},
    )
    assert canonical.status_code == 200 and canonical.json()["version"] == 3

    absent = await client.patch(
        f"/api/v1/customer-parts/{mapping_id}",
        json={"is_active": False},
        headers=world["headers"],
    )
    assert absent.status_code == 200 and absent.json()["version"] == 4
    assert absent.json()["is_active"] is False


async def test_repair_order_by_id_and_collection_patch_if_match(
    client: Any, world: dict[str, Any], db_session: Any
) -> None:
    repair = await _create_repair_order(client, world)
    repair_id = repair["id"]
    assert repair["version"] == 1

    listed = await client.get("/api/v1/warranty/repair-orders", headers=world["headers"])
    assert listed.status_code == 200, listed.text
    row = next(entry for entry in listed.json()["items"] if entry["id"] == repair_id)
    assert row["version"] == 1

    ok = await client.patch(
        f"/api/v1/warranty/repair-orders/{repair_id}",
        json={"labor_cost": "25"},
        headers=world["headers"] | {"If-Match": '"1"'},
    )
    assert ok.status_code == 200, ok.text
    assert ok.json()["version"] == 2 and ok.json()["labor_cost"].startswith("25")

    before_audit = await _audit_count(db_session, world["tenant_id"], "warranty.repair.updated")
    before_outbox = await _outbox_count(db_session, world["tenant_id"], "warranty_repair_order")
    stale = await client.patch(
        f"/api/v1/warranty/repair-orders/{repair_id}",
        json={"labor_cost": "99"},
        headers=world["headers"] | {"If-Match": '"1"'},
    )
    assert stale.status_code == 412 and stale.json()["code"] == "STALE_VERSION"
    listed = await client.get("/api/v1/warranty/repair-orders", headers=world["headers"])
    row = next(entry for entry in listed.json()["items"] if entry["id"] == repair_id)
    assert row["labor_cost"].startswith("25") and row["version"] == 2
    assert await _audit_count(db_session, world["tenant_id"], "warranty.repair.updated") == before_audit
    assert await _outbox_count(db_session, world["tenant_id"], "warranty_repair_order") == before_outbox

    bad = await client.patch(
        f"/api/v1/warranty/repair-orders/{repair_id}",
        json={"notes": "x"},
        headers=world["headers"] | {"If-Match": "oops"},
    )
    assert bad.status_code == 422 and bad.json()["code"] == "PRECONDITION_INVALID"
    mismatch = await client.patch(
        f"/api/v1/warranty/repair-orders/{repair_id}",
        json={"status": "IN_PROGRESS", "version": 1},
        headers=world["headers"] | {"If-Match": '"2"'},
    )
    assert mismatch.status_code == 422 and mismatch.json()["code"] == "PRECONDITION_INVALID"

    # Collection-level PATCH: absent header preserves existing behavior.
    absent = await client.patch(
        "/api/v1/warranty/repair-orders",
        json={"id": repair_id, "status": "IN_PROGRESS"},
        headers=world["headers"],
    )
    assert absent.status_code == 200, absent.text
    assert absent.json()["version"] == 3 and absent.json()["status"] == "IN_PROGRESS"

    collection_ok = await client.patch(
        "/api/v1/warranty/repair-orders",
        json={"id": repair_id, "notes": "collection ok"},
        headers=world["headers"] | {"If-Match": '"3"'},
    )
    assert collection_ok.status_code == 200 and collection_ok.json()["version"] == 4
    assert collection_ok.json()["notes"] == "collection ok"

    before_audit = await _audit_count(db_session, world["tenant_id"], "warranty.repair.updated")
    before_outbox = await _outbox_count(db_session, world["tenant_id"], "warranty_repair_order")
    collection_stale = await client.patch(
        "/api/v1/warranty/repair-orders",
        json={"id": repair_id, "notes": "STALE"},
        headers=world["headers"] | {"If-Match": '"3"'},
    )
    assert collection_stale.status_code == 412 and collection_stale.json()["code"] == "STALE_VERSION"
    listed = await client.get("/api/v1/warranty/repair-orders", headers=world["headers"])
    row = next(entry for entry in listed.json()["items"] if entry["id"] == repair_id)
    assert row["notes"] == "collection ok" and row["version"] == 4
    assert await _audit_count(db_session, world["tenant_id"], "warranty.repair.updated") == before_audit
    assert await _outbox_count(db_session, world["tenant_id"], "warranty_repair_order") == before_outbox

    collection_mismatch = await client.patch(
        "/api/v1/warranty/repair-orders",
        json={"id": repair_id, "notes": "x", "version": 3},
        headers=world["headers"] | {"If-Match": '"4"'},
    )
    assert collection_mismatch.status_code == 422 and collection_mismatch.json()["code"] == "PRECONDITION_INVALID"
    collection_bad = await client.patch(
        "/api/v1/warranty/repair-orders",
        json={"id": repair_id, "notes": "x"},
        headers=world["headers"] | {"If-Match": "bad"},
    )
    assert collection_bad.status_code == 422 and collection_bad.json()["code"] == "PRECONDITION_INVALID"
    collection_body_stale = await client.patch(
        "/api/v1/warranty/repair-orders",
        json={"id": repair_id, "notes": "x", "version": 2},
        headers=world["headers"],
    )
    assert collection_body_stale.status_code == 412 and collection_body_stale.json()["code"] == "STALE_VERSION"

    by_repair_id = await client.patch(
        "/api/v1/warranty/repair-orders",
        json={"repair_id": repair_id, "notes": "via repair_id"},
        headers=world["headers"] | {"If-Match": '"4"'},
    )
    assert by_repair_id.status_code == 200 and by_repair_id.json()["version"] == 5
    assert by_repair_id.json()["notes"] == "via repair_id"


async def test_extensions_settings_if_match_and_version_row(
    client: Any, world: dict[str, Any], db_session: Any
) -> None:
    before = await client.get("/api/v1/extensions/settings", headers=world["headers"])
    assert before.status_code == 200, before.text
    assert before.json()["version"] == 1
    assert before.headers["etag"] == '"1"'
    assert any(item["key"] == "enabled" for item in before.json()["items"])

    ok = await client.patch(
        "/api/v1/extensions/settings",
        json={"warranty.expiry_scan_days": 30},
        headers=world["headers"] | {"If-Match": before.headers["etag"]},
    )
    assert ok.status_code == 200, ok.text
    assert ok.json()["version"] == 2
    assert _setting_value(ok.json(), "warranty.expiry_scan_days") == 30
    assert (await client.get("/api/v1/extensions/settings", headers=world["headers"])).headers["etag"] == '"2"'

    before_audit = await _audit_count(db_session, world["tenant_id"], "extensions.settings.updated")
    stale = await client.patch(
        "/api/v1/extensions/settings",
        json={"warranty.expiry_scan_days": 60},
        headers=world["headers"] | {"If-Match": before.headers["etag"]},
    )
    assert stale.status_code == 412 and stale.json()["code"] == "STALE_VERSION"
    after_stale = await client.get("/api/v1/extensions/settings", headers=world["headers"])
    assert after_stale.json()["version"] == 2
    assert _setting_value(after_stale.json(), "warranty.expiry_scan_days") == 30
    assert await _audit_count(db_session, world["tenant_id"], "extensions.settings.updated") == before_audit

    bad = await client.patch(
        "/api/v1/extensions/settings",
        json={"claims.allow_unregistered": True},
        headers=world["headers"] | {"If-Match": "bad"},
    )
    assert bad.status_code == 422 and bad.json()["code"] == "PRECONDITION_INVALID"
    mismatch = await client.patch(
        "/api/v1/extensions/settings",
        json={"claims.allow_unregistered": True, "version": 1},
        headers=world["headers"] | {"If-Match": '"2"'},
    )
    assert mismatch.status_code == 422 and mismatch.json()["code"] == "PRECONDITION_INVALID"
    body_stale = await client.patch(
        "/api/v1/extensions/settings",
        json={"claims.allow_unregistered": True, "version": 1},
        headers=world["headers"],
    )
    assert body_stale.status_code == 412 and body_stale.json()["code"] == "STALE_VERSION"

    both = await client.patch(
        "/api/v1/extensions/settings",
        json={"claims.allow_unregistered": True, "version": 2},
        headers=world["headers"] | {"If-Match": '"2"'},
    )
    assert both.status_code == 200 and both.json()["version"] == 3
    assert _setting_value(both.json(), "claims.allow_unregistered") is True

    absent = await client.patch(
        "/api/v1/extensions/settings",
        json={"claims.override_requires_approval": True},
        headers=world["headers"],
    )
    assert absent.status_code == 200 and absent.json()["version"] == 4
    assert _setting_value(absent.json(), "claims.override_requires_approval") is True
