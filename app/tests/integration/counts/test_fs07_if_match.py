"""FS-07 If-Match optimistic-concurrency integration tests (live Postgres, rollback-isolated).

Covers both FS-07 PATCH spellings (``/count-plans/{plan_id}`` and the ``{id}`` alias):
GET ETag -> PATCH If-Match success/version increment; stale -> 412 ``STALE_VERSION`` with no
plan/filter mutation and no outbox event; malformed/mismatched -> 422 ``PRECONDITION_INVALID``;
absent header preserves the pre-existing update behavior; body ``version`` accepted as a
precondition (and mismatch against the header is rejected).
"""

from __future__ import annotations

from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import func, select

from app.core.models import platform as p
from app.tests.integration.counts.conftest import LOCATION_ID, TENANT_ID, idem

pytestmark = pytest.mark.integration


async def _create_plan(client: Any, **overrides: Any) -> dict[str, Any]:
    body = {
        "code": "IM-PLAN", "name": "Cycle plan", "frequency": "WEEKLY",
        "next_run_date": "2026-10-24", "blind_count": False, "approval_required": True,
        "include_zero_qty": False,
        "filters": [{"filter_type": "LOCATION", "filter_operator": "INCLUDE", "value_uuid": str(LOCATION_ID)}],
    }
    body.update(overrides)
    response = await client.post("/api/v1/count-plans", json=body, headers=idem())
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


async def test_count_plan_if_match_etag_roundtrip_and_stale_is_atomic(
    client: Any, db_session: Any
) -> None:
    plan = await _create_plan(client)
    plan_id = plan["id"]
    assert plan["version"] == 1

    detail = await client.get(f"/api/v1/count-plans/{plan_id}")
    assert detail.status_code == 200, detail.text
    assert detail.json()["version"] == 1 and detail.headers["etag"] == '"1"'
    assert len(detail.json()["filters"]) == 1

    new_filters = [
        {"filter_type": "LOCATION", "filter_operator": "EXCLUDE", "value_uuid": str(LOCATION_ID), "sort_order": 0},
        {"filter_type": "ABC_CLASS", "filter_operator": "INCLUDE", "value_text": "A", "sort_order": 1},
    ]
    before = await _outbox_count(db_session)
    patched = await client.patch(
        f"/api/v1/count-plans/{plan_id}",
        json={"name": "Renamed", "filters": new_filters},
        headers=idem() | {"If-Match": detail.headers["etag"]},
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["version"] == 2 and patched.json()["name"] == "Renamed"
    assert len(patched.json()["filters"]) == 2
    assert await _outbox_count(db_session) == before, "count plan PATCH emits no domain event"

    refreshed = await client.get(f"/api/v1/count-plans/{plan_id}")
    assert refreshed.json()["version"] == 2 and refreshed.headers["etag"] == '"2"'
    assert len(refreshed.json()["filters"]) == 2

    stale_filters = [{"filter_type": "ITEM", "filter_operator": "INCLUDE", "value_text": "A"}]
    stale = await client.patch(
        f"/api/v1/count-plans/{plan_id}",
        json={"name": "Stale write", "filters": stale_filters},
        headers=idem() | {"If-Match": detail.headers["etag"]},
    )
    assert stale.status_code == 412 and stale.json()["code"] == "STALE_VERSION"
    assert await _outbox_count(db_session) == before, "stale PATCH must not emit events"
    after_stale = await client.get(f"/api/v1/count-plans/{plan_id}")
    assert after_stale.json()["version"] == 2
    assert after_stale.json()["name"] == "Renamed"
    assert len(after_stale.json()["filters"]) == 2, "stale PATCH must not rewrite filters"

    listing = await client.get("/api/v1/count-plans")
    row = next(item for item in listing.json()["items"] if item["id"] == plan_id)
    assert row["version"] == 2


async def test_count_plan_if_match_malformed_mismatch_absent_and_alias(client: Any) -> None:
    plan = await _create_plan(client)
    plan_id = plan["id"]
    detail = await client.get(f"/api/v1/count-plans/{plan_id}")
    assert detail.headers["etag"] == '"1"'

    for bad in ("abc", "0", "-1", "*"):
        malformed = await client.patch(
            f"/api/v1/count-plans/{plan_id}",
            json={"name": "Bad"},
            headers=idem() | {"If-Match": bad},
        )
        assert malformed.status_code == 422, (bad, malformed.text)
        assert malformed.json()["code"] == "PRECONDITION_INVALID"

    mismatch = await client.patch(
        f"/api/v1/count-plans/{plan_id}",
        json={"name": "Mismatch", "version": 1},
        headers=idem() | {"If-Match": '"2"'},
    )
    assert mismatch.status_code == 422 and mismatch.json()["code"] == "PRECONDITION_INVALID"

    absent = await client.patch(f"/api/v1/count-plans/{plan_id}", json={"name": "No precondition"}, headers=idem())
    assert absent.status_code == 200 and absent.json()["version"] == 2

    # Body version is accepted as a precondition when no If-Match header is sent.
    body_only = await client.patch(
        f"/api/v1/count-plans/{plan_id}", json={"name": "Body version", "version": 2}, headers=idem()
    )
    assert body_only.status_code == 200 and body_only.json()["version"] == 3

    stale_body = await client.patch(
        f"/api/v1/count-plans/{plan_id}", json={"name": "Stale body", "version": 2}, headers=idem()
    )
    assert stale_body.status_code == 412 and stale_body.json()["code"] == "STALE_VERSION"

    # Canonical ``{id}`` alias spelling accepts the ETag and weak ETags.
    alias_spelling = await client.patch(
        f"/api/v1/count-plans/{plan_id}",
        json={"name": "Alias renamed"},
        headers=idem() | {"If-Match": 'W/"3"'},
    )
    assert alias_spelling.status_code == 200 and alias_spelling.json()["version"] == 4

    stale_alias = await client.patch(
        f"/api/v1/count-plans/{plan_id}",
        json={"name": "Alias stale"},
        headers=idem() | {"If-Match": '"3"'},
    )
    assert stale_alias.status_code == 412 and stale_alias.json()["code"] == "STALE_VERSION"

    unknown = await client.patch(
        f"/api/v1/count-plans/{uuid4()}",
        json={"name": "Missing"},
        headers=idem() | {"If-Match": '"1"'},
    )
    assert unknown.status_code == 404 and unknown.json()["code"] == "COUNT_NOT_FOUND"
