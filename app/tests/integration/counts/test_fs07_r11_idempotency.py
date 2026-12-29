"""R-11 idempotency enforcement for FS-07 counts routes (pre-existing required-key behavior).

FS-07 counts already required ``Idempotency-Key`` on its writes before R-11; this test confirms the
existing contract is unchanged: missing key 400 ``IDEMPOTENCY_KEY_REQUIRED``, same key + same body
replays the stored response, and same key + a different body is 409 ``IDEMPOTENCY_KEY_REUSED``.
"""

from __future__ import annotations

import uuid

import pytest

pytestmark = pytest.mark.integration

OMIT = {"X-Test-Omit-Idempotency-Key": "1"}


def _plan_body() -> dict:
    return {
        "code": f"R11-{uuid.uuid4().hex[:8].upper()}",
        "name": "R11 plan",
        "frequency": "WEEKLY",
        "next_run_date": "2026-10-24",
        "blind_count": False,
        "approval_required": True,
        "include_zero_qty": False,
        "filters": [],
    }


async def test_count_plan_post_requires_key_replays_and_conflicts(client) -> None:
    body = _plan_body()
    missing = await client.post("/api/v1/count-plans", json=body, headers=OMIT)
    assert missing.status_code == 400, missing.text
    assert missing.json()["code"] == "IDEMPOTENCY_KEY_REQUIRED"

    key = f"r11-count-plan-{uuid.uuid4().hex}"
    first = await client.post("/api/v1/count-plans", json=body, headers={"Idempotency-Key": key})
    assert first.status_code == 201, first.text

    replay = await client.post("/api/v1/count-plans", json=body, headers={"Idempotency-Key": key})
    assert replay.status_code == first.status_code, replay.text
    assert replay.json() == first.json()

    conflict = await client.post(
        "/api/v1/count-plans", json={**body, "name": "Different body"}, headers={"Idempotency-Key": key}
    )
    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["code"] == "IDEMPOTENCY_KEY_REUSED"


async def test_count_plan_patch_requires_key_replays_and_conflicts(client) -> None:
    created = await client.post(
        "/api/v1/count-plans", json=_plan_body(), headers={"Idempotency-Key": uuid.uuid4().hex}
    )
    assert created.status_code == 201, created.text
    plan_id = created.json()["id"]
    path = f"/api/v1/count-plans/{plan_id}"

    missing = await client.patch(path, json={"name": "No key"}, headers=OMIT)
    assert missing.status_code == 400, missing.text
    assert missing.json()["code"] == "IDEMPOTENCY_KEY_REQUIRED"

    key = f"r11-count-plan-patch-{uuid.uuid4().hex}"
    first = await client.patch(path, json={"name": "R11 renamed"}, headers={"Idempotency-Key": key})
    assert first.status_code == 200, first.text
    assert first.json()["name"] == "R11 renamed"

    replay = await client.patch(path, json={"name": "R11 renamed"}, headers={"Idempotency-Key": key})
    assert replay.status_code == 200, replay.text
    assert replay.json() == first.json()

    conflict = await client.patch(
        path, json={"name": "Different body"}, headers={"Idempotency-Key": key}
    )
    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["code"] == "IDEMPOTENCY_KEY_REUSED"
    detail = await client.get(path)
    assert detail.json()["name"] == "R11 renamed"
