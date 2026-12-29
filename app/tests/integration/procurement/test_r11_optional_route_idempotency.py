"""R-11: optional-module routes are upgraded to required header + shared route guard (FS-08)."""

from __future__ import annotations

from typing import Any
from uuid import uuid4

_OMIT = {"X-Test-Omit-Idempotency-Key": "1"}


async def test_procurement_create_vendor_requires_key_and_replays(client: Any, world: dict[str, Any]) -> None:
    payload = {
        "vendor_number": "V-R11",
        "name": "R11 Supplies",
        "currency_code": "USD",
        "credit_limit": "1000",
    }
    missing = await client.post("/api/v1/vendors", json=payload, headers={**world["headers"], **_OMIT})
    assert missing.status_code == 400, missing.text
    assert missing.json()["code"] == "IDEMPOTENCY_KEY_REQUIRED"

    key = uuid4().hex
    first = await client.post("/api/v1/vendors", json=payload, headers={**world["headers"], "Idempotency-Key": key})
    assert first.status_code == 201, first.text
    replay = await client.post("/api/v1/vendors", json=payload, headers={**world["headers"], "Idempotency-Key": key})
    assert replay.status_code == 201
    assert replay.json() == first.json()

    conflict = await client.post(
        "/api/v1/vendors",
        json={**payload, "name": "Different"},
        headers={**world["headers"], "Idempotency-Key": key},
    )
    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["code"] == "IDEMPOTENCY_KEY_REUSED"

    created = await client.get(f"/api/v1/vendors/{first.json()['id']}", headers=world["headers"])
    assert created.status_code == 200 and created.json()["name"] == "R11 Supplies"


async def test_procurement_action_route_replays_through_route_guard(client: Any, world: dict[str, Any]) -> None:
    # A procurement action that previously declared an optional key but did not forward it to the
    # service store: the route-level guard now owns replay/conflict for it.
    po = await client.post(
        "/api/v1/purchase-orders",
        json={
            "vendor_id": str(world["vendor_id"]),
            "po_type": "STANDARD",
            "currency_code": "USD",
            "transaction_date": "2026-10-23",
            "ship_to_location_id": str(world["location_id"]),
            "lines": [
                {
                    "item_id": str(world["item_id"]),
                    "qty_ordered": 10,
                    "unit_price": "5",
                    "expected_receipt_date": "2026-11-01",
                }
            ],
        },
        headers={**world["headers"], "Idempotency-Key": uuid4().hex},
    )
    assert po.status_code == 201, po.text
    po_id = po.json()["id"]
    key = uuid4().hex
    payload = {"reason": "R11 cancel replay"}
    missing = await client.post(
        f"/api/v1/purchase-orders/{po_id}/cancel",
        json=payload,
        headers={**world["headers"], **_OMIT},
    )
    assert missing.status_code == 400, missing.text
    assert missing.json()["code"] == "IDEMPOTENCY_KEY_REQUIRED"

    cancelled = await client.post(
        f"/api/v1/purchase-orders/{po_id}/cancel",
        json=payload,
        headers={**world["headers"], "Idempotency-Key": key},
    )
    assert cancelled.status_code == 200, cancelled.text
    replay = await client.post(
        f"/api/v1/purchase-orders/{po_id}/cancel",
        json=payload,
        headers={**world["headers"], "Idempotency-Key": key},
    )
    assert replay.status_code == 200
    assert replay.json() == cancelled.json()
    conflict = await client.post(
        f"/api/v1/purchase-orders/{po_id}/cancel",
        json={"reason": "different body"},
        headers={**world["headers"], "Idempotency-Key": key},
    )
    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["code"] == "IDEMPOTENCY_KEY_REUSED"


async def test_procurement_patch_vendor_requires_key_and_replays(client: Any, world: dict[str, Any]) -> None:
    # PATCH previously declared no key at all; the route wrapper now requires and owns replay/conflict.
    path = f"/api/v1/vendors/{world['vendor_id']}"
    missing = await client.patch(
        path,
        json={"name": "Missing Key Vendor"},
        headers={**world["headers"], **_OMIT},
    )
    assert missing.status_code == 400, missing.text
    assert missing.json()["code"] == "IDEMPOTENCY_KEY_REQUIRED"

    key = uuid4().hex
    payload = {"name": "R11 Patched Vendor"}
    first = await client.patch(path, json=payload, headers={**world["headers"], "Idempotency-Key": key})
    assert first.status_code == 200, first.text
    assert first.json()["name"] == "R11 Patched Vendor"

    replay = await client.patch(path, json=payload, headers={**world["headers"], "Idempotency-Key": key})
    assert replay.status_code == 200
    assert replay.json() == first.json()

    conflict = await client.patch(
        path,
        json={"name": "Conflicting Vendor Name"},
        headers={**world["headers"], "Idempotency-Key": key},
    )
    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["code"] == "IDEMPOTENCY_KEY_REUSED"

    # GET reads stay keyless and observe only the first PATCH.
    current = await client.get(path, headers=world["headers"])
    assert current.status_code == 200, current.text
    assert current.json()["name"] == "R11 Patched Vendor"


async def test_procurement_patch_vendor_category_requires_key_and_replays(client: Any, world: dict[str, Any]) -> None:
    created = await client.post(
        "/api/v1/vendor-categories",
        json={"code": f"R11-{uuid4().hex[:8].upper()}", "name": "R11 Category"},
        headers={**world["headers"], "Idempotency-Key": uuid4().hex},
    )
    assert created.status_code == 201, created.text
    path = f"/api/v1/vendor-categories/{created.json()['id']}"

    missing = await client.patch(path, json={"name": "Missing Key"}, headers={**world["headers"], **_OMIT})
    assert missing.status_code == 400, missing.text
    assert missing.json()["code"] == "IDEMPOTENCY_KEY_REQUIRED"

    key = uuid4().hex
    payload = {"name": "R11 Category Renamed"}
    first = await client.patch(path, json=payload, headers={**world["headers"], "Idempotency-Key": key})
    assert first.status_code == 200, first.text
    assert first.json()["name"] == "R11 Category Renamed"

    replay = await client.patch(path, json=payload, headers={**world["headers"], "Idempotency-Key": key})
    assert replay.status_code == 200
    assert replay.json() == first.json()

    conflict = await client.patch(
        path,
        json={"name": "Different Category Name"},
        headers={**world["headers"], "Idempotency-Key": key},
    )
    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["code"] == "IDEMPOTENCY_KEY_REUSED"

    current = await client.get("/api/v1/vendor-categories", headers=world["headers"])
    assert current.status_code == 200, current.text
    by_id = {row["id"]: row for row in current.json().get("items", [])}
    assert by_id[created.json()["id"]]["name"] == "R11 Category Renamed"
