"""D-08: one 7-value costing-method vocabulary on item master (incl. LOT / Lot Numbered).

* Average is the default for a stockable item with no inventory settings.
* All seven NetSuite methods are accepted (AVERAGE/FIFO/GROUP_AVERAGE/LIFO/LOT/SPECIFIC/STANDARD).
* An invalid method is rejected by the domain validation and is never persisted.
* ``costing_method`` is immutable after the item is saved (service guard + D-22 DB trigger).
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import text

from app.modules.costing.methods import COSTING_METHOD_BY_LABEL, COSTING_METHODS, CostingMethod

pytestmark = pytest.mark.integration


def _payload(**overrides):
    payload = {
        "item_number": f"CM-{uuid.uuid4().hex[:10].upper()}",
        "display_name": "Costing Method Item",
        "item_type_code": "INVENTORY",
        "inventory": {"costing_method": "AVERAGE"},
    }
    payload.update(overrides)
    return payload


def _headers(ctx, key):
    return ctx["headers"] | {"Idempotency-Key": key}


async def _create(client, ctx, **overrides):
    payload = _payload(**overrides)
    return await client.post("/api/v1/items", json=payload, headers=_headers(ctx, payload["item_number"]))


async def test_enum_has_seven_values_including_lot_numbered() -> None:
    assert len(COSTING_METHODS) == 7
    assert set(COSTING_METHODS) == {
        "AVERAGE", "FIFO", "GROUP_AVERAGE", "LIFO", "LOT", "SPECIFIC", "STANDARD",
    }
    assert CostingMethod.LOT.label == "Lot Numbered"
    assert COSTING_METHOD_BY_LABEL["Lot Numbered"] == "LOT"
    assert COSTING_METHOD_BY_LABEL["Group Average"] == "GROUP_AVERAGE"


async def test_average_is_the_default_for_stockable_item(item_client, tenant_ctx, db_session) -> None:
    payload = _payload(inventory=None)
    response = await item_client.post("/api/v1/items", json=payload, headers=_headers(tenant_ctx, payload["item_number"]))
    assert response.status_code == 201, response.text
    item_id = response.json()["id"]
    inventory = await item_client.get(f"/api/v1/items/{item_id}/inventory", headers=tenant_ctx["headers"])
    assert inventory.status_code == 200, inventory.text
    assert inventory.json()["costing_method"] == "AVERAGE"
    stored = (
        await db_session.execute(
            text("SELECT costing_method FROM item_master.item_inventory WHERE tenant_id = :t AND item_id = :i"),
            {"t": tenant_ctx["tenant_id"], "i": uuid.UUID(item_id)},
        )
    ).scalar_one()
    assert stored == "AVERAGE"


async def test_all_seven_methods_are_accepted(item_client, tenant_ctx, db_session) -> None:
    for method in COSTING_METHODS:
        response = await _create(item_client, tenant_ctx, inventory={"costing_method": method})
        assert response.status_code == 201, (method, response.text)
        assert response.json()["inventory"]["costing_method"] == method
        stored = (
            await db_session.execute(
                text("SELECT costing_method FROM item_master.item_inventory WHERE tenant_id = :t AND item_id = :i"),
                {"t": tenant_ctx["tenant_id"], "i": uuid.UUID(response.json()["id"])},
            )
        ).scalar_one()
        assert stored == method


async def test_lot_method_is_lowercase_normalised_and_persisted(item_client, tenant_ctx, db_session) -> None:
    payload = _payload(inventory={"costing_method": "lot"})
    response = await item_client.post("/api/v1/items", json=payload, headers=_headers(tenant_ctx, payload["item_number"]))
    assert response.status_code == 201, response.text
    assert response.json()["inventory"]["costing_method"] == "LOT"
    stored = (
        await db_session.execute(
            text("SELECT costing_method FROM item_master.item_inventory WHERE tenant_id = :t AND item_id = :i"),
            {"t": tenant_ctx["tenant_id"], "i": uuid.UUID(response.json()["id"])},
        )
    ).scalar_one()
    assert stored == "LOT"


async def test_invalid_costing_method_is_rejected_at_create(item_client, tenant_ctx, db_session) -> None:
    payload = _payload(inventory={"costing_method": "WEIGHTED_MOVING_AVERAGE"})
    response = await item_client.post("/api/v1/items", json=payload, headers=_headers(tenant_ctx, payload["item_number"]))
    assert response.status_code in {400, 409, 422}, response.text
    assert response.json()["code"] == "COSTING_METHOD_INVALID"
    count = (
        await db_session.execute(
            text("SELECT count(*) FROM item_master.item WHERE tenant_id = :t AND item_number = :n"),
            {"t": tenant_ctx["tenant_id"], "n": payload["item_number"]},
        )
    ).scalar_one()
    assert int(count) == 0, "invalid method must not persist an item"


async def test_invalid_costing_method_is_rejected_at_update(item_client, tenant_ctx) -> None:
    created = await _create(item_client, tenant_ctx)
    assert created.status_code == 201, created.text
    item_id = created.json()["id"]
    bad = await item_client.put(
        f"/api/v1/items/{item_id}/inventory",
        json={"costing_method": "BOGUS"},
        headers=tenant_ctx["headers"] | {"Idempotency-Key": f"bad-{uuid.uuid4().hex}"},
    )
    assert bad.status_code in {400, 409, 422}, bad.text
    inventory = await item_client.get(f"/api/v1/items/{item_id}/inventory", headers=tenant_ctx["headers"])
    assert inventory.json()["costing_method"] == "AVERAGE"


async def test_costing_method_is_immutable_after_save(item_client, tenant_ctx, db_session) -> None:
    created = await _create(item_client, tenant_ctx, inventory={"costing_method": "AVERAGE"})
    assert created.status_code == 201, created.text
    item_id = created.json()["id"]

    changed = await item_client.put(
        f"/api/v1/items/{item_id}/inventory",
        json={"costing_method": "FIFO"},
        headers=tenant_ctx["headers"] | {"Idempotency-Key": f"immut-{uuid.uuid4().hex}"},
    )
    assert changed.status_code in {400, 409}, changed.text
    assert changed.json()["code"] == "IMMUTABLE_FIELD"
    inventory = await item_client.get(f"/api/v1/items/{item_id}/inventory", headers=tenant_ctx["headers"])
    assert inventory.json()["costing_method"] == "AVERAGE"

    # The DB trigger independently prevents mutation even if the service guard were bypassed.
    with pytest.raises(Exception) as excinfo:
        await db_session.execute(
            text("UPDATE item_master.item_inventory SET costing_method = 'LIFO' WHERE tenant_id = :t AND item_id = :i"),
            {"t": tenant_ctx["tenant_id"], "i": uuid.UUID(item_id)},
        )
        await db_session.flush()
    assert "immutable" in str(excinfo.value).lower()
    await db_session.rollback()
    # Re-seed nothing: the rollback discards the fixture state for this test only.
