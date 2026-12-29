"""R-11 idempotency enforcement for FS-01 item-master write routes.

The R-11 route guard upgrades previously-absent PATCH/DELETE writes to require ``Idempotency-Key``:
PATCH item, PATCH barcode, PATCH kit-member and DELETE kit-member. The read-only
``POST /uom-conversions/resolve`` command stays explicitly exempt. Covers replay (stored response),
409 conflict on key reuse with a different body, missing-key 400 ``IDEMPOTENCY_KEY_REQUIRED`` and
single side effect across the replay.
"""

from __future__ import annotations

import uuid
from decimal import Decimal

import pytest

pytestmark = pytest.mark.integration

OMIT = {"X-Test-Omit-Idempotency-Key": "1"}


async def _create_item(client, ctx, **overrides):
    payload = {
        "item_number": f"R11-{uuid.uuid4().hex[:10].upper()}",
        "display_name": "R11 Item",
        "item_type_code": "INVENTORY",
        "inventory": {"costing_method": "AVERAGE", "initial_cost": "10"},
    }
    payload.update(overrides)
    response = await client.post(
        "/api/v1/items", json=payload, headers=ctx["headers"] | {"Idempotency-Key": payload["item_number"]}
    )
    assert response.status_code == 201, response.text
    return response.json()


async def test_patch_item_requires_key_replays_and_conflicts(item_client, tenant_ctx) -> None:
    item = await _create_item(item_client, tenant_ctx)
    item_id = item["id"]
    path = f"/api/v1/items/{item_id}"
    auth = tenant_ctx["headers"]

    missing = await item_client.patch(
        path, json={"display_name": "No key"}, headers=auth | OMIT | {"If-Match": str(item["version"])}
    )
    assert missing.status_code == 400, missing.text
    assert missing.json()["code"] == "IDEMPOTENCY_KEY_REQUIRED"

    key = f"r11-item-patch-{uuid.uuid4().hex}"
    headers = auth | {"Idempotency-Key": key, "If-Match": str(item["version"])}
    first = await item_client.patch(path, json={"display_name": "R11 renamed"}, headers=headers)
    assert first.status_code == 200, first.text
    assert first.json()["display_name"] == "R11 renamed"
    assert first.json()["version"] == item["version"] + 1

    replay = await item_client.patch(path, json={"display_name": "R11 renamed"}, headers=headers)
    assert replay.status_code == 200, replay.text
    assert replay.json() == first.json()
    after_replay = await item_client.get(path, headers=auth)
    assert after_replay.json()["version"] == item["version"] + 1
    assert after_replay.json()["display_name"] == "R11 renamed"

    conflict = await item_client.patch(
        path,
        json={"display_name": "Different body"},
        headers=auth | {"Idempotency-Key": key, "If-Match": str(item["version"] + 1)},
    )
    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["code"] == "IDEMPOTENCY_KEY_REUSED"
    unchanged = await item_client.get(path, headers=auth)
    assert unchanged.json()["display_name"] == "R11 renamed"
    assert unchanged.json()["version"] == item["version"] + 1


async def test_patch_barcode_requires_key_replays_and_conflicts(item_client, tenant_ctx) -> None:
    item = await _create_item(item_client, tenant_ctx)
    item_id = item["id"]
    auth = tenant_ctx["headers"]
    created = await item_client.post(
        f"/api/v1/items/{item_id}/barcodes",
        json={"barcode": f"BC-{uuid.uuid4().hex[:12].upper()}"},
        headers=auth | {"Idempotency-Key": uuid.uuid4().hex},
    )
    assert created.status_code == 201, created.text
    barcode_id = created.json()["id"]
    path = f"/api/v1/items/{item_id}/barcodes/{barcode_id}"

    missing = await item_client.patch(path, json={"is_active": False}, headers=auth | OMIT | {"If-Match": "1"})
    assert missing.status_code == 400, missing.text
    assert missing.json()["code"] == "IDEMPOTENCY_KEY_REQUIRED"

    key = f"r11-barcode-patch-{uuid.uuid4().hex}"
    headers = auth | {"Idempotency-Key": key, "If-Match": "1"}
    first = await item_client.patch(path, json={"is_active": False}, headers=headers)
    assert first.status_code == 200, first.text
    assert first.json()["is_active"] is False and first.json()["version"] == 2

    replay = await item_client.patch(path, json={"is_active": False}, headers=headers)
    assert replay.status_code == 200, replay.text
    assert replay.json() == first.json()
    fetched = await item_client.get(path, headers=auth)
    assert fetched.json()["version"] == 2 and fetched.json()["is_active"] is False

    conflict = await item_client.patch(
        path, json={"is_active": True}, headers=auth | {"Idempotency-Key": key, "If-Match": "2"}
    )
    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["code"] == "IDEMPOTENCY_KEY_REUSED"


async def test_kit_member_patch_and_delete_idempotency(item_client, tenant_ctx) -> None:
    component = await _create_item(item_client, tenant_ctx)
    kit = await _create_item(item_client, tenant_ctx, item_type_code="KIT")
    auth = tenant_ctx["headers"]
    kit_id = kit["id"]
    created = await item_client.post(
        f"/api/v1/items/{kit_id}/kit-members",
        json={"member_item_id": component["id"], "qty": "2", "uom_id": component["base_uom_id"]},
        headers=auth | {"Idempotency-Key": uuid.uuid4().hex},
    )
    assert created.status_code == 201, created.text
    member_id = created.json()["members"][0]["id"]
    path = f"/api/v1/items/{kit_id}/kit-members/{member_id}"

    missing_patch = await item_client.patch(path, json={"qty": "3"}, headers=auth | OMIT | {"If-Match": "1"})
    assert missing_patch.status_code == 400, missing_patch.text
    assert missing_patch.json()["code"] == "IDEMPOTENCY_KEY_REQUIRED"

    patch_key = f"r11-kit-patch-{uuid.uuid4().hex}"
    patch_headers = auth | {"Idempotency-Key": patch_key, "If-Match": "1"}
    first = await item_client.patch(path, json={"qty": "3"}, headers=patch_headers)
    assert first.status_code == 200, first.text
    assert next(entry for entry in first.json()["members"] if entry["id"] == member_id)["version"] == 2

    replay = await item_client.patch(path, json={"qty": "3"}, headers=patch_headers)
    assert replay.status_code == 200, replay.text
    assert replay.json() == first.json()
    refreshed = await item_client.get(path, headers=auth)
    assert refreshed.json()["version"] == 2 and Decimal(refreshed.json()["qty"]) == Decimal("3")

    conflict = await item_client.patch(
        path, json={"qty": "4"}, headers=auth | {"Idempotency-Key": patch_key, "If-Match": "2"}
    )
    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["code"] == "IDEMPOTENCY_KEY_REUSED"

    missing_delete = await item_client.delete(path, headers=auth | OMIT)
    assert missing_delete.status_code == 400, missing_delete.text
    assert missing_delete.json()["code"] == "IDEMPOTENCY_KEY_REQUIRED"

    delete_key = f"r11-kit-delete-{uuid.uuid4().hex}"
    deleted = await item_client.delete(path, headers=auth | {"Idempotency-Key": delete_key})
    assert deleted.status_code == 204, deleted.text
    assert deleted.content == b""
    replayed_delete = await item_client.delete(path, headers=auth | {"Idempotency-Key": delete_key})
    assert replayed_delete.status_code == 204, replayed_delete.text
    assert replayed_delete.content == b""
    gone = await item_client.get(path, headers=auth)
    assert gone.status_code == 404, gone.text


async def test_read_only_post_uom_resolve_needs_no_key(item_client, tenant_ctx) -> None:
    auth = tenant_ctx["headers"]
    uom_types = (await item_client.get("/api/v1/uom-types", headers=auth)).json()["items"]
    ea_type = next(entry for entry in uom_types if entry["code"] == "EA")
    case = next(unit for unit in ea_type["units"] if unit["code"] == "CASE")
    resolved = await item_client.post(
        "/api/v1/uom-conversions/resolve",
        json={"quantity": "2", "uom_type_id": ea_type["id"], "from_uom_id": case["id"]},
        headers=auth | OMIT,
    )
    assert resolved.status_code == 200, resolved.text
    assert resolved.json()["quantity_base"] == "24.000000000000"

    # Mutating POSTs still require the header even though the test client default was suppressed.
    missing_create = await item_client.post(
        "/api/v1/items",
        json={
            "item_number": f"R11-NOKEY-{uuid.uuid4().hex[:8].upper()}",
            "display_name": "No key",
            "item_type_code": "INVENTORY",
        },
        headers=auth | OMIT,
    )
    assert missing_create.status_code == 400, missing_create.text
    assert missing_create.json()["code"] == "IDEMPOTENCY_KEY_REQUIRED"
