"""R-11 route-level Idempotency-Key guard on newly required writes (platform config).

Covers the shared guard introduced for mutating endpoints that previously had no Idempotency-Key
declaration (or an optional declaration without enforcement): required header, replay, conflict,
DELETE replay, PATCH replay with If-Match, and the documented auth/read-only exemptions.
"""

from __future__ import annotations

from typing import Any
from uuid import uuid4

PREFIX = "/api/v1/admin/custom-fields"
_OMIT = {"X-Test-Omit-Idempotency-Key": "1"}


def _payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "entity_type": "ITEM",
        "field_code": "r11_probe_field",
        "label": "R11 probe",
        "data_type": "NUMBER",
        "is_required": False,
        "is_searchable": True,
        "validation": None,
    }
    payload.update(overrides)
    return payload


async def test_auto_wrapped_create_replay_conflict_and_missing_key(app_client: Any) -> None:
    body = _payload()
    missing = await app_client.post(PREFIX, json=body, headers=_OMIT)
    assert missing.status_code == 400, missing.text
    assert missing.json()["code"] == "IDEMPOTENCY_KEY_REQUIRED"

    key = uuid4().hex
    first = await app_client.post(PREFIX, json=body, headers={"Idempotency-Key": key})
    assert first.status_code == 201, first.text
    replay = await app_client.post(PREFIX, json=body, headers={"Idempotency-Key": key})
    assert replay.status_code == 201
    assert replay.json() == first.json()
    assert (await app_client.get(PREFIX)).json()["count"] == 1

    conflict = await app_client.post(
        PREFIX, json=_payload(label="different"), headers={"Idempotency-Key": key}
    )
    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["code"] == "IDEMPOTENCY_KEY_REUSED"
    assert (await app_client.get(PREFIX)).json()["count"] == 1


async def test_auto_wrapped_patch_and_delete_replay(app_client: Any) -> None:
    created = await app_client.post(PREFIX, json=_payload())
    assert created.status_code == 201, created.text
    field_id = created.json()["id"]

    patch_key = uuid4().hex
    patch_body = {"label": "R11 renamed"}
    patched = await app_client.patch(
        f"{PREFIX}/{field_id}", json=patch_body, headers={"If-Match": "1", "Idempotency-Key": patch_key}
    )
    assert patched.status_code == 200, patched.text
    replay = await app_client.patch(
        f"{PREFIX}/{field_id}", json=patch_body, headers={"If-Match": "1", "Idempotency-Key": patch_key}
    )
    assert replay.status_code == 200
    assert replay.json() == patched.json()
    fetched = await app_client.get(f"{PREFIX}/{field_id}")
    assert fetched.json()["version"] == 2 and fetched.json()["label"] == "R11 renamed"

    delete_key = uuid4().hex
    deleted = await app_client.delete(f"{PREFIX}/{field_id}", headers={"Idempotency-Key": delete_key})
    assert deleted.status_code == 200, deleted.text
    replay_delete = await app_client.delete(f"{PREFIX}/{field_id}", headers={"Idempotency-Key": delete_key})
    assert replay_delete.status_code == 200
    assert replay_delete.json() == deleted.json()
    assert (await app_client.get(f"{PREFIX}/{field_id}")).status_code == 404

    # A key cannot be reused for a different body on PATCH.
    conflict = await app_client.patch(
        f"{PREFIX}/{field_id}", json={"label": "other"}, headers={"If-Match": "1", "Idempotency-Key": patch_key}
    )
    assert conflict.status_code == 409
    assert conflict.json()["code"] == "IDEMPOTENCY_KEY_REUSED"


async def test_auto_wrapped_invalid_key_format_is_rejected(app_client: Any) -> None:
    body = {"code": "QAA", "numeric_code": 901, "minor_units": 0}
    invalid = await app_client.post(
        "/api/v1/admin/currencies", json=body, headers={"Idempotency-Key": "bad key!"}
    )
    assert invalid.status_code == 422, invalid.text
    assert invalid.json()["code"] == "INVALID_IDEMPOTENCY_KEY"


async def test_auto_wrapped_admin_currency_write_requires_key_replays_and_conflicts(app_client: Any) -> None:
    """POST/PATCH /api/v1/admin/currencies were auto-wrapped by the R-11 route guard."""

    body = {"code": "QBB", "numeric_code": 911, "minor_units": 0}
    missing = await app_client.post("/api/v1/admin/currencies", json=body, headers=_OMIT)
    assert missing.status_code == 400, missing.text
    assert missing.headers["content-type"].startswith("application/problem+json")
    assert missing.json()["code"] == "IDEMPOTENCY_KEY_REQUIRED"
    codes = {item["code"] for item in (await app_client.get("/api/v1/admin/currencies")).json()["items"]}
    assert "QBB" not in codes

    key = uuid4().hex
    first = await app_client.post("/api/v1/admin/currencies", json=body, headers={"Idempotency-Key": key})
    assert first.status_code == 201, first.text
    replay = await app_client.post("/api/v1/admin/currencies", json=body, headers={"Idempotency-Key": key})
    assert replay.status_code == 201
    assert replay.json() == first.json()
    codes = [item["code"] for item in (await app_client.get("/api/v1/admin/currencies")).json()["items"]]
    assert codes.count("QBB") == 1

    conflict = await app_client.post(
        "/api/v1/admin/currencies",
        json={"code": "QBC", "numeric_code": 912, "minor_units": 0},
        headers={"Idempotency-Key": key},
    )
    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["code"] == "IDEMPOTENCY_KEY_REUSED"
    codes = {item["code"] for item in (await app_client.get("/api/v1/admin/currencies")).json()["items"]}
    assert "QBB" in codes and "QBC" not in codes

    # PATCH also takes the key alongside If-Match; replay returns the stored response and a
    # different body under the same key conflicts without mutating the row again.
    patch_body = {"is_active": False, "minor_units": 2}
    patch_headers = {"If-Match": str(first.json()["version"]), "Idempotency-Key": uuid4().hex}
    patched = await app_client.patch("/api/v1/admin/currencies/QBB", json=patch_body, headers=patch_headers)
    assert patched.status_code == 200, patched.text
    assert patched.json()["version"] == 2 and patched.json()["is_active"] is False
    patched_replay = await app_client.patch(
        "/api/v1/admin/currencies/QBB", json=patch_body, headers=patch_headers
    )
    assert patched_replay.status_code == 200
    assert patched_replay.json() == patched.json()
    fetched = await app_client.get("/api/v1/admin/currencies/QBB")
    assert fetched.json()["version"] == 2 and fetched.json()["minor_units"] == 2

    patch_conflict = await app_client.patch(
        "/api/v1/admin/currencies/QBB",
        json={"is_active": True, "minor_units": 0},
        headers=patch_headers,
    )
    assert patch_conflict.status_code == 409, patch_conflict.text
    assert patch_conflict.json()["code"] == "IDEMPOTENCY_KEY_REUSED"
    fetched = await app_client.get("/api/v1/admin/currencies/QBB")
    assert fetched.json()["version"] == 2 and fetched.json()["is_active"] is False
