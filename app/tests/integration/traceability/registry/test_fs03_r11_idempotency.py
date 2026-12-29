"""R-11 idempotency enforcement for FS-03 traceability-registry write routes.

PATCH location was previously an If-Match-only write; the R-11 route guard now requires
``Idempotency-Key`` on it as well (and PATCH keeps ``If-Match``). FS-03 has no read-only POST
exemptions. Covers replay (stored response), 409 conflict on key reuse with a different body,
missing-key 400 ``IDEMPOTENCY_KEY_REQUIRED``, and single side effect across the replay.
"""

from __future__ import annotations

import uuid

import pytest

from app.tests.integration.traceability.registry.conftest import create_location

pytestmark = pytest.mark.integration

OMIT = {"X-Test-Omit-Idempotency-Key": "1"}


async def test_patch_location_requires_key_replays_and_conflicts(client, seeded) -> None:
    location = await create_location(client, code="R11-WH", bins=False, statuses=False)
    path = f"/api/v1/locations/{location['id']}"
    version = int(location["version"])

    missing = await client.patch(
        path, json={"name": "No key"}, headers=OMIT | {"If-Match": str(version)}
    )
    assert missing.status_code == 400, missing.text
    assert missing.json()["code"] == "IDEMPOTENCY_KEY_REQUIRED"
    unchanged = await client.get(path)
    assert unchanged.json()["location"]["name"] == "R11-WH"
    assert unchanged.json()["location"]["version"] == version

    key = f"r11-location-patch-{uuid.uuid4().hex}"
    headers = {"Idempotency-Key": key, "If-Match": str(version)}
    first = await client.patch(path, json={"name": "R11 renamed"}, headers=headers)
    assert first.status_code == 200, first.text
    assert first.json()["location"]["name"] == "R11 renamed"
    assert first.json()["location"]["version"] == version + 1

    replay = await client.patch(path, json={"name": "R11 renamed"}, headers=headers)
    assert replay.status_code == 200, replay.text
    assert replay.json() == first.json()
    refreshed = await client.get(path)
    assert refreshed.json()["location"]["version"] == version + 1
    assert refreshed.json()["location"]["name"] == "R11 renamed"

    conflict = await client.patch(
        path,
        json={"name": "Different body"},
        headers={"Idempotency-Key": key, "If-Match": str(version + 1)},
    )
    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["code"] == "IDEMPOTENCY_KEY_REUSED"
    after_conflict = await client.get(path)
    assert after_conflict.json()["location"]["name"] == "R11 renamed"
    assert after_conflict.json()["location"]["version"] == version + 1


async def test_mutating_post_still_requires_key(client, seeded) -> None:
    missing = await client.post(
        "/api/v1/locations",
        json={"code": "R11-NOKEY", "name": "No key", "location_type": "WAREHOUSE"},
        headers=OMIT,
    )
    assert missing.status_code == 400, missing.text
    assert missing.json()["code"] == "IDEMPOTENCY_KEY_REQUIRED"
