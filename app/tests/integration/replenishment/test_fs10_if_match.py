"""FS-10 If-Match optimistic-concurrency integration tests (live Postgres, rollback-isolated).

Covers every FS-10 PATCH resource family:

* planning rules, time fences, demand plans, demand-plan lines, DRP networks, allocation
  strategies and planning preferences;
* GET ETag -> PATCH If-Match success and version increment; stale -> 412 ``STALE_VERSION`` with
  no row mutation and no outbox event; malformed/mismatched -> 422 ``PRECONDITION_INVALID``;
  absent header preserves the pre-existing update behavior;
* detail GETs (demand plans, DRP networks, preferences) emit ``ETag: "<version>"``; resources
  without a detail GET expose ``version`` on list/create/patch rows;
* planning preferences use the additive version anchor row in ``platform.tenant_setting``.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import func, select

from app.core.models import platform as p
from app.tests.integration.replenishment.conftest import ITEM_A, LOCATION_ID, TENANT_ID, idem

pytestmark = pytest.mark.integration


async def _create_rule(client: Any, **overrides: Any) -> dict[str, Any]:
    body = {
        "code": "MRP-IM", "name": "MRP rule", "engine": "MRP", "allowed_supply_types": ["PURCHASE"],
        "lot_sizing": "LOT_FOR_LOT", "time_fence_days": 0,
        "scopes": [{"scope_type": "LOCATION", "scope_id": str(LOCATION_ID), "include_descendants": False}],
    }
    body.update(overrides)
    response = await client.post("/api/v1/planning-rules", json=body, headers=idem())
    assert response.status_code == 201, response.text
    return response.json()


async def _create_fence(client: Any, **overrides: Any) -> dict[str, Any]:
    body = {"scope_type": "GLOBAL", "fence_days": 10, "behavior": "SLUSHED"}
    body.update(overrides)
    response = await client.post("/api/v1/time-fences", json=body, headers=idem())
    assert response.status_code == 201, response.text
    return response.json()


async def _create_demand_plan(client: Any) -> dict[str, Any]:
    response = await client.post(
        "/api/v1/demand-plans",
        json={
            "method": "MOVING_AVERAGE", "horizon_start": "2026-10-01", "horizon_end": "2026-12-31",
            "bucket_granularity": "WEEK", "scope": {"items": [str(ITEM_A)], "locations": [str(LOCATION_ID)]},
        },
        headers=idem(),
    )
    assert response.status_code == 201, response.text
    return response.json()


async def _create_network(client: Any) -> dict[str, Any]:
    response = await client.post(
        "/api/v1/drp/networks",
        json={"code": "NET-IM", "name": "Network", "status": "ACTIVE", "notes": "initial"},
        headers=idem(),
    )
    assert response.status_code == 201, response.text
    return response.json()


async def _create_strategy(client: Any) -> dict[str, Any]:
    response = await client.post(
        "/api/v1/allocation-strategies",
        json={
            "code": "STR-IM", "name": "Strategy", "method": "PRIORITY", "priority": 100,
            "rules": [{"sequence": 1, "criterion": "REQUIRED_BY_DATE", "direction": "ASC"}],
        },
        headers=idem(),
    )
    assert response.status_code == 201, response.text
    return response.json()


async def _outbox_count(db_session: Any) -> int:
    return int(
        (
            await db_session.execute(
                select(func.count()).select_from(p.outbox_event).where(p.outbox_event.c.tenant_id == TENANT_ID)
            )
        ).scalar_one()
    )


async def test_planning_rule_if_match_roundtrip_and_canonical_alias(client: Any) -> None:
    rule = await _create_rule(client)
    rule_id = rule["id"]
    assert rule["version"] == 1
    listing = await client.get("/api/v1/planning-rules")
    row = next(item for item in listing.json()["items"] if item["id"] == rule_id)
    assert row["version"] == 1

    patched = await client.patch(
        f"/api/v1/planning-rules/{rule_id}",
        json={"name": "Renamed"},
        headers=idem() | {"If-Match": '"1"'},
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["version"] == 2 and patched.json()["name"] == "Renamed"

    stale = await client.patch(
        f"/api/v1/planning-rules/{rule_id}",
        json={"name": "Must not apply"},
        headers=idem() | {"If-Match": '"1"'},
    )
    assert stale.status_code == 412 and stale.json()["code"] == "STALE_VERSION"
    row = next(
        item for item in (await client.get("/api/v1/planning-rules")).json()["items"] if item["id"] == rule_id
    )
    assert row["version"] == 2 and row["name"] == "Renamed"

    for bad in ("abc", "0", "-1", "*"):
        malformed = await client.patch(
            f"/api/v1/planning-rules/{rule_id}",
            json={"name": "Bad"},
            headers=idem() | {"If-Match": bad},
        )
        assert malformed.status_code == 422, (bad, malformed.text)
        assert malformed.json()["code"] == "PRECONDITION_INVALID"

    mismatch = await client.patch(
        f"/api/v1/planning-rules/{rule_id}",
        json={"name": "Mismatch", "version": 1},
        headers=idem() | {"If-Match": '"2"'},
    )
    assert mismatch.status_code == 422 and mismatch.json()["code"] == "PRECONDITION_INVALID"

    absent = await client.patch(
        f"/api/v1/planning-rules/{rule_id}", json={"name": "No precondition"}, headers=idem()
    )
    assert absent.status_code == 200 and absent.json()["version"] == 3

    alias_spelling = await client.patch(
        f"/api/v1/planning-rules/{rule_id}",
        json={"name": "Alias renamed"},
        headers=idem() | {"If-Match": 'W/"3"'},
    )
    assert alias_spelling.status_code == 200 and alias_spelling.json()["version"] == 4

    body_only = await client.patch(
        f"/api/v1/planning-rules/{rule_id}",
        json={"name": "Body version", "version": 4},
        headers=idem(),
    )
    assert body_only.status_code == 200 and body_only.json()["version"] == 5

    unknown = await client.patch(
        f"/api/v1/planning-rules/{uuid4()}",
        json={"name": "Missing"},
        headers=idem() | {"If-Match": '"1"'},
    )
    assert unknown.status_code == 404 and unknown.json()["code"] == "NOT_FOUND"


async def test_time_fence_if_match_roundtrip_and_alias(client: Any) -> None:
    fence = await _create_fence(client)
    fence_id = fence["id"]
    assert fence["version"] == 1
    listing = await client.get("/api/v1/time-fences")
    row = next(item for item in listing.json()["items"] if item["id"] == fence_id)
    assert row["version"] == 1

    patched = await client.patch(
        f"/api/v1/time-fences/{fence_id}",
        json={"fence_days": 7},
        headers=idem() | {"If-Match": "1"},
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["version"] == 2 and patched.json()["fence_days"] == 7

    stale = await client.patch(
        f"/api/v1/time-fences/{fence_id}",
        json={"fence_days": 99},
        headers=idem() | {"If-Match": "1"},
    )
    assert stale.status_code == 412 and stale.json()["code"] == "STALE_VERSION"
    row = next(item for item in (await client.get("/api/v1/time-fences")).json()["items"] if item["id"] == fence_id)
    assert row["version"] == 2 and row["fence_days"] == 7

    malformed = await client.patch(
        f"/api/v1/time-fences/{fence_id}",
        json={"fence_days": 1},
        headers=idem() | {"If-Match": "nope"},
    )
    assert malformed.status_code == 422 and malformed.json()["code"] == "PRECONDITION_INVALID"

    alias_spelling = await client.patch(
        f"/api/v1/time-fences/{fence_id}",
        json={"fence_days": 8},
        headers=idem() | {"If-Match": '"2"'},
    )
    assert alias_spelling.status_code == 200 and alias_spelling.json()["version"] == 3

    absent = await client.patch(f"/api/v1/time-fences/{fence_id}", json={"fence_days": 9}, headers=idem())
    assert absent.status_code == 200 and absent.json()["version"] == 4


async def test_demand_plan_if_match_with_get_etag(client: Any) -> None:
    plan = await _create_demand_plan(client)
    plan_id = plan["id"]
    detail = await client.get(f"/api/v1/demand-plans/{plan_id}")
    assert detail.status_code == 200, detail.text
    assert detail.json()["version"] == 1 and detail.headers["etag"] == '"1"'

    patched = await client.patch(
        f"/api/v1/demand-plans/{plan_id}",
        json={"bucket_granularity": "MONTH"},
        headers=idem() | {"If-Match": detail.headers["etag"]},
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["version"] == 2 and patched.json()["bucket_granularity"] == "MONTH"

    stale = await client.patch(
        f"/api/v1/demand-plans/{plan_id}",
        json={"bucket_granularity": "DAY"},
        headers=idem() | {"If-Match": detail.headers["etag"]},
    )
    assert stale.status_code == 412 and stale.json()["code"] == "STALE_VERSION"
    refreshed = await client.get(f"/api/v1/demand-plans/{plan_id}")
    assert refreshed.json()["version"] == 2
    assert refreshed.json()["bucket_granularity"] == "MONTH"
    assert refreshed.headers["etag"] == '"2"'

    alias_spelling = await client.patch(
        f"/api/v1/demand-plans/{plan_id}",
        json={"bucket_granularity": "DAY"},
        headers=idem() | {"If-Match": refreshed.headers["etag"]},
    )
    assert alias_spelling.status_code == 200 and alias_spelling.json()["version"] == 3

    malformed = await client.patch(
        f"/api/v1/demand-plans/{plan_id}",
        json={"bucket_granularity": "DAY"},
        headers=idem() | {"If-Match": "bad"},
    )
    assert malformed.status_code == 422 and malformed.json()["code"] == "PRECONDITION_INVALID"

    absent = await client.patch(
        f"/api/v1/demand-plans/{plan_id}", json={"bucket_granularity": "WEEK"}, headers=idem()
    )
    assert absent.status_code == 200 and absent.json()["version"] == 4
    alias_get = await client.get(f"/api/v1/demand-plans/{plan_id}")
    assert alias_get.headers["etag"] == '"4"'


async def test_demand_plan_line_if_match_blocks_stale_without_event(
    client: Any, db_session: Any
) -> None:
    fence = await _create_fence(client)
    assert fence["version"] == 1
    plan = await _create_demand_plan(client)
    plan_id = plan["id"]
    calculated = await client.post(f"/api/v1/demand-plans/{plan_id}/calculate", headers=idem())
    assert calculated.status_code == 200, calculated.text
    lines_response = await client.get(f"/api/v1/demand-plans/{plan_id}/lines")
    assert lines_response.status_code == 200, lines_response.text
    line = lines_response.json()["items"][0]
    assert line["version"] == 1

    before = await _outbox_count(db_session)
    success = await client.patch(
        f"/api/v1/demand-plans/{plan_id}/lines/{line['id']}",
        json={"qty_manual_override": "5"},
        headers=idem() | {"If-Match": '"1"'},
    )
    assert success.status_code == 200, success.text
    assert success.json()["version"] == 2
    after_success = await _outbox_count(db_session)
    assert after_success == before + 1, "SLUSHED demand-change override should emit one exception event"

    stale = await client.patch(
        f"/api/v1/demand-plans/{plan_id}/lines/{line['id']}",
        json={"qty_manual_override": "999"},
        headers=idem() | {"If-Match": '"1"'},
    )
    assert stale.status_code == 412 and stale.json()["code"] == "STALE_VERSION"
    assert await _outbox_count(db_session) == after_success, "stale PATCH must not emit events"
    lines_after = await client.get(f"/api/v1/demand-plans/{plan_id}/lines")
    row = next(item for item in lines_after.json()["items"] if item["id"] == line["id"])
    assert row["version"] == 2
    assert Decimal(row["qty_manual_override"]) == Decimal("5")

    malformed = await client.patch(
        f"/api/v1/demand-plans/{plan_id}/lines/{line['id']}",
        json={"qty_manual_override": "1"},
        headers=idem() | {"If-Match": "bad"},
    )
    assert malformed.status_code == 422 and malformed.json()["code"] == "PRECONDITION_INVALID"

    absent = await client.patch(
        f"/api/v1/demand-plans/{plan_id}/lines/{line['id']}",
        json={"qty_manual_override": "6"},
        headers=idem(),
    )
    assert absent.status_code == 200 and absent.json()["version"] == 3


async def test_drp_network_if_match_with_get_etag(client: Any) -> None:
    network = await _create_network(client)
    network_id = network["id"]
    detail = await client.get(f"/api/v1/drp/networks/{network_id}")
    assert detail.status_code == 200, detail.text
    assert detail.json()["version"] == 1 and detail.headers["etag"] == '"1"'

    patched = await client.patch(
        f"/api/v1/drp/networks/{network_id}",
        json={"name": "Renamed"},
        headers=idem() | {"If-Match": detail.headers["etag"]},
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["version"] == 2 and patched.json()["name"] == "Renamed"

    stale = await client.patch(
        f"/api/v1/drp/networks/{network_id}",
        json={"name": "Stale"},
        headers=idem() | {"If-Match": detail.headers["etag"]},
    )
    assert stale.status_code == 412 and stale.json()["code"] == "STALE_VERSION"
    refreshed = await client.get(f"/api/v1/drp/networks/{network_id}")
    assert refreshed.json()["version"] == 2 and refreshed.json()["name"] == "Renamed"
    assert refreshed.headers["etag"] == '"2"'

    alias_spelling = await client.patch(
        f"/api/v1/drp/networks/{network_id}",
        json={"notes": "via alias"},
        headers=idem() | {"If-Match": refreshed.headers["etag"]},
    )
    assert alias_spelling.status_code == 200 and alias_spelling.json()["version"] == 3

    malformed = await client.patch(
        f"/api/v1/drp/networks/{network_id}",
        json={"notes": "bad"},
        headers=idem() | {"If-Match": "nan"},
    )
    assert malformed.status_code == 422 and malformed.json()["code"] == "PRECONDITION_INVALID"

    absent = await client.patch(f"/api/v1/drp/networks/{network_id}", json={"notes": "absent"}, headers=idem())
    assert absent.status_code == 200 and absent.json()["version"] == 4


async def test_allocation_strategy_if_match_roundtrip_and_alias(client: Any) -> None:
    strategy = await _create_strategy(client)
    strategy_id = strategy["id"]
    assert strategy["version"] == 1
    listing = await client.get("/api/v1/allocation-strategies")
    row = next(item for item in listing.json()["items"] if item["id"] == strategy_id)
    assert row["version"] == 1

    patched = await client.patch(
        f"/api/v1/allocation-strategies/{strategy_id}",
        json={"priority": 5},
        headers=idem() | {"If-Match": '"1"'},
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["version"] == 2 and patched.json()["priority"] == 5

    stale = await client.patch(
        f"/api/v1/allocation-strategies/{strategy_id}",
        json={"priority": 99},
        headers=idem() | {"If-Match": '"1"'},
    )
    assert stale.status_code == 412 and stale.json()["code"] == "STALE_VERSION"
    row = next(
        item
        for item in (await client.get("/api/v1/allocation-strategies")).json()["items"]
        if item["id"] == strategy_id
    )
    assert row["version"] == 2 and row["priority"] == 5

    malformed = await client.patch(
        f"/api/v1/allocation-strategies/{strategy_id}",
        json={"priority": 1},
        headers=idem() | {"If-Match": "0"},
    )
    assert malformed.status_code == 422 and malformed.json()["code"] == "PRECONDITION_INVALID"

    alias_spelling = await client.patch(
        f"/api/v1/allocation-strategies/{strategy_id}",
        json={"name": "Alias renamed"},
        headers=idem() | {"If-Match": '"2"'},
    )
    assert alias_spelling.status_code == 200 and alias_spelling.json()["version"] == 3

    absent = await client.patch(
        f"/api/v1/allocation-strategies/{strategy_id}", json={"priority": 7}, headers=idem()
    )
    assert absent.status_code == 200 and absent.json()["version"] == 4


async def test_planning_preferences_if_match_version_anchor(client: Any) -> None:
    initial = await client.get("/api/v1/planning/preferences")
    assert initial.status_code == 200, initial.text
    assert initial.json()["version"] == 1
    assert initial.headers["etag"] == '"1"'

    patched = await client.patch(
        "/api/v1/planning/preferences",
        json={"settings": {"replenishment.horizon_days": 120}},
        headers=idem() | {"If-Match": initial.headers["etag"]},
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["version"] == 2

    refreshed = await client.get("/api/v1/planning/preferences")
    assert refreshed.json()["version"] == 2 and refreshed.headers["etag"] == '"2"'

    stale = await client.patch(
        "/api/v1/planning/preferences",
        json={"settings": {"replenishment.horizon_days": 200}},
        headers=idem() | {"If-Match": initial.headers["etag"]},
    )
    assert stale.status_code == 412 and stale.json()["code"] == "STALE_VERSION"
    assert (await client.get("/api/v1/planning/preferences")).json()["version"] == 2

    malformed = await client.patch(
        "/api/v1/planning/preferences",
        json={"settings": {}},
        headers=idem() | {"If-Match": "bad"},
    )
    assert malformed.status_code == 422 and malformed.json()["code"] == "PRECONDITION_INVALID"

    mismatch = await client.patch(
        "/api/v1/planning/preferences",
        json={"settings": {}, "version": 1},
        headers=idem() | {"If-Match": '"2"'},
    )
    assert mismatch.status_code == 422 and mismatch.json()["code"] == "PRECONDITION_INVALID"

    absent = await client.patch("/api/v1/planning/preferences", json={"settings": {}}, headers=idem())
    assert absent.status_code == 200 and absent.json()["version"] == 3

    body_only = await client.patch(
        "/api/v1/planning/preferences", json={"settings": {}, "version": 3}, headers=idem()
    )
    assert body_only.status_code == 200 and body_only.json()["version"] == 4

    stale_body = await client.patch(
        "/api/v1/planning/preferences", json={"settings": {}, "version": 3}, headers=idem()
    )
    assert stale_body.status_code == 412 and stale_body.json()["code"] == "STALE_VERSION"
