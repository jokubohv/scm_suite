"""R-11 idempotency enforcement for FS-11 WMS writes (replay / conflict / missing key)."""

from __future__ import annotations

from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import insert, text

from app.modules.traceability import tables as tr
from app.tests.integration.wms.conftest import TENANT_ID

pytestmark = pytest.mark.integration


async def _seed_bin_enabled_location(db_session: Any, code: str) -> str:
    location_id = uuid4()
    await db_session.execute(
        insert(tr.location).values(
            id=location_id,
            tenant_id=TENANT_ID,
            code=code,
            name=f"Location {code}",
            location_type="WAREHOUSE",
            is_bins_enabled=True,
            is_statuses_enabled=True,
            is_consignment_allowed=False,
            allow_commit_from_non_available=False,
            timezone="UTC",
            is_unallocated=False,
            is_inactive=False,
            version=1,
        )
    )
    return str(location_id)


async def _warehouse_count(db_session: Any, code: str) -> int:
    return int(
        (
            await db_session.execute(
                text("SELECT count(*) FROM wms.warehouse WHERE tenant_id = :tenant AND code = :code"),
                {"tenant": TENANT_ID, "code": code},
            )
        ).scalar_one()
    )


async def test_create_warehouse_replays_same_key_and_body(client: Any, db_session: Any) -> None:
    location_id = await _seed_bin_enabled_location(db_session, f"IDEM-{uuid4().hex[:5].upper()}")
    key = uuid4().hex
    body = {"location_id": location_id, "code": "IDEM-WH", "name": "Idempotent Warehouse"}
    headers = {"Idempotency-Key": key}

    first = await client.post("/api/v1/warehouses", json=body, headers=headers)
    assert first.status_code == 201, first.text
    replay = await client.post("/api/v1/warehouses", json=body, headers=headers)
    assert replay.status_code == 201, replay.text
    assert replay.json() == first.json()
    assert await _warehouse_count(db_session, "IDEM-WH") == 1


async def test_create_warehouse_rejects_reused_key_with_changed_body(
    client: Any, db_session: Any
) -> None:
    location_id = await _seed_bin_enabled_location(db_session, f"IDEM-{uuid4().hex[:5].upper()}")
    key = uuid4().hex
    body = {"location_id": location_id, "code": "IDEM-CONFLICT", "name": "Original Name"}
    headers = {"Idempotency-Key": key}

    first = await client.post("/api/v1/warehouses", json=body, headers=headers)
    assert first.status_code == 201, first.text
    conflict = await client.post(
        "/api/v1/warehouses", json={**body, "name": "Changed Name"}, headers=headers
    )
    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["code"] == "IDEMPOTENCY_KEY_REUSED"
    assert await _warehouse_count(db_session, "IDEM-CONFLICT") == 1


async def test_create_warehouse_requires_idempotency_key(client: Any, db_session: Any) -> None:
    location_id = await _seed_bin_enabled_location(db_session, f"IDEM-{uuid4().hex[:5].upper()}")
    response = await client.post(
        "/api/v1/warehouses",
        json={"location_id": location_id, "code": "IDEM-MISSING", "name": "Missing Key"},
        headers={"X-Test-Omit-Idempotency-Key": "1"},
    )
    assert response.status_code == 400, response.text
    assert response.json()["code"] == "IDEMPOTENCY_KEY_REQUIRED"
    assert await _warehouse_count(db_session, "IDEM-MISSING") == 0


async def test_wms_action_replays_same_key_and_body(client: Any, seeded: dict[str, Any]) -> None:
    created = await client.post(
        "/api/v1/bin-blocks",
        json={"bin_id": seeded["storage_bin"], "reason": "idempotency replay check"},
        headers={"Idempotency-Key": uuid4().hex},
    )
    assert created.status_code == 201, created.text
    block_id = created.json()["id"]
    release_key = uuid4().hex
    release_headers = {"Idempotency-Key": release_key}

    first = await client.post(f"/api/v1/bin-blocks/{block_id}/release", headers=release_headers)
    assert first.status_code == 200, first.text
    assert first.json()["released_at"] is not None
    replay = await client.post(f"/api/v1/bin-blocks/{block_id}/release", headers=release_headers)
    assert replay.status_code == 200, replay.text
    assert replay.json() == first.json()
