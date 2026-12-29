"""FS-04 ``If-Match`` optimistic concurrency for every PATCH route + worksheet ``/refresh``.

Covers the four PATCH routes that previously ignored ``If-Match`` (reason codes and the three
bulk document endpoints) plus single-document PATCH consistency:

* positive int / quoted ETag / weak ``W/"N"`` accepted; absent header preserves legacy behaviour;
* malformed / zero / negative / ``*`` -> 422 ``PRECONDITION_INVALID`` before any write;
* stale version -> 412 ``STALE_VERSION`` with no side effects;
* bulk: header applies to ids without an explicit per-item ``versions`` entry; conflicting
  header + per-item entry -> 422; body ``versions`` map remains supported; failures roll back all
  target rows (no partial writes).
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from app.tests.integration.inventory_ledger.conftest import _insert_location

pytestmark = pytest.mark.integration

DAY = "2026-10-23"


def _headers(world: dict[str, Any], key: str | None = None, **extra: str) -> dict[str, str]:
    headers = dict(world["headers"])
    headers.update(extra)
    headers["Idempotency-Key"] = key or uuid.uuid4().hex
    return headers


async def _detail(client: Any, world: dict[str, Any], path: str) -> dict[str, Any]:
    response = await client.get(path, headers=world["headers"])
    assert response.status_code == 200, response.text
    return response.json()


async def _make_adjustment(client: Any, world: dict[str, Any]) -> dict[str, Any]:
    response = await client.post(
        "/api/v1/inventory-adjustments",
        json={
            "transaction_date": DAY,
            "memo": "if-match adjustment",
            "lines": [
                {
                    "item_id": str(world["item_id"]),
                    "location_id": str(world["location_id"]),
                    "inventory_status_id": str(world["status_id"]),
                    "qty_delta": "1",
                    "unit_cost": "2",
                }
            ],
        },
        headers=_headers(world),
    )
    assert response.status_code == 201, response.text
    return response.json()


async def _make_worksheet(client: Any, world: dict[str, Any], *, memo: str = "if-match worksheet") -> dict[str, Any]:
    response = await client.post(
        "/api/v1/inventory-worksheets",
        json={
            "transaction_date": DAY,
            "memo": memo,
            "lines": [
                {
                    "item_id": str(world["item_id"]),
                    "location_id": str(world["location_id"]),
                    "inventory_status_id": str(world["status_id"]),
                    "new_qty": "5",
                }
            ],
        },
        headers=_headers(world),
    )
    assert response.status_code == 201, response.text
    return response.json()


async def _make_transfer(
    client: Any, world: dict[str, Any], destination: uuid.UUID, *, memo: str = "if-match transfer"
) -> dict[str, Any]:
    response = await client.post(
        "/api/v1/inventory-transfers",
        json={
            "transaction_date": DAY,
            "memo": memo,
            "from_location_id": str(world["location_id"]),
            "to_location_id": str(destination),
            "lines": [
                {
                    "item_id": str(world["item_id"]),
                    "qty": "1",
                    "inventory_status_id": str(world["status_id"]),
                }
            ],
        },
        headers=_headers(world),
    )
    assert response.status_code == 201, response.text
    return response.json()


async def _make_transfer_order(
    client: Any, world: dict[str, Any], destination: uuid.UUID, *, memo: str = "if-match TO"
) -> dict[str, Any]:
    response = await client.post(
        "/api/v1/transfer-orders",
        json={
            "transaction_date": DAY,
            "memo": memo,
            "from_location_id": str(world["location_id"]),
            "to_location_id": str(destination),
            "in_transit_ownership": "SOURCE",
            "lines": [{"item_id": str(world["item_id"]), "qty_requested": "1"}],
        },
        headers=_headers(world),
    )
    assert response.status_code == 201, response.text
    return response.json()


async def _destination(db_session: Any, world: dict[str, Any], label: str) -> uuid.UUID:
    return await _insert_location(
        db_session, world["tenant_id"], code=f"IFM-{label}-{uuid.uuid4().hex[:5]}"
    )


async def test_single_document_patch_if_match_roundtrip_stale_and_malformed(
    ledger_client: Any, world: dict[str, Any], db_session: Any
) -> None:
    destination = await _destination(db_session, world, "SINGLE")
    cases = [
        ("/api/v1/inventory-adjustments", lambda: _make_adjustment(ledger_client, world), "if-match adjustment"),
        ("/api/v1/inventory-worksheets", lambda: _make_worksheet(ledger_client, world), "if-match worksheet"),
        (
            "/api/v1/inventory-transfers",
            lambda: _make_transfer(ledger_client, world, destination),
            "if-match transfer",
        ),
        (
            "/api/v1/transfer-orders",
            lambda: _make_transfer_order(ledger_client, world, destination),
            "if-match TO",
        ),
    ]
    for base_path, factory, initial_memo in cases:
        created = await factory()
        document_id = created["id"]
        path = f"{base_path}/{document_id}"
        detail = await _detail(ledger_client, world, path)
        assert detail["version"] == 1
        assert detail["memo"] == initial_memo

        response = await ledger_client.get(path, headers=world["headers"])
        assert response.headers.get("etag") == '"1"'

        for bad in ("abc", "0", "-1", "*", 'W/"', '"2'):
            malformed = await ledger_client.patch(
                path, json={"memo": "malformed"}, headers=_headers(world, **{"If-Match": bad})
            )
            assert malformed.status_code == 422, (base_path, bad, malformed.text)
            assert malformed.json()["code"] == "PRECONDITION_INVALID"
        unchanged = await _detail(ledger_client, world, path)
        assert unchanged["version"] == 1 and unchanged["memo"] == initial_memo

        patched = await ledger_client.patch(
            path, json={"memo": "quoted ok"}, headers=_headers(world, **{"If-Match": response.headers["etag"]})
        )
        assert patched.status_code == 200, patched.text
        assert patched.json()["version"] == 2 and patched.json()["memo"] == "quoted ok"

        stale = await ledger_client.patch(
            path, json={"memo": "stale"}, headers=_headers(world, **{"If-Match": '"1"'})
        )
        assert stale.status_code == 412, stale.text
        assert stale.json()["code"] == "STALE_VERSION"
        after_stale = await _detail(ledger_client, world, path)
        assert after_stale["version"] == 2 and after_stale["memo"] == "quoted ok"

        weak = await ledger_client.patch(
            path, json={"memo": "weak ok"}, headers=_headers(world, **{"If-Match": 'W/"2"'})
        )
        assert weak.status_code == 200, weak.text
        assert weak.json()["version"] == 3 and weak.json()["memo"] == "weak ok"

        absent = await ledger_client.patch(path, json={"memo": "no precondition"}, headers=_headers(world))
        assert absent.status_code == 200, absent.text
        assert absent.json()["version"] == 4 and absent.json()["memo"] == "no precondition"

        missing = await ledger_client.patch(
            f"{base_path}/{uuid.uuid4()}", json={"memo": "missing"}, headers=_headers(world, **{"If-Match": '"1"'})
        )
        assert missing.status_code == 404, missing.text
        assert missing.json()["code"] == "NOT_FOUND"


async def test_reason_code_patch_if_match_atomic_stale_and_malformed(
    ledger_client: Any, world: dict[str, Any]
) -> None:
    created = await ledger_client.post(
        "/api/v1/inventory-reason-codes",
        json={"code": "IFM-RC", "name": "Initial", "reason_type": "ADJUSTMENT", "account_ref": "4000"},
        headers=_headers(world),
    )
    assert created.status_code == 201, created.text
    reason_id = created.json()["id"]
    path = f"/api/v1/inventory-reason-codes/{reason_id}"

    listing = await ledger_client.get("/api/v1/inventory-reason-codes", headers=world["headers"])
    assert listing.status_code == 200, listing.text
    row = next(item for item in listing.json()["items"] if item["id"] == reason_id)
    assert row["version"] == 1 and row["name"] == "Initial"

    # Stale precondition from the start -> 412, no mutation.
    stale_initial = await ledger_client.patch(
        path, json={"name": "Stale initial"}, headers=_headers(world, **{"If-Match": '"2"'})
    )
    assert stale_initial.status_code == 412, stale_initial.text
    assert stale_initial.json()["code"] == "STALE_VERSION"
    current = (await ledger_client.get("/api/v1/inventory-reason-codes", headers=world["headers"])).json()
    row = next(item for item in current["items"] if item["id"] == reason_id)
    assert row["version"] == 1 and row["name"] == "Initial" and row["is_active"] is True

    for bad in ("abc", "0", "-1", "*", 'W/"', '"3'):
        malformed = await ledger_client.patch(
            path, json={"name": "Malformed"}, headers=_headers(world, **{"If-Match": bad})
        )
        assert malformed.status_code == 422, (bad, malformed.text)
        assert malformed.json()["code"] == "PRECONDITION_INVALID"
    current = (await ledger_client.get("/api/v1/inventory-reason-codes", headers=world["headers"])).json()
    row = next(item for item in current["items"] if item["id"] == reason_id)
    assert row["version"] == 1 and row["name"] == "Initial"

    patched = await ledger_client.patch(
        path,
        json={"name": "Renamed", "is_active": False},
        headers=_headers(world, **{"If-Match": '"1"'}),
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["version"] == 2
    assert patched.json()["name"] == "Renamed" and patched.json()["is_active"] is False
    assert patched.json()["account_ref"] == "4000"

    stale = await ledger_client.patch(
        path, json={"name": "Stale again"}, headers=_headers(world, **{"If-Match": '"1"'})
    )
    assert stale.status_code == 412, stale.text
    assert stale.json()["code"] == "STALE_VERSION"
    current = (await ledger_client.get("/api/v1/inventory-reason-codes", headers=world["headers"])).json()
    row = next(item for item in current["items"] if item["id"] == reason_id)
    assert row["version"] == 2 and row["name"] == "Renamed" and row["is_active"] is False

    weak = await ledger_client.patch(
        path, json={"name": "Weak"}, headers=_headers(world, **{"If-Match": 'W/"2"'})
    )
    assert weak.status_code == 200, weak.text
    assert weak.json()["version"] == 3 and weak.json()["name"] == "Weak"

    # Empty patch still enforces the precondition (stale rejected, matching version accepted with no bump).
    empty_stale = await ledger_client.patch(
        path, json={}, headers=_headers(world, **{"If-Match": '"1"'})
    )
    assert empty_stale.status_code == 412, empty_stale.text
    assert empty_stale.json()["code"] == "STALE_VERSION"
    empty_ok = await ledger_client.patch(
        path, json={}, headers=_headers(world, **{"If-Match": '"3"'})
    )
    assert empty_ok.status_code == 200, empty_ok.text
    assert empty_ok.json()["version"] == 3

    absent = await ledger_client.patch(path, json={"name": "No precondition"}, headers=_headers(world))
    assert absent.status_code == 200, absent.text
    assert absent.json()["version"] == 4 and absent.json()["name"] == "No precondition"

    missing = await ledger_client.patch(
        f"/api/v1/inventory-reason-codes/{uuid.uuid4()}",
        json={"name": "Missing"},
        headers=_headers(world, **{"If-Match": '"1"'}),
    )
    assert missing.status_code == 404, missing.text
    assert missing.json()["code"] == "NOT_FOUND"


@pytest.mark.parametrize("kind", ["worksheets", "transfers", "transfer-orders"])
async def test_bulk_patch_if_match_header_versions_map_and_atomicity(
    ledger_client: Any, world: dict[str, Any], db_session: Any, kind: str
) -> None:
    destination = await _destination(db_session, world, "BULK")
    if kind == "worksheets":
        base_path = "/api/v1/inventory-worksheets"

        async def create(memo: str) -> dict[str, Any]:
            return await _make_worksheet(ledger_client, world, memo=memo)
    elif kind == "transfers":
        base_path = "/api/v1/inventory-transfers"

        async def create(memo: str) -> dict[str, Any]:
            return await _make_transfer(ledger_client, world, destination, memo=memo)
    else:
        base_path = "/api/v1/transfer-orders"

        async def create(memo: str) -> dict[str, Any]:
            return await _make_transfer_order(ledger_client, world, destination, memo=memo)

    doc_a = await create("initial A")
    doc_b = await create("initial B")
    id_a, id_b = doc_a["id"], doc_b["id"]
    path_a, path_b = f"{base_path}/{id_a}", f"{base_path}/{id_b}"
    assert doc_a["version"] == 1 and doc_b["version"] == 1

    async def bulk(patch: dict[str, Any], *, ids: list[str], versions: Any = None, if_match: str | None = None) -> Any:
        body: dict[str, Any] = {"ids": ids, "patch": patch}
        if versions is not None:
            body["versions"] = versions
        extra = {"If-Match": if_match} if if_match is not None else {}
        return await ledger_client.patch(base_path, json=body, headers=_headers(world, **extra))

    # Malformed header -> 422 before any write.
    malformed = await bulk({"memo": "bad header"}, ids=[id_a, id_b], if_match="bad")
    assert malformed.status_code == 422, malformed.text
    assert malformed.json()["code"] == "PRECONDITION_INVALID"
    assert (await _detail(ledger_client, world, path_a))["version"] == 1
    assert (await _detail(ledger_client, world, path_b))["version"] == 1

    # Stale header on both (both are version 1) -> 412, neither changed.
    stale = await bulk({"memo": "stale header"}, ids=[id_a, id_b], if_match='"2"')
    assert stale.status_code == 412, stale.text
    assert stale.json()["code"] == "STALE_VERSION"
    assert (await _detail(ledger_client, world, path_a))["memo"] == "initial A"
    assert (await _detail(ledger_client, world, path_b))["memo"] == "initial B"

    # Header version applies to every targeted document without an explicit per-item entry.
    header_ok = await bulk({"memo": "header edit"}, ids=[id_a, id_b], if_match='"1"')
    assert header_ok.status_code == 200, header_ok.text
    assert header_ok.json()["updated"] == 2
    assert [item["version"] for item in header_ok.json()["items"]] == [2, 2]
    assert (await _detail(ledger_client, world, path_a))["memo"] == "header edit"
    assert (await _detail(ledger_client, world, path_b))["memo"] == "header edit"

    # Body versions map remains supported: give A an extra version, then patch both via the map.
    bumped = await ledger_client.patch(
        path_a, json={"memo": "single bump"}, headers=_headers(world, **{"If-Match": '"2"'})
    )
    assert bumped.status_code == 200, bumped.text
    assert bumped.json()["version"] == 3
    map_ok = await bulk(
        {"memo": "map edit"},
        ids=[id_a, id_b],
        versions={id_a: 3, id_b: "2"},
    )
    assert map_ok.status_code == 200, map_ok.text
    assert [item["version"] for item in map_ok.json()["items"]] == [4, 3]
    assert (await _detail(ledger_client, world, path_a))["memo"] == "map edit"
    assert (await _detail(ledger_client, world, path_b))["memo"] == "map edit"

    # Header + conflicting per-item entry -> 422, no writes.
    conflict = await bulk(
        {"memo": "conflict"},
        ids=[id_a, id_b],
        versions={id_a: 4, id_b: 2},
        if_match='"4"',
    )
    assert conflict.status_code == 422, conflict.text
    assert conflict.json()["code"] == "PRECONDITION_INVALID"
    assert (await _detail(ledger_client, world, path_a))["memo"] == "map edit"
    assert (await _detail(ledger_client, world, path_b))["memo"] == "map edit"

    # Malformed body versions entry -> 422, no writes.
    malformed_map = await bulk({"memo": "bad map"}, ids=[id_a, id_b], versions={id_a: 0})
    assert malformed_map.status_code == 422, malformed_map.text
    assert malformed_map.json()["code"] == "PRECONDITION_INVALID"
    not_a_map = await bulk({"memo": "not a map"}, ids=[id_a, id_b], versions=[4, 3])
    assert not_a_map.status_code == 422, not_a_map.text
    assert not_a_map.json()["code"] in {"PRECONDITION_INVALID", "VALIDATION_ERROR"}

    # Header + per-item entries that agree are accepted by the precondition parser, then B's stale
    # row (version 3) rejects the whole request with 412 and no writes.
    agree_stale = await bulk(
        {"memo": "agree stale"},
        ids=[id_a, id_b],
        versions={id_a: 4, id_b: 4},
        if_match='"4"',
    )
    assert agree_stale.status_code == 412, agree_stale.text
    assert agree_stale.json()["code"] == "STALE_VERSION"
    assert (await _detail(ledger_client, world, path_a))["version"] == 4
    assert (await _detail(ledger_client, world, path_b))["version"] == 3
    assert (await _detail(ledger_client, world, path_a))["memo"] == "map edit"
    assert (await _detail(ledger_client, world, path_b))["memo"] == "map edit"

    # A stale row aborts the whole bulk without partial writes: A (version 4) matches header 4,
    # B (version 3) is stale -> 412 and A must remain untouched.
    partial = await bulk({"memo": "must not persist"}, ids=[id_a, id_b], if_match='"4"')
    assert partial.status_code == 412, partial.text
    assert partial.json()["code"] == "STALE_VERSION"
    a_after = await _detail(ledger_client, world, path_a)
    b_after = await _detail(ledger_client, world, path_b)
    assert a_after["version"] == 4 and a_after["memo"] == "map edit"
    assert b_after["version"] == 3 and b_after["memo"] == "map edit"

    # Missing id in a later row also rolls back earlier updates (atomic all-or-nothing).
    missing_id = str(uuid.uuid4())
    absent_row = await bulk(
        {"memo": "must not persist either"},
        ids=[id_a, missing_id],
        versions={id_a: 4},
    )
    assert absent_row.status_code == 404, absent_row.text
    a_after_missing = await _detail(ledger_client, world, path_a)
    assert a_after_missing["version"] == 4 and a_after_missing["memo"] == "map edit"

    # Absent header and absent versions map preserves the legacy unconditional bulk update.
    legacy = await bulk({"memo": "legacy edit"}, ids=[id_a, id_b])
    assert legacy.status_code == 200, legacy.text
    assert [item["version"] for item in legacy.json()["items"]] == [5, 4]
    assert (await _detail(ledger_client, world, path_a))["memo"] == "legacy edit"
    assert (await _detail(ledger_client, world, path_b))["memo"] == "legacy edit"
