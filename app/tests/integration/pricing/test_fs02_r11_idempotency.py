"""R-11 idempotency enforcement for FS-02 pricing write routes.

The R-11 route guard upgrades previously-absent PATCH/DELETE writes to require ``Idempotency-Key``:
PATCH price-level and PATCH price-rule (with ``If-Match``). Read-only POST commands
(``coupons/validate``, ``prices/resolve``, ``price-lists/generate``) stay explicitly exempt.
Covers replay (stored response), 409 conflict on key reuse with a different body, missing-key 400
``IDEMPOTENCY_KEY_REQUIRED``, and single side effect across the replay.
"""

from __future__ import annotations

import uuid

import pytest

from app.tests.integration.pricing.conftest import ITEM_A, create_level, create_price, idem

pytestmark = pytest.mark.integration

OMIT = {"X-Test-Omit-Idempotency-Key": "1"}

RULE_BODY = {
    "code": "R11-RULE",
    "name": "R11 rule",
    "rule_type": "FIXED_PRICE",
    "priority": 1,
    "conflict_policy": "HIGHER_PRIORITY",
    "criteria": [{"criterion": "ITEM", "operator": "IN", "value_text": str(ITEM_A)}],
    "action": {"action_type": "FIXED_PRICE", "value": "6"},
}


async def test_patch_price_level_requires_key_replays_and_conflicts(client) -> None:
    level = await create_level(client, code="R11", is_default=True)
    path = f"/api/v1/price-levels/{level['id']}"

    missing = await client.patch(
        path, json={"name": "No key"}, headers=OMIT | {"If-Match": str(level["version"])}
    )
    assert missing.status_code == 400, missing.text
    assert missing.json()["code"] == "IDEMPOTENCY_KEY_REQUIRED"

    key = f"r11-level-patch-{uuid.uuid4().hex}"
    headers = {"Idempotency-Key": key, "If-Match": str(level["version"])}
    first = await client.patch(path, json={"name": "R11 retail"}, headers=headers)
    assert first.status_code == 200, first.text
    assert first.json()["price_level"]["name"] == "R11 retail"
    assert first.json()["price_level"]["version"] == level["version"] + 1

    replay = await client.patch(path, json={"name": "R11 retail"}, headers=headers)
    assert replay.status_code == 200, replay.text
    assert replay.json() == first.json()
    detail = await client.get(path)
    assert detail.json()["version"] == level["version"] + 1
    assert detail.json()["name"] == "R11 retail"

    conflict = await client.patch(
        path,
        json={"name": "Different body"},
        headers={"Idempotency-Key": key, "If-Match": str(level["version"] + 1)},
    )
    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["code"] == "IDEMPOTENCY_KEY_REUSED"
    unchanged = await client.get(path)
    assert unchanged.json()["name"] == "R11 retail"


async def test_patch_price_rule_requires_key_replays_and_conflicts(client) -> None:
    created = await client.post("/api/v1/price-rules", json=RULE_BODY, headers=idem())
    assert created.status_code == 201, created.text
    rule_id = created.json()["price_rule"]["id"]
    detail = await client.get(f"/api/v1/price-rules/{rule_id}")
    assert detail.status_code == 200, detail.text
    etag = detail.headers["etag"]
    assert etag == f'"{detail.json()["version"]}"'
    path = f"/api/v1/price-rules/{rule_id}"

    missing = await client.patch(path, json={"name": "No key"}, headers=OMIT | {"If-Match": etag})
    assert missing.status_code == 400, missing.text
    assert missing.json()["code"] == "IDEMPOTENCY_KEY_REQUIRED"

    key = f"r11-rule-patch-{uuid.uuid4().hex}"
    headers = {"Idempotency-Key": key, "If-Match": etag}
    first = await client.patch(path, json={"name": "R11 rule updated"}, headers=headers)
    assert first.status_code == 200, first.text
    assert first.json()["price_rule"]["name"] == "R11 rule updated"
    assert first.json()["price_rule"]["version"] == 2

    replay = await client.patch(path, json={"name": "R11 rule updated"}, headers=headers)
    assert replay.status_code == 200, replay.text
    assert replay.json() == first.json()
    refreshed = await client.get(path)
    assert refreshed.json()["version"] == 2
    assert refreshed.json()["price_rule"]["name"] == "R11 rule updated"

    conflict = await client.patch(
        path,
        json={"name": "Different body"},
        headers={"Idempotency-Key": key, "If-Match": refreshed.headers["etag"]},
    )
    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["code"] == "IDEMPOTENCY_KEY_REUSED"


async def test_read_only_post_commands_are_exempt(client) -> None:
    level = await create_level(client, code="R11-EXEMPT")
    await create_price(client, level_id=level["id"], unit_price="10")
    coupon = await client.post(
        "/api/v1/coupons",
        json={
            "code": "SAVE10",
            "name": "Save 10%",
            "coupon_type": "PERCENT",
            "value": "10",
            "currency_code": "USD",
            "start_date": "2026-01-01",
            "end_date": "2026-12-31",
            "max_uses": 2,
        },
        headers=idem(),
    )
    assert coupon.status_code == 201, coupon.text

    validation = await client.post(
        "/api/v1/coupons/validate",
        json={
            "code": "SAVE10",
            "item_id": str(ITEM_A),
            "quantity": "2",
            "unit_price": "10",
            "document_date": "2026-10-21",
        },
        headers=OMIT,
    )
    assert validation.status_code == 200, validation.text
    assert validation.json()["valid"] is True

    resolved = await client.post(
        "/api/v1/prices/resolve",
        json={
            "lines": [{"line_ref": "1", "item_id": str(ITEM_A), "quantity": "2", "uom": "EA"}],
            "currency_code": "USD",
            "document_date": "2026-10-21",
        },
        headers=OMIT,
    )
    assert resolved.status_code == 200, resolved.text
    assert resolved.json()["lines"]

    generated = await client.post(
        "/api/v1/price-lists/generate",
        json={"price_level_id": level["id"], "currency_code": "USD", "as_of": "2026-10-21"},
        headers=OMIT,
    )
    assert generated.status_code == 200, generated.text
    assert generated.json()["items"] is not None or generated.json().get("rows") is not None

    # Mutating POSTs still require the header even though the test client default was suppressed.
    missing = await client.post(
        "/api/v1/price-levels",
        json={"code": "NOKEY", "name": "No key", "currency_code": "USD", "is_default": False},
        headers=OMIT,
    )
    assert missing.status_code == 400, missing.text
    assert missing.json()["code"] == "IDEMPOTENCY_KEY_REQUIRED"
