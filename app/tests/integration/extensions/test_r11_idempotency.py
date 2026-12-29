"""R-11 idempotency for FS-14 extensions: required header, replay, conflict and missing-key opt-out."""

from __future__ import annotations

from typing import Any
from uuid import uuid4

import pytest

pytestmark = pytest.mark.integration

_OMIT = {"X-Test-Omit-Idempotency-Key": "1"}


def _headers(world: dict[str, Any], **extra: str) -> dict[str, str]:
    return {**world["headers"], **extra}


async def test_customer_part_create_requires_key_replays_and_conflicts(client: Any, world: dict[str, Any]) -> None:
    payload = {
        "item_id": str(world["item_id"]),
        "external_customer_ref": "CUST-R11",
        "customer_part_number": "CP-R11",
        "description": "R11 mapping",
    }
    missing = await client.post("/api/v1/customer-parts", json=payload, headers=_headers(world, **_OMIT))
    assert missing.status_code == 400, missing.text
    assert missing.json()["code"] == "IDEMPOTENCY_KEY_REQUIRED"

    key = uuid4().hex
    first = await client.post(
        "/api/v1/customer-parts", json=payload, headers=_headers(world, **{"Idempotency-Key": key})
    )
    assert first.status_code == 201, first.text
    replay = await client.post(
        "/api/v1/customer-parts", json=payload, headers=_headers(world, **{"Idempotency-Key": key})
    )
    assert replay.status_code == 201, replay.text
    assert replay.json() == first.json()

    listed = await client.get(
        "/api/v1/customer-parts",
        params={"external_customer_ref": "CUST-R11"},
        headers=world["headers"],
    )
    assert listed.status_code == 200, listed.text
    assert len(listed.json()["items"]) == 1, "replay must not create a second customer part mapping"

    conflict = await client.post(
        "/api/v1/customer-parts",
        json={**payload, "description": "different"},
        headers=_headers(world, **{"Idempotency-Key": key}),
    )
    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["code"] == "IDEMPOTENCY_KEY_REUSED"

    unchanged = await client.get(f"/api/v1/customer-parts/{first.json()['id']}", headers=world["headers"])
    assert unchanged.status_code == 200, unchanged.text
    assert unchanged.json()["description"] == "R11 mapping"


async def test_warranty_registration_requires_key_replays_and_conflicts(client: Any, world: dict[str, Any]) -> None:
    payload = {
        "item_id": str(world["item_id"]),
        "external_customer_ref": "CUST-R11-REG",
        "external_invoice_ref": "INV-R11-REG",
        "registered_at": "2026-01-15T00:00:00Z",
        "source": "MANUAL",
    }
    missing = await client.post("/api/v1/warranty/registrations", json=payload, headers=_headers(world, **_OMIT))
    assert missing.status_code == 400, missing.text
    assert missing.json()["code"] == "IDEMPOTENCY_KEY_REQUIRED"

    key = uuid4().hex
    first = await client.post(
        "/api/v1/warranty/registrations",
        json=payload,
        headers=_headers(world, **{"Idempotency-Key": key}),
    )
    assert first.status_code == 201, first.text
    registration_id = first.json()["id"]
    replay = await client.post(
        "/api/v1/warranty/registrations",
        json=payload,
        headers=_headers(world, **{"Idempotency-Key": key}),
    )
    assert replay.status_code == 201, replay.text
    assert replay.json() == first.json()

    listed = await client.get(
        "/api/v1/warranty/registrations",
        params={"customer_ref": "CUST-R11-REG"},
        headers=world["headers"],
    )
    assert listed.status_code == 200, listed.text
    assert len(listed.json()["items"]) == 1, "replay must not create a second registration"

    conflict = await client.post(
        "/api/v1/warranty/registrations",
        json={**payload, "external_invoice_ref": "INV-R11-OTHER"},
        headers=_headers(world, **{"Idempotency-Key": key}),
    )
    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["code"] == "IDEMPOTENCY_KEY_REUSED"

    unchanged = await client.get(f"/api/v1/warranty/registrations/{registration_id}", headers=world["headers"])
    assert unchanged.status_code == 200, unchanged.text
    assert unchanged.json()["external_invoice_ref"] == "INV-R11-REG"


async def test_warranty_terms_put_requires_key_replays_and_conflicts(client: Any, world: dict[str, Any]) -> None:
    url = f"/api/v1/items/{world['item_id']}/warranty"
    payload = {
        "duration_months": 24,
        "terms": "standard",
        "coverage": {"parts": True, "labor": True},
    }
    missing = await client.put(url, json=payload, headers=_headers(world, **_OMIT))
    assert missing.status_code == 400, missing.text
    assert missing.json()["code"] == "IDEMPOTENCY_KEY_REQUIRED"

    key = uuid4().hex
    first = await client.put(url, json=payload, headers=_headers(world, **{"Idempotency-Key": key}))
    assert first.status_code == 200, first.text
    replay = await client.put(url, json=payload, headers=_headers(world, **{"Idempotency-Key": key}))
    assert replay.status_code == 200, replay.text
    assert replay.json() == first.json()
    assert replay.json()["warranty"]["warranty_duration_months"] == 24

    conflict = await client.put(
        url,
        json={**payload, "duration_months": 36},
        headers=_headers(world, **{"Idempotency-Key": key}),
    )
    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["code"] == "IDEMPOTENCY_KEY_REUSED"

    current = await client.get(url, headers=world["headers"])
    assert current.status_code == 200, current.text
    assert current.json()["warranty"]["warranty_duration_months"] == 24


async def test_customer_part_patch_requires_key_replays_and_conflicts(client: Any, world: dict[str, Any]) -> None:
    created = await client.post(
        "/api/v1/customer-parts",
        json={
            "item_id": str(world["item_id"]),
            "external_customer_ref": "CUST-R11-PATCH",
            "customer_part_number": "CP-R11-PATCH",
            "description": "before",
        },
        headers=world["headers"],
    )
    assert created.status_code == 201, created.text
    url = f"/api/v1/customer-parts/{created.json()['id']}"

    missing = await client.patch(url, json={"description": "after"}, headers=_headers(world, **_OMIT))
    assert missing.status_code == 400, missing.text
    assert missing.json()["code"] == "IDEMPOTENCY_KEY_REQUIRED"

    key = uuid4().hex
    first = await client.patch(url, json={"description": "after"}, headers=_headers(world, **{"Idempotency-Key": key}))
    assert first.status_code == 200, first.text
    assert first.json()["description"] == "after"
    replay = await client.patch(url, json={"description": "after"}, headers=_headers(world, **{"Idempotency-Key": key}))
    assert replay.status_code == 200, replay.text
    assert replay.json() == first.json()

    conflict = await client.patch(
        url,
        json={"description": "different"},
        headers=_headers(world, **{"Idempotency-Key": key}),
    )
    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["code"] == "IDEMPOTENCY_KEY_REUSED"

    unchanged = await client.get(url, headers=world["headers"])
    assert unchanged.status_code == 200, unchanged.text
    assert unchanged.json()["description"] == "after"
