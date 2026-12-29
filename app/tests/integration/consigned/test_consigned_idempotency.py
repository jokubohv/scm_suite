"""R-11 idempotency enforcement for FS-13 consigned writes (replay / conflict / missing key)."""

from __future__ import annotations

from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import text

pytestmark = pytest.mark.integration


def _agreement_body(world: dict[str, Any], **overrides: Any) -> dict[str, Any]:
    return {
        "vendor_id": str(world["vendor_id"]),
        "start_date": "2026-01-01",
        "payment_trigger": "ON_SALE",
        "currency_code": "USD",
        **overrides,
    }


def _line(world: dict[str, Any], qty: int = 5) -> dict[str, Any]:
    return {
        "item_id": str(world["item_id"]),
        "location_id": str(world["location_id"]),
        "qty": qty,
        "uom_id": None,
        "lot_id": None,
        "serial_ids": [],
        "unit_cost": "5",
    }


def _headers(world: dict[str, Any], key: str | None = None, *, omit: bool = False) -> dict[str, str]:
    headers = dict(world["headers"])
    if key is not None:
        headers["Idempotency-Key"] = key
    if omit:
        headers["X-Test-Omit-Idempotency-Key"] = "1"
    return headers


async def _agreement_with_item(client: Any, world: dict[str, Any]) -> dict[str, Any]:
    agreement = await client.post(
        "/api/v1/consignment-agreements",
        json=_agreement_body(world),
        headers=_headers(world, uuid4().hex),
    )
    assert agreement.status_code == 201, agreement.text
    agreement_id = agreement.json()["id"]
    covered = await client.post(
        f"/api/v1/consignment-agreements/{agreement_id}/items",
        json={
            "item_id": str(world["item_id"]),
            "location_id": str(world["location_id"]),
            "consigned_status_id": str(world["consigned_status_id"]),
            "owned_status_id": str(world["owned_status_id"]),
            "unit_cost": "5",
            "min_qty": 0,
            "max_qty": 100,
        },
        headers=_headers(world, uuid4().hex),
    )
    assert covered.status_code == 201, covered.text
    activated = await client.post(
        f"/api/v1/consignment-agreements/{agreement_id}/activate",
        json={},
        headers=_headers(world, uuid4().hex),
    )
    assert activated.status_code == 200, activated.text
    return activated.json()


async def _count(db_session: Any, tenant_id: Any, sql: str, **params: Any) -> int:
    return int((await db_session.execute(text(sql), {"t": tenant_id, **params})).scalar_one())


async def test_agreement_create_replays_same_key_and_body(client: Any, world: Any, db_session: Any) -> None:
    key = uuid4().hex
    body = _agreement_body(world)
    headers = _headers(world, key)

    first = await client.post("/api/v1/consignment-agreements", json=body, headers=headers)
    assert first.status_code == 201, first.text
    replay = await client.post("/api/v1/consignment-agreements", json=body, headers=headers)
    assert replay.status_code == 201, replay.text
    assert replay.json() == first.json()
    assert (
        await _count(
            db_session,
            world["tenant_id"],
            "SELECT count(*) FROM consigned.consignment_agreement WHERE tenant_id = :t",
        )
        == 1
    )


async def test_agreement_create_rejects_reused_key_with_changed_body(
    client: Any, world: Any, db_session: Any
) -> None:
    key = uuid4().hex
    headers = _headers(world, key)
    first = await client.post(
        "/api/v1/consignment-agreements", json=_agreement_body(world), headers=headers
    )
    assert first.status_code == 201, first.text
    conflict = await client.post(
        "/api/v1/consignment-agreements",
        json=_agreement_body(world, payment_trigger="ON_CONSUMPTION"),
        headers=headers,
    )
    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["code"] == "IDEMPOTENCY_KEY_REUSED"
    assert (
        await _count(
            db_session,
            world["tenant_id"],
            "SELECT count(*) FROM consigned.consignment_agreement WHERE tenant_id = :t",
        )
        == 1
    )


async def test_agreement_create_requires_idempotency_key(client: Any, world: Any, db_session: Any) -> None:
    response = await client.post(
        "/api/v1/consignment-agreements",
        json=_agreement_body(world),
        headers=_headers(world, omit=True),
    )
    assert response.status_code == 400, response.text
    assert response.json()["code"] == "IDEMPOTENCY_KEY_REQUIRED"
    assert (
        await _count(
            db_session,
            world["tenant_id"],
            "SELECT count(*) FROM consigned.consignment_agreement WHERE tenant_id = :t",
        )
        == 0
    )


async def test_transfer_post_replays_same_key_and_rejects_changed_body(
    client: Any, world: Any, db_session: Any
) -> None:
    agreement = await _agreement_with_item(client, world)
    created = await client.post(
        "/api/v1/consignment-transfers",
        json={
            "transfer_type": "RECEIPT_TO_CONSIGNED",
            "consignment_agreement_id": agreement["id"],
            "transaction_date": "2026-10-23",
            "lines": [_line(world, 5)],
        },
        headers=_headers(world, uuid4().hex),
    )
    assert created.status_code == 201, created.text
    transfer_id = created.json()["id"]
    post_key = uuid4().hex
    post_headers = _headers(world, post_key)

    posted = await client.post(
        f"/api/v1/consignment-transfers/{transfer_id}/post", json={}, headers=post_headers
    )
    assert posted.status_code == 200, posted.text
    assert posted.json()["status"] == "POSTED"
    replay = await client.post(
        f"/api/v1/consignment-transfers/{transfer_id}/post", json={}, headers=post_headers
    )
    assert replay.status_code == 200, replay.text
    assert replay.json() == posted.json()
    tx_sql = (
        "SELECT count(*) FROM inventory_ledger.inventory_transaction "
        "WHERE tenant_id = :t AND source_doc_type = 'CONSIGNMENT_TRANSFER' AND source_doc_id = :doc"
    )
    assert await _count(db_session, world["tenant_id"], tx_sql, doc=transfer_id) == 1

    conflict = await client.post(
        f"/api/v1/consignment-transfers/{transfer_id}/post",
        json={"external_ref": "REPLAY-CONFLICT"},
        headers=post_headers,
    )
    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["code"] == "IDEMPOTENCY_KEY_REUSED"
    assert await _count(db_session, world["tenant_id"], tx_sql, doc=transfer_id) == 1

    balances = await client.get(
        "/api/v1/consigned/balances",
        params={"item_id": str(world["item_id"])},
        headers=dict(world["headers"]),
    )
    assert balances.status_code == 200, balances.text
    consigned_qty = sum(float(row["qty_on_hand"]) for row in balances.json()["consigned"])
    assert consigned_qty == 5.0


async def test_transfer_post_requires_idempotency_key(client: Any, world: Any, db_session: Any) -> None:
    agreement = await _agreement_with_item(client, world)
    created = await client.post(
        "/api/v1/consignment-transfers",
        json={
            "transfer_type": "RECEIPT_TO_CONSIGNED",
            "consignment_agreement_id": agreement["id"],
            "transaction_date": "2026-10-23",
            "lines": [_line(world, 5)],
        },
        headers=_headers(world, uuid4().hex),
    )
    assert created.status_code == 201, created.text
    transfer_id = created.json()["id"]
    response = await client.post(
        f"/api/v1/consignment-transfers/{transfer_id}/post",
        json={},
        headers=_headers(world, omit=True),
    )
    assert response.status_code == 400, response.text
    assert response.json()["code"] == "IDEMPOTENCY_KEY_REQUIRED"
    status = (
        await db_session.execute(
            text(
                "SELECT status FROM consigned.consignment_ownership_transfer "
                "WHERE tenant_id = :t AND id = :id"
            ),
            {"t": world["tenant_id"], "id": transfer_id},
        )
    ).scalar_one()
    assert status == "DRAFT"
    assert (
        await _count(
            db_session,
            world["tenant_id"],
            "SELECT count(*) FROM inventory_ledger.inventory_transaction "
            "WHERE tenant_id = :t AND source_doc_type = 'CONSIGNMENT_TRANSFER' AND source_doc_id = :doc",
            doc=transfer_id,
        )
        == 0
    )
