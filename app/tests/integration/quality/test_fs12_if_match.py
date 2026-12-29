"""FS-12 ``If-Match`` optimistic concurrency on the six mutable PATCH operations.

Plans and triggers have both collection and by-id PATCH; queues are PATCHed at the collection path;
settings are an aggregate of the tenant's ``platform.tenant_setting`` quality rows. Covers GET ETag
(or list-item version for queues/triggers, which have no GET detail route) -> PATCH If-Match success
with version increment, stale 412 ``STALE_VERSION`` with no mutation/event/audit, malformed 422
``PRECONDITION_INVALID``, body/header mismatch 422, and absent header preserving existing behaviour.
"""

from __future__ import annotations

import uuid
from typing import Any
from uuid import UUID

import pytest
from sqlalchemy import func, select

from app.core.models import platform as platform_models
from app.tests.integration.quality.conftest import (
    create_active_spec,
    create_plan,
    idem,
)

pytestmark = pytest.mark.integration

MALFORMED = ("not-a-version", "0", "-1", "*", '"2', '2"', "1, 2", "  ")


def _assert_problem(response: Any, status: int, code: str, context: str) -> None:
    assert response.status_code == status, (context, response.status_code, response.text)
    assert response.json()["code"] == code, (context, response.text)


async def _event_count(db_session: Any, tenant_id: Any, event_type: str, aggregate_id: str) -> int:
    table = platform_models.metadata.tables["platform.outbox_event"]
    return int(
        await db_session.scalar(
            select(func.count())
            .select_from(table)
            .where(
                table.c.tenant_id == UUID(str(tenant_id)),
                table.c.event_type == event_type,
                table.c.aggregate_id == UUID(str(aggregate_id)),
            )
        )
        or 0
    )


async def _audit_count(db_session: Any, tenant_id: Any, action: str) -> int:
    table = platform_models.metadata.tables["platform.audit_event"]
    return int(
        await db_session.scalar(
            select(func.count())
            .select_from(table)
            .where(table.c.tenant_id == UUID(str(tenant_id)), table.c.action == action)
        )
        or 0
    )


async def _get_plan(client: Any, plan_id: str) -> dict[str, Any]:
    response = await client.get(f"/api/v1/quality/inspection-plans/{plan_id}")
    assert response.status_code == 200, response.text
    body = response.json()
    assert isinstance(body.get("version"), int)
    assert body["version"] == body["plan"]["version"]
    assert response.headers.get("etag") == f'"{body["version"]}"'
    return body


async def _create_queue(client: Any, code: str | None = None) -> dict[str, Any]:
    response = await client.post(
        "/api/v1/quality/inspection-queues",
        json={"code": code or f"Q-{uuid.uuid4().hex[:6]}", "name": "Queue one", "assignment_strategy": "MANUAL"},
        headers=idem(),
    )
    assert response.status_code == 201, response.text
    return response.json()["queue"]


async def _list_item(client: Any, path: str, item_id: str) -> dict[str, Any]:
    response = await client.get(path)
    assert response.status_code == 200, response.text
    matches = [item for item in response.json()["items"] if item["id"] == item_id]
    assert len(matches) == 1, response.text
    assert isinstance(matches[0].get("version"), int), matches[0]
    return matches[0]


async def _create_trigger(client: Any, plan_id: str) -> dict[str, Any]:
    response = await client.post(
        "/api/v1/quality/inspection-triggers",
        json={"inspection_plan_id": plan_id, "trigger_event": "ITEM_RECEIPT", "priority": 1},
        headers=idem(),
    )
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["version"] == body["trigger"]["version"]
    return body["trigger"]


async def test_plan_patch_by_id_if_match_stale_body_and_absent(client: Any, seeded: dict[str, Any], db_session: Any) -> None:
    spec = await create_active_spec(client, seeded["item_id"])
    plan = await create_plan(client, spec["id"], seeded["item_id"])
    pid = plan["id"]
    path = f"/api/v1/quality/inspection-plans/{pid}"

    first = await _get_plan(client, pid)
    assert first["version"] == 1
    # List items expose a per-row integer version.
    listed = await client.get("/api/v1/quality/inspection-plans")
    assert [item["version"] for item in listed.json()["items"] if item["id"] == pid] == [1]

    patched = await client.patch(path, json={"name": "Plan v2"}, headers={"If-Match": '"1"'})
    assert patched.status_code == 200, patched.text
    assert patched.json()["plan"]["name"] == "Plan v2"
    assert patched.json()["version"] == 2 == patched.json()["plan"]["version"]
    second = await _get_plan(client, pid)
    assert second["version"] == 2

    # Stale -> 412 STALE_VERSION; no mutation and no new outbox event.
    events_before = await _event_count(db_session, seeded["tenant_id"], "quality.plan.changed", pid)
    stale = await client.patch(path, json={"name": "Stale"}, headers={"If-Match": '"1"'})
    _assert_problem(stale, 412, "STALE_VERSION", "stale plan by-id patch")
    assert (await _get_plan(client, pid))["plan"]["name"] == "Plan v2"
    assert (await _get_plan(client, pid))["version"] == 2
    assert await _event_count(db_session, seeded["tenant_id"], "quality.plan.changed", pid) == events_before

    for bad in MALFORMED:
        response = await client.patch(path, json={"name": "Bad"}, headers={"If-Match": bad})
        _assert_problem(response, 422, "PRECONDITION_INVALID", f"plan malformed {bad!r}")
    assert (await _get_plan(client, pid))["version"] == 2

    mismatch = await client.patch(
        path, json={"name": "Mismatch", "version": 1}, headers={"If-Match": '"2"'}
    )
    _assert_problem(mismatch, 422, "PRECONDITION_INVALID", "plan body/header mismatch")
    assert (await _get_plan(client, pid))["version"] == 2

    # Weak ETag + matching body version succeed.
    matched = await client.patch(
        path, json={"name": "Plan v3", "version": 2}, headers={"If-Match": 'W/"2"'}
    )
    assert matched.status_code == 200, matched.text
    assert matched.json()["version"] == 3
    await _get_plan(client, pid)

    absent = await client.patch(path, json={"name": "Plan v4"}, headers=idem())
    assert absent.status_code == 200, absent.text
    assert absent.json()["version"] == 4
    assert (await _get_plan(client, pid))["version"] == 4


async def test_plan_collection_patch_if_match(client: Any, seeded: dict[str, Any], db_session: Any) -> None:
    spec = await create_active_spec(client, seeded["item_id"])
    plan = await create_plan(client, spec["id"], seeded["item_id"])
    pid = plan["id"]
    collection = "/api/v1/quality/inspection-plans"

    patched = await client.patch(
        collection, json={"id": pid, "name": "Collection v2"}, headers={"If-Match": '"1"'}
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["version"] == 2
    assert (await _get_plan(client, pid))["plan"]["name"] == "Collection v2"

    events_before = await _event_count(db_session, seeded["tenant_id"], "quality.plan.changed", pid)
    stale = await client.patch(
        collection, json={"id": pid, "name": "Stale"}, headers={"If-Match": '"1"'}
    )
    _assert_problem(stale, 412, "STALE_VERSION", "stale plan collection patch")
    assert (await _get_plan(client, pid))["plan"]["name"] == "Collection v2"
    assert await _event_count(db_session, seeded["tenant_id"], "quality.plan.changed", pid) == events_before

    for bad in ("junk", "0", "*"):
        response = await client.patch(
            collection, json={"id": pid, "name": "Bad"}, headers={"If-Match": bad}
        )
        _assert_problem(response, 422, "PRECONDITION_INVALID", f"plan collection malformed {bad!r}")

    mismatch = await client.patch(
        collection, json={"id": pid, "name": "Mismatch", "version": 1}, headers={"If-Match": '"2"'}
    )
    _assert_problem(mismatch, 422, "PRECONDITION_INVALID", "plan collection body/header mismatch")
    assert (await _get_plan(client, pid))["version"] == 2

    absent = await client.patch(collection, json={"id": pid, "name": "Collection v3"}, headers=idem())
    assert absent.status_code == 200, absent.text
    assert absent.json()["version"] == 3


async def test_queue_collection_patch_if_match_using_list_item_version(
    client: Any, seeded: dict[str, Any], db_session: Any
) -> None:
    queue = await _create_queue(client)
    qid = queue["id"]
    collection = "/api/v1/quality/inspection-queues"
    listed = await _list_item(client, collection, qid)
    assert listed["version"] == 1

    patched = await client.patch(
        collection, json={"id": qid, "name": "Queue v2"}, headers={"If-Match": '"1"'}
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["queue"]["name"] == "Queue v2"
    assert patched.json()["version"] == 2 == patched.json()["queue"]["version"]
    assert (await _list_item(client, collection, qid))["version"] == 2

    events_before = await _event_count(db_session, seeded["tenant_id"], "quality.queue.changed", qid)
    stale = await client.patch(
        collection, json={"id": qid, "name": "Stale"}, headers={"If-Match": '"1"'}
    )
    _assert_problem(stale, 412, "STALE_VERSION", "stale queue patch")
    assert (await _list_item(client, collection, qid))["name"] == "Queue v2"
    assert await _event_count(db_session, seeded["tenant_id"], "quality.queue.changed", qid) == events_before

    for bad in ("junk", "0", "-1", "*"):
        response = await client.patch(
            collection, json={"id": qid, "name": "Bad"}, headers={"If-Match": bad}
        )
        _assert_problem(response, 422, "PRECONDITION_INVALID", f"queue malformed {bad!r}")
    assert (await _list_item(client, collection, qid))["version"] == 2

    mismatch = await client.patch(
        collection, json={"id": qid, "name": "Mismatch", "version": 1}, headers={"If-Match": '"2"'}
    )
    _assert_problem(mismatch, 422, "PRECONDITION_INVALID", "queue body/header mismatch")
    assert (await _list_item(client, collection, qid))["version"] == 2

    # Weak ETag accepted; weak/matching body version accepted.
    weak = await client.patch(
        collection, json={"id": qid, "name": "Queue v3", "version": 2}, headers={"If-Match": 'W/"2"'}
    )
    assert weak.status_code == 200, weak.text
    assert weak.json()["version"] == 3

    absent = await client.patch(collection, json={"id": qid, "name": "Queue v4"}, headers=idem())
    assert absent.status_code == 200, absent.text
    assert absent.json()["version"] == 4


async def test_trigger_patch_by_id_and_collection_if_match(
    client: Any, seeded: dict[str, Any], db_session: Any
) -> None:
    spec = await create_active_spec(client, seeded["item_id"])
    plan = await create_plan(client, spec["id"], seeded["item_id"])
    trigger = await _create_trigger(client, plan["id"])
    tid = trigger["id"]
    collection = "/api/v1/quality/inspection-triggers"
    by_id = f"{collection}/{tid}"
    listed = await _list_item(client, collection, tid)
    assert listed["version"] == 1

    patched = await client.patch(by_id, json={"priority": 2}, headers={"If-Match": '"1"'})
    assert patched.status_code == 200, patched.text
    assert patched.json()["trigger"]["priority"] == 2
    assert patched.json()["version"] == 2 == patched.json()["trigger"]["version"]
    assert (await _list_item(client, collection, tid))["version"] == 2

    events_before = await _event_count(db_session, seeded["tenant_id"], "quality.trigger.changed", tid)
    stale = await client.patch(by_id, json={"priority": 9}, headers={"If-Match": '"1"'})
    _assert_problem(stale, 412, "STALE_VERSION", "stale trigger by-id patch")
    assert (await _list_item(client, collection, tid))["priority"] == 2
    assert await _event_count(db_session, seeded["tenant_id"], "quality.trigger.changed", tid) == events_before

    for bad in ("junk", "0", "*"):
        response = await client.patch(by_id, json={"priority": 9}, headers={"If-Match": bad})
        _assert_problem(response, 422, "PRECONDITION_INVALID", f"trigger malformed {bad!r}")

    mismatch = await client.patch(
        by_id, json={"priority": 3, "version": 1}, headers={"If-Match": '"2"'}
    )
    _assert_problem(mismatch, 422, "PRECONDITION_INVALID", "trigger body/header mismatch")
    assert (await _list_item(client, collection, tid))["version"] == 2

    weak = await client.patch(
        by_id, json={"priority": 3, "version": 2}, headers={"If-Match": 'W/"2"'}
    )
    assert weak.status_code == 200, weak.text
    assert weak.json()["version"] == 3

    absent = await client.patch(by_id, json={"priority": 4}, headers=idem())
    assert absent.status_code == 200, absent.text
    assert absent.json()["version"] == 4

    # Collection PATCH applies the same row-version precondition.
    collection_ok = await client.patch(
        collection, json={"id": tid, "priority": 5}, headers={"If-Match": '"4"'}
    )
    assert collection_ok.status_code == 200, collection_ok.text
    assert collection_ok.json()["version"] == 5
    assert (await _list_item(client, collection, tid))["priority"] == 5

    events_before = await _event_count(db_session, seeded["tenant_id"], "quality.trigger.changed", tid)
    stale_collection = await client.patch(
        collection, json={"id": tid, "priority": 9}, headers={"If-Match": '"4"'}
    )
    _assert_problem(stale_collection, 412, "STALE_VERSION", "stale trigger collection patch")
    assert (await _list_item(client, collection, tid))["priority"] == 5
    assert await _event_count(db_session, seeded["tenant_id"], "quality.trigger.changed", tid) == events_before

    malformed_collection = await client.patch(
        collection, json={"id": tid, "priority": 9}, headers={"If-Match": "bad"}
    )
    _assert_problem(malformed_collection, 422, "PRECONDITION_INVALID", "trigger collection malformed")

    absent_collection = await client.patch(collection, json={"id": tid, "priority": 6}, headers=idem())
    assert absent_collection.status_code == 200, absent_collection.text
    assert absent_collection.json()["version"] == 6


async def test_settings_patch_if_match_aggregate_version_and_stale(
    client: Any, seeded: dict[str, Any], db_session: Any
) -> None:
    path = "/api/v1/quality/settings"

    first = await client.get(path)
    assert first.status_code == 200, first.text
    body = first.json()
    version = body["version"]
    assert isinstance(version, int) and version > 0
    initial_derived = body["settings"]["derived_fields"]
    assert first.headers.get("etag") == f'"{version}"'

    # One setting key updated -> aggregate version advances by one.
    patched = await client.patch(
        path, json={"default_queue_code": "DEFAULT"}, headers={"If-Match": f'"{version}"'}
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["version"] == version + 1
    assert patched.json()["settings"]["default_queue_code"] == "DEFAULT"
    second = await client.get(path)
    assert second.json()["version"] == version + 1
    assert second.headers.get("etag") == f'"{version + 1}"'

    # Stale -> 412 STALE_VERSION; no setting write and no audit row.
    audits_before = await _audit_count(db_session, seeded["tenant_id"], "quality.settings.updated")
    stale = await client.patch(
        path, json={"derived_fields": ["stale"]}, headers={"If-Match": f'"{version}"'}
    )
    _assert_problem(stale, 412, "STALE_VERSION", "stale settings patch")
    assert (await client.get(path)).json()["settings"]["derived_fields"] == initial_derived
    assert await _audit_count(db_session, seeded["tenant_id"], "quality.settings.updated") == audits_before

    # Stale precondition wins over payload validation.
    stale_invalid = await client.patch(
        path, json={"hold_status_code": "AVAILABLE"}, headers={"If-Match": f'"{version}"'}
    )
    _assert_problem(stale_invalid, 412, "STALE_VERSION", "stale settings invalid hold status")
    assert await _audit_count(db_session, seeded["tenant_id"], "quality.settings.updated") == audits_before

    for bad in MALFORMED:
        response = await client.patch(
            path, json={"default_queue_code": "DEFAULT"}, headers={"If-Match": bad}
        )
        _assert_problem(response, 422, "PRECONDITION_INVALID", f"settings malformed {bad!r}")
    assert (await client.get(path)).json()["version"] == version + 1

    mismatch = await client.patch(
        path,
        json={"derived_fields": ["mismatch"], "version": version},
        headers={"If-Match": f'"{version + 1}"'},
    )
    _assert_problem(mismatch, 422, "PRECONDITION_INVALID", "settings body/header mismatch")
    assert (await client.get(path)).json()["settings"]["derived_fields"] == initial_derived

    # Matching body version is accepted; any accepted settings PATCH advances the aggregate by one.
    current = version + 1
    multi = await client.patch(
        path,
        json={
            "default_queue_code": "DEFAULT",
            "derived_fields": ["batch"],
            "version": current,
        },
        headers={"If-Match": f'"{current}"'},
    )
    assert multi.status_code == 200, multi.text
    assert multi.json()["version"] == current + 1
    assert multi.json()["settings"]["derived_fields"] == ["batch"]
    assert (await client.get(path)).json()["version"] == current + 1

    # Existing validation still applies when the precondition is valid: invalid hold status -> 409.
    invalid = await client.patch(
        path, json={"hold_status_code": "AVAILABLE"}, headers={"If-Match": f'"{current + 1}"'}
    )
    assert invalid.status_code == 409, invalid.text
    assert invalid.json()["code"] == "QUALITY_HOLD_STATUS_INVALID"

    # Absent header preserves existing behaviour (no precondition; the aggregate still increments by
    # one). A body-carried version without a header is still rejected as an unknown setting.
    absent = await client.patch(path, json={"derived_fields": []}, headers=idem())
    assert absent.status_code == 200, absent.text
    assert absent.json()["version"] == current + 2
    no_header_version = await client.patch(path, json={"version": 1}, headers=idem())
    _assert_problem(no_header_version, 422, "VALIDATION_FAILED", "settings version without header")

    # A key whose row is absent in the tenant's seed inserts at the new aggregate version and still
    # advances the version by exactly one.
    inserted = await client.patch(
        path, json={"auto_coa": True}, headers={"If-Match": f'"{current + 2}"'}
    )
    assert inserted.status_code == 200, inserted.text
    assert inserted.json()["version"] == current + 3
    assert inserted.json()["settings"]["auto_coa"] is True
    assert (await client.get(path)).json()["version"] == current + 3


async def test_all_fs12_patch_operations_declare_optional_if_match() -> None:
    """The six FS-12 PATCH operations all expose an optional ``If-Match`` header parameter."""
    from fastapi import FastAPI

    from app.api.routers.quality import router

    app = FastAPI()
    app.include_router(router)
    schema = app.openapi()
    expected = {
        ("patch", "/api/v1/quality/inspection-plans"),
        ("patch", "/api/v1/quality/inspection-plans/{plan_id}"),
        ("patch", "/api/v1/quality/inspection-queues"),
        ("patch", "/api/v1/quality/inspection-triggers"),
        ("patch", "/api/v1/quality/inspection-triggers/{trigger_id}"),
        ("patch", "/api/v1/quality/settings"),
    }
    found = {
        (method, path)
        for path, item in schema["paths"].items()
        for method in item
        if method == "patch"
    }
    assert expected <= found, expected - found
    for method, path in expected:
        headers = [
            parameter
            for parameter in schema["paths"][path][method].get("parameters", [])
            if parameter.get("in") == "header" and parameter.get("name") == "If-Match"
        ]
        assert len(headers) == 1, (path, headers)
        assert headers[0].get("required") is not True, path
