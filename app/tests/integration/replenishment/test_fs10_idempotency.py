"""FS-10 PATCH/DELETE idempotency: required header, replay, conflict, DELETE 204 and alias parity."""

from __future__ import annotations

from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select

from app.core.models import platform as p
from app.modules.replenishment import tables as rt
from app.tests.integration.replenishment.conftest import (
    ITEM_A,
    ITEM_B,
    LOCATION_ID,
    TENANT_ID,
    idem,
)

pytestmark = pytest.mark.integration

#: The 7 canonical PATCH/DELETE operations plus their 7 ``{id}`` auto-registered aliases.
IDEMPOTENT_WRITES: list[tuple[str, str, dict[str, Any] | None]] = [
    ("PATCH", "/api/v1/planning-rules/{rule_id}", {"name": "Updated"}),
    ("PATCH", "/api/v1/planning-rules/{id}", {"name": "Updated"}),
    ("PATCH", "/api/v1/time-fences/{fence_id}", {"fence_days": 5}),
    ("PATCH", "/api/v1/time-fences/{id}", {"fence_days": 5}),
    ("DELETE", "/api/v1/time-fences/{fence_id}", None),
    ("DELETE", "/api/v1/time-fences/{id}", None),
    ("PATCH", "/api/v1/demand-plans/{plan_id}", {"horizon_end": "2027-01-31"}),
    ("PATCH", "/api/v1/demand-plans/{id}", {"horizon_end": "2027-01-31"}),
    ("PATCH", "/api/v1/demand-plans/{plan_id}/lines/{line_id}", {"qty_manual_override": "5"}),
    ("PATCH", "/api/v1/demand-plans/{id}/lines/{line_id}", {"qty_manual_override": "5"}),
    ("PATCH", "/api/v1/drp/networks/{network_id}", {"name": "Network Updated"}),
    ("PATCH", "/api/v1/drp/networks/{id}", {"name": "Network Updated"}),
    ("PATCH", "/api/v1/allocation-strategies/{strategy_id}", {"name": "Strategy Updated"}),
    ("PATCH", "/api/v1/allocation-strategies/{id}", {"name": "Strategy Updated"}),
]


async def _create_rule(client: Any, **overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "code": "MRP1", "name": "MRP rule", "engine": "MRP", "allowed_supply_types": ["PURCHASE"],
        "lot_sizing": "LOT_FOR_LOT", "time_fence_days": 0,
        "scopes": [{"scope_type": "LOCATION", "scope_id": str(LOCATION_ID), "include_descendants": False}],
    }
    body.update(overrides)
    response = await client.post("/api/v1/planning-rules", json=body, headers=idem())
    assert response.status_code == 201, response.text
    return response.json()


async def _create_fence(client: Any, *, scope_id: str | None = None, **overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "scope_type": "GLOBAL", "fence_days": 10, "behavior": "SLUSHED", "demand_change_threshold": "20",
    }
    if scope_id is not None:
        body.update({"scope_type": "ITEM", "scope_id": scope_id})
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


async def _create_demand_plan_with_line(client: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    plan = await _create_demand_plan(client)
    calculated = await client.post(f"/api/v1/demand-plans/{plan['id']}/calculate", headers=idem())
    assert calculated.status_code == 200, calculated.text
    lines = await client.get(f"/api/v1/demand-plans/{plan['id']}/lines")
    assert lines.status_code == 200 and lines.json()["count"] > 0, lines.text
    return plan, lines.json()["items"][0]


async def _create_network(client: Any) -> dict[str, Any]:
    response = await client.post(
        "/api/v1/drp/networks",
        json={"code": "NET1", "name": "Network", "effective_from": "2026-01-01"},
        headers=idem(),
    )
    assert response.status_code == 201, response.text
    return response.json()


async def _create_strategy(client: Any) -> dict[str, Any]:
    response = await client.post(
        "/api/v1/allocation-strategies",
        json={
            "code": "PRIO1", "name": "Priority", "method": "PRIORITY", "fefo_enabled": True,
            "rules": [{"sequence": 1, "criterion": "REQUIRED_BY_DATE", "direction": "ASC"}],
        },
        headers=idem(),
    )
    assert response.status_code == 201, response.text
    return response.json()


async def _row(db_session: Any, table: Any, row_id: str) -> dict[str, Any]:
    result = await db_session.execute(select(table).where(table.c.id == UUID(row_id)))
    return dict(result.mappings().one())


async def _idempotency_record(db_session: Any, *, endpoint_id: str, key: str) -> dict[str, Any]:
    result = await db_session.execute(
        select(p.idempotency_key).where(
            p.idempotency_key.c.tenant_id == TENANT_ID,
            p.idempotency_key.c.endpoint_id == endpoint_id,
            p.idempotency_key.c.key_value == key,
        )
    )
    return dict(result.mappings().one())


@pytest.mark.parametrize(("method", "path_template", "body"), IDEMPOTENT_WRITES)
async def test_patch_delete_require_idempotency_key(
    client: Any, method: str, path_template: str, body: dict[str, Any] | None
) -> None:
    values = {
        "id": uuid4(), "rule_id": uuid4(), "fence_id": uuid4(), "plan_id": uuid4(),
        "line_id": uuid4(), "network_id": uuid4(), "strategy_id": uuid4(),
    }
    path = path_template.format(**values)
    omit = {"X-Test-Omit-Idempotency-Key": "1"}
    if method == "DELETE":
        response = await client.delete(path, headers=omit)
    else:
        response = await client.patch(path, json=body, headers=omit)
    # The repo-wide error handler maps a missing mandatory Idempotency-Key to the stable
    # 400 IDEMPOTENCY_KEY_REQUIRED client error (framework validation originally reports 422).
    assert response.status_code == 400, response.text
    assert response.json()["code"] == "IDEMPOTENCY_KEY_REQUIRED"
    assert "Idempotency-Key" in response.text


async def test_planning_rule_patch_replay_conflict_and_record(client: Any, db_session: Any) -> None:
    rule = await _create_rule(client)
    key = uuid4().hex
    url = f"/api/v1/planning-rules/{rule['id']}"
    first = await client.patch(url, json={"name": "Renamed"}, headers={"Idempotency-Key": key})
    assert first.status_code == 200, first.text
    assert first.json()["name"] == "Renamed"
    version = first.json()["version"]

    replay = await client.patch(url, json={"name": "Renamed"}, headers={"Idempotency-Key": key})
    assert replay.status_code == 200 and replay.json() == first.json()
    row = await _row(db_session, rt.planning_rule, rule["id"])
    assert row["name"] == "Renamed" and row["version"] == version, "replay must not re-apply the mutation"

    record = await _idempotency_record(db_session, endpoint_id="planning:rules:update", key=key)
    assert record["status"] == "COMPLETED"
    assert record["response_status"] == 200
    assert str(record["resource_id"]) == rule["id"]

    conflict = await client.patch(url, json={"name": "Different"}, headers={"Idempotency-Key": key})
    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["code"] == "IDEMPOTENCY_KEY_REUSED"
    row_after = await _row(db_session, rt.planning_rule, rule["id"])
    assert row_after["name"] == "Renamed" and row_after["version"] == version


async def test_time_fence_patch_and_delete_204_replay(client: Any, db_session: Any) -> None:
    fence = await _create_fence(client)
    patch_url = f"/api/v1/time-fences/{fence['id']}"
    patch_key = uuid4().hex
    patched = await client.patch(patch_url, json={"fence_days": 7}, headers={"Idempotency-Key": patch_key})
    assert patched.status_code == 200 and patched.json()["fence_days"] == 7, patched.text
    assert (await client.patch(patch_url, json={"fence_days": 7}, headers={"Idempotency-Key": patch_key})).json() == patched.json()
    patch_record = await _idempotency_record(db_session, endpoint_id="planning:time-fences:update", key=patch_key)
    assert patch_record["status"] == "COMPLETED" and patch_record["response_status"] == 200
    assert str(patch_record["resource_id"]) == fence["id"]
    conflict = await client.patch(patch_url, json={"fence_days": 8}, headers={"Idempotency-Key": patch_key})
    assert conflict.status_code == 409 and conflict.json()["code"] == "IDEMPOTENCY_KEY_REUSED"

    delete_key = uuid4().hex
    deleted = await client.delete(patch_url, headers={"Idempotency-Key": delete_key})
    assert deleted.status_code == 204, deleted.text
    assert deleted.content == b"", "DELETE 204 must not carry a JSON body"
    row = await _row(db_session, rt.time_fence, fence["id"])
    assert row["is_active"] is False
    version_after_delete = row["version"]

    replay = await client.delete(patch_url, headers={"Idempotency-Key": delete_key})
    assert replay.status_code == 204, replay.text
    assert replay.content == b"", "DELETE replay must emit an empty 204, not a JSON body"
    row_after = await _row(db_session, rt.time_fence, fence["id"])
    assert row_after["is_active"] is False, "replay must not resurrect the deactivated fence"
    assert row_after["version"] == version_after_delete, "DELETE replay must not re-apply the mutation"

    record = await _idempotency_record(db_session, endpoint_id="planning:time-fences:delete", key=delete_key)
    assert record["status"] == "COMPLETED"
    assert record["response_status"] == 204
    assert record["response_body"] == {}
    assert str(record["resource_id"]) == fence["id"]


async def test_demand_plan_patch_replay_and_conflict(client: Any, db_session: Any) -> None:
    plan = await _create_demand_plan(client)
    key = uuid4().hex
    url = f"/api/v1/demand-plans/{plan['id']}"
    first = await client.patch(url, json={"horizon_end": "2027-01-31"}, headers={"Idempotency-Key": key})
    assert first.status_code == 200 and first.json()["horizon_end"] == "2027-01-31", first.text
    version = first.json()["version"]
    replay = await client.patch(url, json={"horizon_end": "2027-01-31"}, headers={"Idempotency-Key": key})
    assert replay.status_code == 200 and replay.json() == first.json()
    row = await _row(db_session, rt.demand_plan, plan["id"])
    assert row["version"] == version
    record = await _idempotency_record(db_session, endpoint_id="planning:demand-plans:update", key=key)
    assert record["status"] == "COMPLETED" and str(record["resource_id"]) == plan["id"]
    conflict = await client.patch(url, json={"horizon_end": "2027-02-28"}, headers={"Idempotency-Key": key})
    assert conflict.status_code == 409 and conflict.json()["code"] == "IDEMPOTENCY_KEY_REUSED"


async def test_demand_plan_line_override_replay_and_conflict(client: Any, db_session: Any) -> None:
    plan, line = await _create_demand_plan_with_line(client)
    key = uuid4().hex
    url = f"/api/v1/demand-plans/{plan['id']}/lines/{line['id']}"
    first = await client.patch(
        url, json={"qty_manual_override": "5", "reason": "promo"}, headers={"Idempotency-Key": key}
    )
    assert first.status_code == 200, first.text
    assert first.json()["id"] == line["id"]
    assert Decimal(first.json()["qty_manual_override"]) == Decimal("5")
    version = first.json()["version"]
    replay = await client.patch(
        url, json={"qty_manual_override": "5", "reason": "promo"}, headers={"Idempotency-Key": key}
    )
    assert replay.status_code == 200 and replay.json() == first.json()
    row = await _row(db_session, rt.demand_plan_line, line["id"])
    assert Decimal(row["qty_manual_override"]) == Decimal("5") and row["version"] == version
    record = await _idempotency_record(db_session, endpoint_id="planning:demand-plans:override-line", key=key)
    assert record["status"] == "COMPLETED" and record["response_status"] == 200
    assert str(record["resource_id"]) == line["id"]
    conflict = await client.patch(
        url, json={"qty_manual_override": "6", "reason": "promo"}, headers={"Idempotency-Key": key}
    )
    assert conflict.status_code == 409 and conflict.json()["code"] == "IDEMPOTENCY_KEY_REUSED"
    row_after = await _row(db_session, rt.demand_plan_line, line["id"])
    assert Decimal(row_after["qty_manual_override"]) == Decimal("5") and row_after["version"] == version


async def test_drp_network_patch_replay_and_conflict(client: Any, db_session: Any) -> None:
    network = await _create_network(client)
    key = uuid4().hex
    url = f"/api/v1/drp/networks/{network['id']}"
    first = await client.patch(url, json={"name": "Renamed"}, headers={"Idempotency-Key": key})
    assert first.status_code == 200 and first.json()["name"] == "Renamed", first.text
    version = first.json()["version"]
    replay = await client.patch(url, json={"name": "Renamed"}, headers={"Idempotency-Key": key})
    assert replay.status_code == 200 and replay.json() == first.json()
    row = await _row(db_session, rt.drp_network, network["id"])
    assert row["name"] == "Renamed" and row["version"] == version
    record = await _idempotency_record(db_session, endpoint_id="planning:networks:update", key=key)
    assert record["status"] == "COMPLETED" and str(record["resource_id"]) == network["id"]
    conflict = await client.patch(url, json={"name": "Other"}, headers={"Idempotency-Key": key})
    assert conflict.status_code == 409 and conflict.json()["code"] == "IDEMPOTENCY_KEY_REUSED"


async def test_allocation_strategy_patch_replay_and_conflict(client: Any, db_session: Any) -> None:
    strategy = await _create_strategy(client)
    key = uuid4().hex
    url = f"/api/v1/allocation-strategies/{strategy['id']}"
    first = await client.patch(url, json={"name": "Renamed", "priority": 5}, headers={"Idempotency-Key": key})
    assert first.status_code == 200 and first.json()["name"] == "Renamed", first.text
    assert first.json()["priority"] == 5
    version = first.json()["version"]
    replay = await client.patch(
        url, json={"name": "Renamed", "priority": 5}, headers={"Idempotency-Key": key}
    )
    assert replay.status_code == 200 and replay.json() == first.json()
    row = await _row(db_session, rt.allocation_strategy, strategy["id"])
    assert row["name"] == "Renamed" and row["version"] == version
    record = await _idempotency_record(db_session, endpoint_id="planning:strategies:update", key=key)
    assert record["status"] == "COMPLETED" and str(record["resource_id"]) == strategy["id"]
    conflict = await client.patch(url, json={"name": "Other", "priority": 5}, headers={"Idempotency-Key": key})
    assert conflict.status_code == 409 and conflict.json()["code"] == "IDEMPOTENCY_KEY_REUSED"


async def test_canonical_id_aliases_share_replay_semantics(client: Any, db_session: Any) -> None:
    """The ``{id}`` alias spellings inherit the canonical handler, endpoint id and fingerprint scope."""
    rule = await _create_rule(client)
    key = uuid4().hex
    alias_url = f"/api/v1/planning-rules/{rule['id']}"  # alias template /api/v1/planning-rules/{id}
    first = await client.patch(alias_url, json={"name": "Alias Renamed"}, headers={"Idempotency-Key": key})
    assert first.status_code == 200 and first.json()["name"] == "Alias Renamed", first.text
    replay = await client.patch(alias_url, json={"name": "Alias Renamed"}, headers={"Idempotency-Key": key})
    assert replay.status_code == 200 and replay.json() == first.json()
    record = await _idempotency_record(db_session, endpoint_id="planning:rules:update", key=key)
    assert record["status"] == "COMPLETED" and str(record["resource_id"]) == rule["id"]
    conflict = await client.patch(alias_url, json={"name": "Alias Different"}, headers={"Idempotency-Key": key})
    assert conflict.status_code == 409 and conflict.json()["code"] == "IDEMPOTENCY_KEY_REUSED"

    fence_a = await _create_fence(client, scope_id=str(ITEM_A))
    fence_b = await _create_fence(client, scope_id=str(ITEM_B))
    delete_key = uuid4().hex
    alias_delete = f"/api/v1/time-fences/{fence_a['id']}"  # alias template /api/v1/time-fences/{id}
    deleted = await client.delete(alias_delete, headers={"Idempotency-Key": delete_key})
    assert deleted.status_code == 204 and deleted.content == b""
    replay_delete = await client.delete(alias_delete, headers={"Idempotency-Key": delete_key})
    assert replay_delete.status_code == 204 and replay_delete.content == b""
    row_a = await _row(db_session, rt.time_fence, fence_a["id"])
    assert row_a["is_active"] is False
    record = await _idempotency_record(db_session, endpoint_id="planning:time-fences:delete", key=delete_key)
    assert record["response_status"] == 204 and record["response_body"] == {}
    # The second fence only sees one deactivation because the stored DELETE 204 replays.
    version_b = (await _row(db_session, rt.time_fence, fence_b["id"]))["version"]
    second_key = uuid4().hex
    first_b = await client.delete(f"/api/v1/time-fences/{fence_b['id']}", headers={"Idempotency-Key": second_key})
    assert first_b.status_code == 204 and first_b.content == b""
    version_after = (await _row(db_session, rt.time_fence, fence_b["id"]))["version"]
    assert version_after == version_b + 1
    replay_b = await client.delete(f"/api/v1/time-fences/{fence_b['id']}", headers={"Idempotency-Key": second_key})
    assert replay_b.status_code == 204 and replay_b.content == b""
    assert (await _row(db_session, rt.time_fence, fence_b["id"]))["version"] == version_after
