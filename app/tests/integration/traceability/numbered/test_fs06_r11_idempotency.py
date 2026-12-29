"""R-11 idempotency enforcement for FS-06 numbered-inventory routes.

``PATCH /lots/{id}`` was previously an If-Match-only write; the R-11 route guard now requires
``Idempotency-Key`` on it. Read-only POST commands (``numbered-inventory/validate`` and
``numbered-inventory/fefo-plan``) remain explicitly exempt. Covers replay (stored response), 409
conflict on key reuse with a different body, missing-key 400 ``IDEMPOTENCY_KEY_REQUIRED`` and
single side effect across the replay.
"""

from __future__ import annotations

import uuid
from datetime import date, timedelta

import pytest

from app.tests.integration.traceability.numbered.conftest import idem

pytestmark = pytest.mark.integration

OMIT = {"X-Test-Omit-Idempotency-Key": "1"}


async def _create_lot(client, item_id, *, number: str) -> dict:
    response = await client.post(
        "/api/v1/lots",
        json={
            "item_id": str(item_id),
            "lot_number": number,
            "expiry_date": (date.today() + timedelta(days=90)).isoformat(),
        },
        headers=idem(),
    )
    assert response.status_code == 201, response.text
    return response.json()["lot"]


async def test_patch_lot_requires_key_replays_and_conflicts(client, seeded) -> None:
    lot = await _create_lot(client, seeded["lot_item"], number=f"R11-LOT-{uuid.uuid4().hex[:6].upper()}")
    assert lot["version"] == 1
    path = f"/api/v1/lots/{lot['id']}"

    missing = await client.patch(path, json={"notes": "No key"}, headers=OMIT | {"If-Match": "1"})
    assert missing.status_code == 400, missing.text
    assert missing.json()["code"] == "IDEMPOTENCY_KEY_REQUIRED"

    key = f"r11-lot-patch-{uuid.uuid4().hex}"
    headers = {"Idempotency-Key": key, "If-Match": "1"}
    first = await client.patch(path, json={"notes": "R11 reviewed"}, headers=headers)
    assert first.status_code == 200, first.text
    assert first.json()["lot"]["notes"] == "R11 reviewed"
    assert first.json()["lot"]["version"] == 2

    replay = await client.patch(path, json={"notes": "R11 reviewed"}, headers=headers)
    assert replay.status_code == 200, replay.text
    assert replay.json() == first.json()
    fetched = await client.get(path)
    assert fetched.json()["lot"]["version"] == 2
    assert fetched.json()["lot"]["notes"] == "R11 reviewed"

    conflict = await client.patch(
        path, json={"notes": "Different body"}, headers={"Idempotency-Key": key, "If-Match": "2"}
    )
    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["code"] == "IDEMPOTENCY_KEY_REUSED"
    unchanged = await client.get(path)
    assert unchanged.json()["lot"]["notes"] == "R11 reviewed"
    assert unchanged.json()["lot"]["version"] == 2


async def test_read_only_numbered_inventory_post_commands_are_exempt(client, seeded) -> None:
    validated = await client.post(
        "/api/v1/numbered-inventory/validate",
        json={
            "item_id": str(seeded["serial_item"]),
            "transaction_type": "T-12",
            "line": {"qty_base": "1", "details": []},
        },
        headers=OMIT,
    )
    assert validated.status_code == 200, validated.text
    assert "valid" in validated.json()

    plan = await client.post(
        "/api/v1/numbered-inventory/fefo-plan",
        json={
            "item_id": str(seeded["lot_item"]),
            "location_id": str(seeded["location_id"]),
            "qty": "1",
        },
        headers=OMIT,
    )
    assert plan.status_code == 200, plan.text
    assert "allocations" in plan.json() and "unfilled_qty" in plan.json()

    # Mutating POSTs still require the header even though the test client default was suppressed.
    missing = await client.post(
        "/api/v1/lots",
        json={"item_id": str(seeded["lot_item"]), "lot_number": "R11-NOKEY"},
        headers=OMIT,
    )
    assert missing.status_code == 400, missing.text
    assert missing.json()["code"] == "IDEMPOTENCY_KEY_REQUIRED"
