"""FS-11 WMS If-Match optimistic concurrency enforcement on every PATCH route.

Covers: warehouses/{id}, item-stock-locations, pick-strategies, putaway-strategies,
wave-release-schedules, wms/carts/{id}, wms/device-sessions/{id}/heartbeat.
"""

from __future__ import annotations

from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import text

pytestmark = pytest.mark.integration


async def _audit_count(db_session: Any, tenant_id: Any, action: str) -> int:
    value = await db_session.scalar(
        text(
            "SELECT count(*) FROM platform.audit_event "
            "WHERE tenant_id = :t AND action = :action"
        ),
        {"t": tenant_id, "action": action},
    )
    return int(value or 0)


async def test_warehouse_get_etag_if_match_stale_malformed_and_body_version(
    client: Any, seeded: dict[str, Any], db_session: Any
) -> None:
    tenant = seeded["tenant_id"]
    warehouse_id = seeded["warehouse_id"]
    detail = await client.get(f"/api/v1/warehouses/{warehouse_id}")
    assert detail.status_code == 200, detail.text
    assert detail.json()["version"] == 1
    assert detail.headers["etag"] == '"1"'

    ok = await client.patch(
        f"/api/v1/warehouses/{warehouse_id}",
        json={"name": "WMS W1 v2"},
        headers={"If-Match": detail.headers["etag"]},
    )
    assert ok.status_code == 200, ok.text
    assert ok.json()["version"] == 2 and ok.json()["name"] == "WMS W1 v2"
    refreshed = await client.get(f"/api/v1/warehouses/{warehouse_id}")
    assert refreshed.headers["etag"] == '"2"'

    before_audit = await _audit_count(db_session, tenant, "warehouse.updated")
    stale = await client.patch(
        f"/api/v1/warehouses/{warehouse_id}",
        json={"name": "SHOULD NOT APPLY"},
        headers={"If-Match": detail.headers["etag"]},
    )
    assert stale.status_code == 412, stale.text
    assert stale.json()["code"] == "STALE_VERSION"
    after_stale = await client.get(f"/api/v1/warehouses/{warehouse_id}")
    assert after_stale.json()["name"] == "WMS W1 v2"
    assert after_stale.json()["version"] == 2
    assert await _audit_count(db_session, tenant, "warehouse.updated") == before_audit

    for malformed in ("abc", "0", "-1", "1.5", '"1', "1,2", "*"):
        bad = await client.patch(
            f"/api/v1/warehouses/{warehouse_id}",
            json={"name": "bad"},
            headers={"If-Match": malformed},
        )
        assert bad.status_code == 422, (malformed, bad.text)
        assert bad.json()["code"] == "PRECONDITION_INVALID"
    assert (await client.get(f"/api/v1/warehouses/{warehouse_id}")).json()["version"] == 2

    mismatch = await client.patch(
        f"/api/v1/warehouses/{warehouse_id}",
        json={"name": "mismatch", "version": 1},
        headers={"If-Match": '"2"'},
    )
    assert mismatch.status_code == 422, mismatch.text
    assert mismatch.json()["code"] == "PRECONDITION_INVALID"

    # Absent header preserves existing behavior; body version remains usable as a guard.
    body_stale = await client.patch(
        f"/api/v1/warehouses/{warehouse_id}", json={"name": "stale body", "version": 1}
    )
    assert body_stale.status_code == 412 and body_stale.json()["code"] == "STALE_VERSION"
    body_ok = await client.patch(
        f"/api/v1/warehouses/{warehouse_id}", json={"name": "body guarded", "version": 2}
    )
    assert body_ok.status_code == 200 and body_ok.json()["version"] == 3

    weak = await client.patch(
        f"/api/v1/warehouses/{warehouse_id}",
        json={"timezone": "America/New_York"},
        headers={"If-Match": 'W/"3"'},
    )
    assert weak.status_code == 200, weak.text
    assert weak.json()["version"] == 4

    absent = await client.patch(f"/api/v1/warehouses/{warehouse_id}", json={"timezone": "UTC"})
    assert absent.status_code == 200 and absent.json()["version"] == 5


async def test_item_stock_locations_if_match_body_version_and_stale(
    client: Any, seeded: dict[str, Any], db_session: Any
) -> None:
    tenant = seeded["tenant_id"]
    created = await client.post(
        "/api/v1/item-stock-locations",
        json={
            "item_id": seeded["item_id"],
            "location_id": seeded["location_id"],
            "bin_id": seeded["pick_bin"],
            "min_qty": "2",
            "max_qty": "20",
            "is_primary": True,
        },
    )
    assert created.status_code == 201, created.text
    stock_id = created.json()["id"]
    assert created.json()["version"] == 1
    listed = await client.get("/api/v1/item-stock-locations")
    row = next(item for item in listed.json()["items"] if item["id"] == stock_id)
    assert row["version"] == 1

    ok = await client.patch(
        "/api/v1/item-stock-locations",
        json={"id": stock_id, "max_qty": "30"},
        headers={"If-Match": '"1"'},
    )
    assert ok.status_code == 200, ok.text
    assert ok.json()["version"] == 2 and ok.json()["max_qty"].startswith("30")

    before_audit = await _audit_count(db_session, tenant, "stock-locations.updated")
    stale = await client.patch(
        "/api/v1/item-stock-locations",
        json={"id": stock_id, "max_qty": "999"},
        headers={"If-Match": '"1"'},
    )
    assert stale.status_code == 412 and stale.json()["code"] == "STALE_VERSION"
    row = next(item for item in (await client.get("/api/v1/item-stock-locations")).json()["items"]
               if item["id"] == stock_id)
    assert row["max_qty"].startswith("30") and row["version"] == 2
    assert await _audit_count(db_session, tenant, "stock-locations.updated") == before_audit

    bad = await client.patch(
        "/api/v1/item-stock-locations",
        json={"id": stock_id, "max_qty": "40"},
        headers={"If-Match": "not-a-version"},
    )
    assert bad.status_code == 422 and bad.json()["code"] == "PRECONDITION_INVALID"

    mismatch = await client.patch(
        "/api/v1/item-stock-locations",
        json={"id": stock_id, "max_qty": "40", "version": 1},
        headers={"If-Match": '"2"'},
    )
    assert mismatch.status_code == 422 and mismatch.json()["code"] == "PRECONDITION_INVALID"

    body_stale = await client.patch(
        "/api/v1/item-stock-locations", json={"id": stock_id, "max_qty": "41", "version": 1}
    )
    assert body_stale.status_code == 412 and body_stale.json()["code"] == "STALE_VERSION"
    both = await client.patch(
        "/api/v1/item-stock-locations",
        json={"id": stock_id, "max_qty": "42", "version": 2},
        headers={"If-Match": '"2"'},
    )
    assert both.status_code == 200 and both.json()["version"] == 3

    absent = await client.patch("/api/v1/item-stock-locations", json={"id": stock_id, "max_qty": "43"})
    assert absent.status_code == 200 and absent.json()["version"] == 4


async def test_pick_and_putaway_strategies_if_match_including_rules_only_update(
    client: Any, seeded: dict[str, Any], db_session: Any
) -> None:
    tenant = seeded["tenant_id"]
    pick_id = seeded["pick_strategy_id"]
    pick_list = await client.get("/api/v1/pick-strategies")
    pick = next(item for item in pick_list.json()["items"] if item["id"] == pick_id)
    assert pick["version"] == 1

    ok = await client.patch(
        "/api/v1/pick-strategies",
        json={
            "id": pick_id,
            "priority": 5,
            "rules": [{"sequence": 1, "zone_id": seeded["zone_id"], "sort_direction": "LIFO"}],
        },
        headers={"If-Match": '"1"'},
    )
    assert ok.status_code == 200, ok.text
    assert ok.json()["version"] == 2 and ok.json()["priority"] == 5
    assert [rule["sort_direction"] for rule in ok.json()["rules"]] == ["LIFO"]

    before_audit = await _audit_count(db_session, tenant, "pick-strategies.updated")
    stale = await client.patch(
        "/api/v1/pick-strategies",
        json={"id": pick_id, "priority": 99, "rules": [{"sequence": 1, "sort_direction": "FIFO"}]},
        headers={"If-Match": '"1"'},
    )
    assert stale.status_code == 412 and stale.json()["code"] == "STALE_VERSION"
    pick = next(item for item in (await client.get("/api/v1/pick-strategies")).json()["items"]
                if item["id"] == pick_id)
    assert pick["version"] == 2 and pick["priority"] == 5
    current = await client.patch(
        "/api/v1/pick-strategies",
        json={"id": pick_id, "rules": [{"sequence": 1, "sort_direction": "FEFO"}]},
        headers={"If-Match": '"2"'},
    )
    assert current.status_code == 200, current.text
    # A rules-only patch still touches and increments the strategy row version.
    assert current.json()["version"] == 3
    assert [rule["sort_direction"] for rule in current.json()["rules"]] == ["FEFO"]
    assert await _audit_count(db_session, tenant, "pick-strategies.updated") == before_audit + 1

    bad = await client.patch(
        "/api/v1/pick-strategies",
        json={"id": pick_id, "priority": 1},
        headers={"If-Match": "bogus"},
    )
    assert bad.status_code == 422 and bad.json()["code"] == "PRECONDITION_INVALID"
    absent = await client.patch("/api/v1/pick-strategies", json={"id": pick_id, "priority": 1})
    assert absent.status_code == 200 and absent.json()["version"] == 4

    putaway_id = seeded["putaway_strategy_id"]
    putaway_list = await client.get("/api/v1/putaway-strategies")
    putaway = next(item for item in putaway_list.json()["items"] if item["id"] == putaway_id)
    assert putaway["version"] == 1
    ok = await client.patch(
        "/api/v1/putaway-strategies",
        json={"id": putaway_id, "priority": 7},
        headers={"If-Match": '"1"'},
    )
    assert ok.status_code == 200 and ok.json()["version"] == 2 and ok.json()["priority"] == 7
    stale = await client.patch(
        "/api/v1/putaway-strategies",
        json={"id": putaway_id, "priority": 99},
        headers={"If-Match": '"1"'},
    )
    assert stale.status_code == 412 and stale.json()["code"] == "STALE_VERSION"
    putaway = next(item for item in (await client.get("/api/v1/putaway-strategies")).json()["items"]
                   if item["id"] == putaway_id)
    assert putaway["priority"] == 7 and putaway["version"] == 2
    bad = await client.patch(
        "/api/v1/putaway-strategies",
        json={"id": putaway_id, "priority": 1},
        headers={"If-Match": "nan"},
    )
    assert bad.status_code == 422 and bad.json()["code"] == "PRECONDITION_INVALID"
    mismatch = await client.patch(
        "/api/v1/putaway-strategies",
        json={"id": putaway_id, "priority": 1, "version": 1},
        headers={"If-Match": '"2"'},
    )
    assert mismatch.status_code == 422 and mismatch.json()["code"] == "PRECONDITION_INVALID"


async def test_wave_release_schedule_if_match(client: Any, seeded: dict[str, Any], db_session: Any) -> None:
    tenant = seeded["tenant_id"]
    created = await client.post(
        "/api/v1/wave-release-schedules",
        json={
            "code": f"SCH-{uuid4().hex[:6].upper()}",
            "name": "Schedule 1",
            "cron_expr": "0 6 * * *",
            "location_id": seeded["location_id"],
        },
    )
    assert created.status_code == 201, created.text
    schedule_id = created.json()["id"]
    assert created.json()["version"] == 1
    listed = await client.get("/api/v1/wave-release-schedules")
    schedule = next(item for item in listed.json()["items"] if item["id"] == schedule_id)
    assert schedule["version"] == 1

    ok = await client.patch(
        "/api/v1/wave-release-schedules",
        json={"id": schedule_id, "name": "Schedule 2"},
        headers={"If-Match": '"1"'},
    )
    assert ok.status_code == 200, ok.text
    assert ok.json()["version"] == 2 and ok.json()["name"] == "Schedule 2"

    before_audit = await _audit_count(db_session, tenant, "wave_release_schedule.updated")
    stale = await client.patch(
        "/api/v1/wave-release-schedules",
        json={"id": schedule_id, "name": "SHOULD NOT APPLY"},
        headers={"If-Match": '"1"'},
    )
    assert stale.status_code == 412 and stale.json()["code"] == "STALE_VERSION"
    schedule = next(item for item in (await client.get("/api/v1/wave-release-schedules")).json()["items"]
                    if item["id"] == schedule_id)
    assert schedule["name"] == "Schedule 2" and schedule["version"] == 2
    assert await _audit_count(db_session, tenant, "wave_release_schedule.updated") == before_audit

    bad = await client.patch(
        "/api/v1/wave-release-schedules",
        json={"id": schedule_id, "name": "x"},
        headers={"If-Match": "version-2"},
    )
    assert bad.status_code == 422 and bad.json()["code"] == "PRECONDITION_INVALID"
    mismatch = await client.patch(
        "/api/v1/wave-release-schedules",
        json={"id": schedule_id, "name": "x", "version": 1},
        headers={"If-Match": '"2"'},
    )
    assert mismatch.status_code == 422 and mismatch.json()["code"] == "PRECONDITION_INVALID"
    absent = await client.patch(
        "/api/v1/wave-release-schedules", json={"id": schedule_id, "name": "Schedule 3"}
    )
    assert absent.status_code == 200 and absent.json()["version"] == 3


async def test_carts_and_device_session_heartbeat_if_match(
    client: Any, seeded: dict[str, Any], db_session: Any
) -> None:
    tenant = seeded["tenant_id"]
    cart = await client.post("/api/v1/wms/carts", json={"location_id": seeded["location_id"]})
    assert cart.status_code == 201, cart.text
    cart_id = cart.json()["id"]
    assert cart.json()["version"] == 1
    listed = await client.get("/api/v1/wms/carts")
    row = next(item for item in listed.json()["items"] if item["id"] == cart_id)
    assert row["version"] == 1

    ok = await client.patch(
        f"/api/v1/wms/carts/{cart_id}",
        json={"status": "IN_USE", "assigned_user_id": seeded["app_user_id"]},
        headers={"If-Match": '"1"'},
    )
    assert ok.status_code == 200, ok.text
    assert ok.json()["version"] == 2 and ok.json()["status"] == "IN_USE"

    before_audit = await _audit_count(db_session, tenant, "cart.updated")
    stale = await client.patch(
        f"/api/v1/wms/carts/{cart_id}",
        json={"status": "CLOSED"},
        headers={"If-Match": '"1"'},
    )
    assert stale.status_code == 412 and stale.json()["code"] == "STALE_VERSION"
    row = next(item for item in (await client.get("/api/v1/wms/carts")).json()["items"]
               if item["id"] == cart_id)
    assert row["status"] == "IN_USE" and row["version"] == 2 and row["closed_at"] is None
    assert await _audit_count(db_session, tenant, "cart.updated") == before_audit

    bad = await client.patch(
        f"/api/v1/wms/carts/{cart_id}", json={"status": "OPEN"}, headers={"If-Match": "bad"}
    )
    assert bad.status_code == 422 and bad.json()["code"] == "PRECONDITION_INVALID"
    mismatch = await client.patch(
        f"/api/v1/wms/carts/{cart_id}",
        json={"status": "OPEN", "version": 1},
        headers={"If-Match": '"2"'},
    )
    assert mismatch.status_code == 422 and mismatch.json()["code"] == "PRECONDITION_INVALID"
    body_only = await client.patch(
        f"/api/v1/wms/carts/{cart_id}", json={"status": "IN_USE", "version": 2}
    )
    assert body_only.status_code == 200 and body_only.json()["version"] == 3
    absent = await client.patch(
        f"/api/v1/wms/carts/{cart_id}", json={"assigned_user_id": seeded["app_user_id"]}
    )
    assert absent.status_code == 200 and absent.json()["version"] == 4

    session = await client.post(
        "/api/v1/wms/device-sessions",
        json={"warehouse_id": seeded["warehouse_id"], "user_id": seeded["app_user_id"]},
    )
    assert session.status_code == 201, session.text
    session_id = session.json()["id"]
    assert session.json()["version"] == 1

    beat = await client.patch(
        f"/api/v1/wms/device-sessions/{session_id}/heartbeat", headers={"If-Match": '"1"'}
    )
    assert beat.status_code == 200, beat.text
    assert beat.json()["version"] == 2
    row = (
        await db_session.execute(
            text(
                "SELECT version, last_seen_at FROM wms.device_session "
                "WHERE tenant_id = :t AND id = :id"
            ),
            {"t": tenant, "id": session_id},
        )
    ).mappings().one()
    seen_before_stale = row["last_seen_at"]
    stale = await client.patch(
        f"/api/v1/wms/device-sessions/{session_id}/heartbeat", headers={"If-Match": '"1"'}
    )
    assert stale.status_code == 412 and stale.json()["code"] == "STALE_VERSION"
    row = (
        await db_session.execute(
            text(
                "SELECT version, last_seen_at FROM wms.device_session "
                "WHERE tenant_id = :t AND id = :id"
            ),
            {"t": tenant, "id": session_id},
        )
    ).mappings().one()
    assert row["version"] == 2
    assert row["last_seen_at"] == seen_before_stale
    bad = await client.patch(
        f"/api/v1/wms/device-sessions/{session_id}/heartbeat", headers={"If-Match": "oops"}
    )
    assert bad.status_code == 422 and bad.json()["code"] == "PRECONDITION_INVALID"
    absent = await client.patch(f"/api/v1/wms/device-sessions/{session_id}/heartbeat")
    assert absent.status_code == 200 and absent.json()["version"] == 3
