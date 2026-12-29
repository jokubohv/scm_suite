"""R-11 idempotency enforcement for FS-12 quality inspection write routes.

The R-11 route guard upgrades ``POST /quality/inspections/{id}/start`` and
``POST /quality/inspections/{id}/results`` to require ``Idempotency-Key``. FS-12 has no read-only
POST exemptions. Covers replay (stored response), 409 conflict on key reuse with a different body,
missing-key 400 ``IDEMPOTENCY_KEY_REQUIRED`` and single side effect across the replay.
"""

from __future__ import annotations

import uuid
from decimal import Decimal

import pytest

from app.tests.integration.quality.conftest import (
    create_active_spec,
    create_inspection,
    create_plan,
    idem,
)

pytestmark = pytest.mark.integration

OMIT = {"X-Test-Omit-Idempotency-Key": "1"}

RESULTS_BODY = {
    "results": [
        {
            "sequence": 1,
            "characteristic": "length",
            "result_type": "NUMERIC",
            "measured_value_number": "10",
        },
        {
            "sequence": 2,
            "characteristic": "visual",
            "result_type": "PASS_FAIL",
            "measured_value_text": "PASS",
        },
    ]
}


async def _inspection(client, seeded) -> dict:
    spec = await create_active_spec(client, seeded["item_id"])
    plan = await create_plan(client, spec["id"], seeded["item_id"])
    return await create_inspection(client, seeded, plan["id"])


async def test_start_inspection_requires_key_replays_and_conflicts(client, seeded) -> None:
    inspection = await _inspection(client, seeded)
    path = f"/api/v1/quality/inspections/{inspection['id']}/start"

    missing = await client.post(path, json={}, headers=OMIT)
    assert missing.status_code == 400, missing.text
    assert missing.json()["code"] == "IDEMPOTENCY_KEY_REQUIRED"
    still_pending = await client.get(f"/api/v1/quality/inspections/{inspection['id']}")
    assert still_pending.json()["inspection"]["status"] == "PENDING"

    key = f"r11-inspection-start-{uuid.uuid4().hex}"
    headers = {"Idempotency-Key": key}
    first = await client.post(path, json={}, headers=headers)
    assert first.status_code == 200, first.text
    assert first.json()["inspection"]["status"] == "IN_PROGRESS"

    replay = await client.post(path, json={}, headers=headers)
    assert replay.status_code == 200, replay.text
    assert replay.json() == first.json()
    refreshed = await client.get(f"/api/v1/quality/inspections/{inspection['id']}")
    assert refreshed.json()["inspection"]["status"] == "IN_PROGRESS"
    assert refreshed.json()["inspection"]["version"] == first.json()["version"]

    conflict = await client.post(path, json={"inspector_id": None, "extra": "different"}, headers=headers)
    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["code"] == "IDEMPOTENCY_KEY_REUSED"
    after_conflict = await client.get(f"/api/v1/quality/inspections/{inspection['id']}")
    assert after_conflict.json()["inspection"]["status"] == "IN_PROGRESS"


async def test_record_results_requires_key_replays_and_conflicts(client, seeded) -> None:
    inspection = await _inspection(client, seeded)
    started = await client.post(
        f"/api/v1/quality/inspections/{inspection['id']}/start", json={}, headers=idem()
    )
    assert started.status_code == 200, started.text
    path = f"/api/v1/quality/inspections/{inspection['id']}/results"

    missing = await client.post(path, json=RESULTS_BODY, headers=OMIT)
    assert missing.status_code == 400, missing.text
    assert missing.json()["code"] == "IDEMPOTENCY_KEY_REQUIRED"
    before = await client.get(f"/api/v1/quality/inspections/{inspection['id']}")
    assert before.json()["inspection"]["results"] == []

    key = f"r11-inspection-results-{uuid.uuid4().hex}"
    headers = {"Idempotency-Key": key}
    first = await client.post(path, json=RESULTS_BODY, headers=headers)
    assert first.status_code == 200, first.text
    assert len(first.json()["results"]) == 2

    replay = await client.post(path, json=RESULTS_BODY, headers=headers)
    assert replay.status_code == 200, replay.text
    assert replay.json() == first.json()
    refreshed = await client.get(f"/api/v1/quality/inspections/{inspection['id']}")
    assert len(refreshed.json()["inspection"]["results"]) == 2

    different = {
        "results": [
            {
                "sequence": 1,
                "characteristic": "length",
                "result_type": "NUMERIC",
                "measured_value_number": "9",
            }
        ]
    }
    conflict = await client.post(path, json=different, headers=headers)
    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["code"] == "IDEMPOTENCY_KEY_REUSED"
    after_conflict = await client.get(f"/api/v1/quality/inspections/{inspection['id']}")
    stored = after_conflict.json()["inspection"]["results"]
    assert len(stored) == 2
    assert Decimal(stored[0]["measured_value_number"]) == Decimal("10")
