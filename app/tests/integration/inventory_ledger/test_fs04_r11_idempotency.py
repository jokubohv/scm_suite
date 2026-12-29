"""R-11 idempotency enforcement for FS-04 inventory-ledger DRAFT document PATCH routes.

The R-11 route guard upgrades the pre-post document edits to require ``Idempotency-Key``:
``PATCH /inventory-adjustments/{id}``, ``PATCH /inventory-worksheets/{id}`` and
``PATCH /transfer-orders/{id}`` (all still using ``If-Match``). Covers replay (stored response),
409 conflict on key reuse with a different body, missing-key 400 ``IDEMPOTENCY_KEY_REQUIRED`` and
single side effect across the replay.
"""

from __future__ import annotations

import uuid

import pytest

from app.tests.integration.inventory_ledger.conftest import _insert_location

pytestmark = pytest.mark.integration

OMIT = {"X-Test-Omit-Idempotency-Key": "1"}


def _first_headers(world, key: str, version: int) -> dict[str, str]:
    return world["headers"] | {"Idempotency-Key": key, "If-Match": str(version)}


async def test_patch_draft_adjustment_requires_key_replays_and_conflicts(ledger_client, world) -> None:
    created = await ledger_client.post(
        "/api/v1/inventory-adjustments",
        json={
            "transaction_date": "2026-10-23",
            "memo": "draft",
            "lines": [{
                "item_id": str(world["item_id"]),
                "location_id": str(world["location_id"]),
                "inventory_status_id": str(world["status_id"]),
                "qty_delta": "3",
                "unit_cost": "2",
            }],
        },
        headers=world["headers"] | {"Idempotency-Key": uuid.uuid4().hex},
    )
    assert created.status_code == 201, created.text
    document = created.json()
    version = int(document["version"])
    path = f"/api/v1/inventory-adjustments/{document['id']}"

    missing = await ledger_client.patch(
        path, json={"memo": "No key"}, headers=world["headers"] | OMIT | {"If-Match": str(version)}
    )
    assert missing.status_code == 400, missing.text
    assert missing.json()["code"] == "IDEMPOTENCY_KEY_REQUIRED"

    key = f"r11-adj-patch-{uuid.uuid4().hex}"
    headers = _first_headers(world, key, version)
    first = await ledger_client.patch(path, json={"memo": "R11 memo"}, headers=headers)
    assert first.status_code == 200, first.text
    assert first.json()["memo"] == "R11 memo"
    assert first.json()["version"] == version + 1

    replay = await ledger_client.patch(path, json={"memo": "R11 memo"}, headers=headers)
    assert replay.status_code == 200, replay.text
    assert replay.json() == first.json()
    detail = await ledger_client.get(path, headers=world["headers"])
    assert detail.json()["memo"] == "R11 memo"
    assert detail.json()["version"] == version + 1

    conflict = await ledger_client.patch(
        path, json={"memo": "Different body"}, headers=_first_headers(world, key, version + 1)
    )
    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["code"] == "IDEMPOTENCY_KEY_REUSED"
    unchanged = await ledger_client.get(path, headers=world["headers"])
    assert unchanged.json()["memo"] == "R11 memo"
    assert unchanged.json()["version"] == version + 1


async def test_patch_draft_worksheet_requires_key_replays_and_conflicts(ledger_client, world) -> None:
    created = await ledger_client.post(
        "/api/v1/inventory-worksheets",
        json={
            "transaction_date": "2026-10-23",
            "lines": [{
                "item_id": str(world["item_id"]),
                "location_id": str(world["location_id"]),
                "inventory_status_id": str(world["status_id"]),
                "new_qty": "5",
            }],
        },
        headers=world["headers"] | {"Idempotency-Key": uuid.uuid4().hex},
    )
    assert created.status_code == 201, created.text
    document = created.json()
    assert document["status"] == "DRAFT"
    version = int(document["version"])
    path = f"/api/v1/inventory-worksheets/{document['id']}"

    missing = await ledger_client.patch(
        path, json={"memo": "No key"}, headers=world["headers"] | OMIT | {"If-Match": str(version)}
    )
    assert missing.status_code == 400, missing.text
    assert missing.json()["code"] == "IDEMPOTENCY_KEY_REQUIRED"

    key = f"r11-ws-patch-{uuid.uuid4().hex}"
    headers = _first_headers(world, key, version)
    first = await ledger_client.patch(path, json={"memo": "R11 worksheet"}, headers=headers)
    assert first.status_code == 200, first.text
    assert first.json()["memo"] == "R11 worksheet"
    assert first.json()["version"] == version + 1

    replay = await ledger_client.patch(path, json={"memo": "R11 worksheet"}, headers=headers)
    assert replay.status_code == 200, replay.text
    assert replay.json() == first.json()
    detail = await ledger_client.get(path, headers=world["headers"])
    assert detail.json()["memo"] == "R11 worksheet"
    assert detail.json()["version"] == version + 1

    conflict = await ledger_client.patch(
        path, json={"memo": "Different body"}, headers=_first_headers(world, key, version + 1)
    )
    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["code"] == "IDEMPOTENCY_KEY_REUSED"
    unchanged = await ledger_client.get(path, headers=world["headers"])
    assert unchanged.json()["memo"] == "R11 worksheet"
    assert unchanged.json()["version"] == version + 1


async def test_patch_draft_transfer_order_requires_key_replays_and_conflicts(
    ledger_client, world, db_session
) -> None:
    destination = await _insert_location(db_session, world["tenant_id"], code=f"R11-DEST-{uuid.uuid4().hex[:5]}")
    created = await ledger_client.post(
        "/api/v1/transfer-orders",
        json={
            "transaction_date": "2026-10-23",
            "from_location_id": str(world["location_id"]),
            "to_location_id": str(destination),
            "in_transit_ownership": "DAP",
            "lines": [{"item_id": str(world["item_id"]), "qty_requested": "1"}],
        },
        headers=world["headers"] | {"Idempotency-Key": uuid.uuid4().hex},
    )
    assert created.status_code == 201, created.text
    document = created.json()
    assert document["status"] == "DRAFT"
    version = int(document["version"])
    path = f"/api/v1/transfer-orders/{document['id']}"

    missing = await ledger_client.patch(
        path, json={"memo": "No key"}, headers=world["headers"] | OMIT | {"If-Match": str(version)}
    )
    assert missing.status_code == 400, missing.text
    assert missing.json()["code"] == "IDEMPOTENCY_KEY_REQUIRED"

    key = f"r11-to-patch-{uuid.uuid4().hex}"
    headers = _first_headers(world, key, version)
    first = await ledger_client.patch(path, json={"memo": "R11 transfer order"}, headers=headers)
    assert first.status_code == 200, first.text
    assert first.json()["memo"] == "R11 transfer order"
    assert first.json()["version"] == version + 1

    replay = await ledger_client.patch(path, json={"memo": "R11 transfer order"}, headers=headers)
    assert replay.status_code == 200, replay.text
    assert replay.json() == first.json()
    detail = await ledger_client.get(path, headers=world["headers"])
    assert detail.json()["memo"] == "R11 transfer order"
    assert detail.json()["version"] == version + 1

    conflict = await ledger_client.patch(
        path, json={"memo": "Different body"}, headers=_first_headers(world, key, version + 1)
    )
    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["code"] == "IDEMPOTENCY_KEY_REUSED"
    unchanged = await ledger_client.get(path, headers=world["headers"])
    assert unchanged.json()["memo"] == "R11 transfer order"
    assert unchanged.json()["version"] == version + 1


async def test_legacy_adjustment_create_rejects_malformed_key_uniformly(ledger_client, world) -> None:
    """Review 22 MINOR-1: malformed keys are 422 on legacy handler-owned routes too.

    ``POST /inventory-adjustments`` keeps its handler-level store (pre-R-11 required header), but the
    route-level key-format check now rejects a non-blank malformed key with the same
    ``422 INVALID_IDEMPOTENCY_KEY`` as auto-wrapped and manual routes; missing stays 400.
    """

    payload = {
        "transaction_date": "2026-10-23",
        "memo": "legacy key format",
        "lines": [{
            "item_id": str(world["item_id"]),
            "location_id": str(world["location_id"]),
            "inventory_status_id": str(world["status_id"]),
            "qty_delta": "1",
            "unit_cost": "1",
        }],
    }
    malformed = await ledger_client.post(
        "/api/v1/inventory-adjustments",
        json=payload,
        headers=world["headers"] | {"Idempotency-Key": "bad key!"},
    )
    assert malformed.status_code == 422, malformed.text
    assert malformed.json()["code"] == "INVALID_IDEMPOTENCY_KEY"

    missing = await ledger_client.post(
        "/api/v1/inventory-adjustments", json=payload, headers=world["headers"] | OMIT
    )
    assert missing.status_code == 400, missing.text
    assert missing.json()["code"] == "IDEMPOTENCY_KEY_REQUIRED"
