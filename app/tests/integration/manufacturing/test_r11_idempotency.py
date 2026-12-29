"""R-11 idempotency for FS-09 manufacturing: auto-wrapped write routes require the header, replay
same key + body, reject key reuse with a different body and replay 204 DELETE without re-applying."""

from __future__ import annotations

from datetime import date
from typing import Any
from uuid import uuid4

import pytest

pytestmark = pytest.mark.integration

TODAY = date.today().isoformat()
_OMIT = {"X-Test-Omit-Idempotency-Key": "1"}


def _headers(world: dict[str, Any], **extra: str) -> dict[str, str]:
    return {**world["headers"], **extra}


def _work_order_payload(world: dict[str, Any], **overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "assembly_item_id": str(world["assembly_item_id"]),
        "qty_ordered": "2",
        "start_date": TODAY,
        "end_date": TODAY,
    }
    payload.update(overrides)
    return payload


async def test_work_order_create_requires_key_replays_and_conflicts(client: Any, world: dict[str, Any]) -> None:
    payload = _work_order_payload(world)
    missing = await client.post("/api/v1/work-orders", json=payload, headers=_headers(world, **_OMIT))
    assert missing.status_code == 400, missing.text
    assert missing.json()["code"] == "IDEMPOTENCY_KEY_REQUIRED"

    key = uuid4().hex
    first = await client.post("/api/v1/work-orders", json=payload, headers=_headers(world, **{"Idempotency-Key": key}))
    assert first.status_code == 201, first.text
    work_order = first.json()["work_order"]
    replay = await client.post("/api/v1/work-orders", json=payload, headers=_headers(world, **{"Idempotency-Key": key}))
    assert replay.status_code == 201, replay.text
    assert replay.json() == first.json()

    listed = await client.get(
        "/api/v1/work-orders",
        params={"assembly_item_id": str(world["assembly_item_id"])},
        headers=world["headers"],
    )
    assert listed.status_code == 200, listed.text
    assert [item["id"] for item in listed.json()["items"]].count(work_order["id"]) == 1
    assert len(listed.json()["items"]) == 1, "replay must not create a second work order"

    conflict = await client.post(
        "/api/v1/work-orders",
        json=_work_order_payload(world, qty_ordered="3"),
        headers=_headers(world, **{"Idempotency-Key": key}),
    )
    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["code"] == "IDEMPOTENCY_KEY_REUSED"

    still_one = await client.get(
        "/api/v1/work-orders",
        params={"assembly_item_id": str(world["assembly_item_id"])},
        headers=world["headers"],
    )
    assert len(still_one.json()["items"]) == 1
    assert still_one.json()["items"][0]["qty_ordered"].startswith("2.")


async def test_bom_create_and_patch_require_key_replay_and_conflict(client: Any, world: dict[str, Any]) -> None:
    payload = {
        "assembly_item_id": str(world["assembly_item_id"]),
        "bom_code": "R11-BOM",
        "name": "R11 BOM",
    }
    missing = await client.post("/api/v1/boms", json=payload, headers=_headers(world, **_OMIT))
    assert missing.status_code == 400, missing.text
    assert missing.json()["code"] == "IDEMPOTENCY_KEY_REQUIRED"

    create_key = uuid4().hex
    created = await client.post(
        "/api/v1/boms", json=payload, headers=_headers(world, **{"Idempotency-Key": create_key})
    )
    assert created.status_code == 201, created.text
    bom_id = created.json()["bom"]["id"]

    create_replay = await client.post(
        "/api/v1/boms", json=payload, headers=_headers(world, **{"Idempotency-Key": create_key})
    )
    assert create_replay.status_code == 201, create_replay.text
    assert create_replay.json() == created.json()

    create_conflict = await client.post(
        "/api/v1/boms",
        json={**payload, "name": "Different BOM"},
        headers=_headers(world, **{"Idempotency-Key": create_key}),
    )
    assert create_conflict.status_code == 409, create_conflict.text
    assert create_conflict.json()["code"] == "IDEMPOTENCY_KEY_REUSED"

    url = f"/api/v1/boms/{bom_id}"
    missing_patch = await client.patch(url, json={"name": "Renamed"}, headers=_headers(world, **_OMIT))
    assert missing_patch.status_code == 400, missing_patch.text
    assert missing_patch.json()["code"] == "IDEMPOTENCY_KEY_REQUIRED"

    patch_key = uuid4().hex
    patched = await client.patch(
        url, json={"name": "Renamed"}, headers=_headers(world, **{"Idempotency-Key": patch_key})
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["bom"]["name"] == "Renamed"
    patch_replay = await client.patch(
        url, json={"name": "Renamed"}, headers=_headers(world, **{"Idempotency-Key": patch_key})
    )
    assert patch_replay.status_code == 200, patch_replay.text
    assert patch_replay.json() == patched.json()

    patch_conflict = await client.patch(
        url, json={"name": "Other"}, headers=_headers(world, **{"Idempotency-Key": patch_key})
    )
    assert patch_conflict.status_code == 409, patch_conflict.text
    assert patch_conflict.json()["code"] == "IDEMPOTENCY_KEY_REUSED"

    current = await client.get(url, headers=world["headers"])
    assert current.status_code == 200, current.text
    assert current.json()["bom"]["name"] == "Renamed"


async def test_work_order_action_route_replays_and_conflicts(client: Any, world: dict[str, Any]) -> None:
    created = await client.post(
        "/api/v1/work-orders",
        json=_work_order_payload(world),
        headers=_headers(world, **{"Idempotency-Key": uuid4().hex}),
    )
    assert created.status_code == 201, created.text
    work_order_id = created.json()["work_order"]["id"]
    url = f"/api/v1/work-orders/{work_order_id}/firm"

    missing = await client.post(url, json={"reason": "r11-firm"}, headers=_headers(world, **_OMIT))
    assert missing.status_code == 400, missing.text
    assert missing.json()["code"] == "IDEMPOTENCY_KEY_REQUIRED"

    key = uuid4().hex
    payload = {"reason": "r11-firm"}
    first = await client.post(url, json=payload, headers=_headers(world, **{"Idempotency-Key": key}))
    assert first.status_code == 200, first.text
    replay = await client.post(url, json=payload, headers=_headers(world, **{"Idempotency-Key": key}))
    assert replay.status_code == 200, replay.text
    assert replay.json() == first.json()

    conflict = await client.post(url, json={"reason": "different"}, headers=_headers(world, **{"Idempotency-Key": key}))
    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["code"] == "IDEMPOTENCY_KEY_REUSED"


async def test_bom_component_delete_replays_204_without_reapplying(client: Any, world: dict[str, Any]) -> None:
    headers = world["headers"]
    bom = await client.post(
        "/api/v1/boms",
        json={
            "assembly_item_id": str(world["assembly_item_id"]),
            "bom_code": "R11-DEL",
            "name": "R11 Delete",
        },
        headers=headers,
    )
    assert bom.status_code == 201, bom.text
    bom_id = bom.json()["bom"]["id"]
    revision = await client.post(
        f"/api/v1/boms/{bom_id}/revisions",
        json={"revision_code": "R1", "effective_from": "2020-01-01"},
        headers=headers,
    )
    assert revision.status_code == 201, revision.text
    revision_id = revision.json()["revision"]["id"]
    component = await client.post(
        f"/api/v1/bom-revisions/{revision_id}/components",
        json={
            "line_number": 1,
            "component_item_id": str(world["component_item_id"]),
            "qty_per": "2",
            "uom_id": str(world["uom_id"]),
        },
        headers=headers,
    )
    assert component.status_code == 201, component.text
    component_id = component.json()["component"]["id"]
    url = f"/api/v1/bom-components/{component_id}"

    missing = await client.delete(url, headers=_headers(world, **_OMIT))
    assert missing.status_code == 400, missing.text
    assert missing.json()["code"] == "IDEMPOTENCY_KEY_REQUIRED"

    key = uuid4().hex
    deleted = await client.delete(url, headers=_headers(world, **{"Idempotency-Key": key}))
    assert deleted.status_code == 204, deleted.text
    assert deleted.content == b""

    replay = await client.delete(url, headers=_headers(world, **{"Idempotency-Key": key}))
    assert replay.status_code == 204, replay.text
    assert replay.content == b""

    listed = await client.get(f"/api/v1/bom-revisions/{revision_id}/components", headers=headers)
    assert listed.status_code == 200, listed.text
    assert listed.json()["items"] == []

    conflict = await client.request(
        "DELETE",
        url,
        json={"different": True},
        headers=_headers(world, **{"Idempotency-Key": key}),
    )
    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["code"] == "IDEMPOTENCY_KEY_REUSED"
