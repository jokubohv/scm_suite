"""R-11 idempotency enforcement for FS-05 costing routes.

``PATCH /cost-categories/{id}`` requires ``Idempotency-Key`` (durable replay/conflict); the
read-only ``POST /costs/reconcile`` command remains explicitly exempt and succeeds without a key.
"""

from __future__ import annotations

import uuid

import pytest

from app.tests.integration.costing.conftest import create_category

pytestmark = pytest.mark.integration

OMIT = {"X-Test-Omit-Idempotency-Key": "1"}


async def test_patch_cost_category_requires_key_replays_and_conflicts(client) -> None:
    category = await create_category(client, code="R11CAT", category_type="FREIGHT")
    path = f"/api/v1/cost-categories/{category['id']}"

    missing = await client.patch(path, json={"name": "No key"}, headers=OMIT)
    assert missing.status_code == 400, missing.text
    assert missing.json()["code"] == "IDEMPOTENCY_KEY_REQUIRED"

    key = f"r11-cost-category-patch-{uuid.uuid4().hex}"
    first = await client.patch(
        path, json={"name": "R11 freight"}, headers={"Idempotency-Key": key}
    )
    assert first.status_code == 200, first.text
    assert first.json()["name"] == "R11 freight"

    replay = await client.patch(
        path, json={"name": "R11 freight"}, headers={"Idempotency-Key": key}
    )
    assert replay.status_code == 200, replay.text
    assert replay.json() == first.json()
    detail = await client.get(path)
    assert detail.json()["name"] == "R11 freight"

    conflict = await client.patch(
        path, json={"name": "Different body"}, headers={"Idempotency-Key": key}
    )
    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["code"] == "IDEMPOTENCY_KEY_REUSED"
    unchanged = await client.get(path)
    assert unchanged.json()["name"] == "R11 freight"


async def test_read_only_post_costs_reconcile_is_exempt(client) -> None:
    without_body = await client.post("/api/v1/costs/reconcile", headers=OMIT)
    assert without_body.status_code == 200, without_body.text
    assert "drift_count" in without_body.json()

    with_body = await client.post(
        "/api/v1/costs/reconcile", json={"as_of": "2026-10-23"}, headers=OMIT
    )
    assert with_body.status_code == 200, with_body.text
    assert with_body.json()["as_of"] == "2026-10-23"


async def test_mutating_post_still_requires_key(client) -> None:
    missing = await client.post(
        "/api/v1/cost-categories",
        json={"code": "R11NOKEY", "name": "No key", "category_type": "FREIGHT"},
        headers=OMIT,
    )
    assert missing.status_code == 400, missing.text
    assert missing.json()["code"] == "IDEMPOTENCY_KEY_REQUIRED"
