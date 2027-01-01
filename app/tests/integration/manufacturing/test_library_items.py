"""Category changes, incomplete records and freeform attributes in an installed library."""

import uuid
from typing import Any

import pytest

from app.modules.item_master.service import ItemMasterService
from app.modules.manufacturing import tables as mfg

pytestmark = pytest.mark.integration


@pytest.fixture
async def memory(db_session: Any, world: dict[str, Any]) -> ItemMasterService:
    tenant = world["tenant_id"]
    items = ItemMasterService(db_session, tenant)
    category = await items.create_category({"code": "MEMORY"})
    category_id = uuid.UUID(category["id"])
    await items.patch_item(world["component_item_id"], {"item_category_id": category_id})
    library = uuid.uuid4()
    await db_session.execute(
        mfg.attribute_library.insert().values(id=library, tenant_id=tenant, code="computing", revision=1, manifest={})
    )
    for code, kind, types in [
        ("ecc", "BOOL", ["INVENTORY"]),
        ("capacity_gb", "NUMERIC", []),
        ("assembled", "BOOL", ["ASSEMBLY"]),
        ("legacy", "TEXT", []),
    ]:
        field = uuid.uuid4()
        await db_session.execute(
            mfg.compat_attribute_def.insert().values(
                id=field, tenant_id=tenant, code=code, name=code, data_type=kind, applicable_item_types=types
            )
        )
        if code != "legacy":
            await db_session.execute(
                mfg.attribute_binding.insert().values(
                    id=uuid.uuid4(),
                    tenant_id=tenant,
                    category_id=category_id,
                    attribute_def_id=field,
                    library_id=library,
                    group_code="memory",
                    label=code,
                    is_required=kind == "BOOL",
                )
            )
    return items


async def test_library_values_check_partial_updates_before_writing(
    client: Any, world: dict[str, Any], memory: Any
) -> None:
    url = f"/api/v1/items/{world['component_item_id']}/compat-attributes"

    async def put(**attributes: Any) -> int:
        values = [{"code": key, "value": value} for key, value in attributes.items()]
        return (await client.put(url, headers=world["headers"], json={"values": values})).status_code

    # Existing standalone attributes stay writable even on incomplete library records.
    assert await put(legacy="untouched") == 200
    assert await put(ecc="false") == 422
    assert await put(ecc=False, capacity_gb="1.00000000000000000000000000001") == 422
    assert await put(ecc=False, unknown_attribute=123) == 404
    assert await put(legacy="changed", ecc=False, assembled=True) == 422
    before = await client.get(url, headers=world["headers"])
    assert before.json()["attributes"] == {"legacy": "untouched"}

    assert await put(ecc=False) == 200
    assert await put(capacity_gb="16") == 200
    assert await put(capacity_gb="NaN") == 422
    attrs = (await client.get(url, headers=world["headers"])).json()["attributes"]
    assert attrs["ecc"] is False
    assert float(attrs["capacity_gb"]) == 16


async def test_recategorization_preserves_values_but_retires_them_from_evaluation(
    client: Any, world: dict[str, Any], memory: ItemMasterService
) -> None:
    item = str(world["component_item_id"])
    url = f"/api/v1/items/{item}/compat-attributes"
    headers = world["headers"]
    configs = "/api/v1/manufacturing/configurations"
    body = {"assembly_item_id": str(world["assembly_item_id"]), "components": [{"item_id": item, "qty": 1}]}
    blocked = await client.post(f"{configs}/validate", headers=headers, json=body)
    assert blocked.status_code == 409
    assert blocked.json()["code"] == "COMPATIBILITY_VIOLATION"

    async def snapshot() -> dict[str, Any]:
        checked = await client.post(f"{configs}/validate", headers=headers, json=body)
        assert checked.status_code == 200, checked.text
        record = await client.get(f"{configs}/{checked.json()['configuration_id']}", headers=headers)
        return record.json()["configuration"]["attributes_snapshot"][item]

    values = [{"code": "ecc", "value": True}, {"code": "legacy", "value": "same"}]
    assert (await client.put(url, headers=headers, json={"values": values})).status_code == 200
    assert await snapshot() == {"ecc": True, "legacy": "same"}
    await memory.patch_item(item, {"item_category_id": None})
    assert (await client.put(url, headers=headers, json={"values": values})).status_code == 422
    saved = await client.get(url, headers=headers)
    assert saved.json()["attributes"] == {"ecc": True, "legacy": "same"}
    assert await snapshot() == {"legacy": "same"}


async def test_managed_definition_changes_require_an_upgrade(client: Any, world: dict[str, Any], memory: Any) -> None:
    definitions = {d["code"]: d for d in await world["service"].list_attribute_defs()}
    url = "/api/v1/manufacturing/compat/attributes"
    headers = world["headers"]
    blocked = await client.patch(f"{url}/{definitions['ecc']['id']}", headers=headers, json={"is_active": False})
    assert blocked.status_code == 409
    duplicate = await client.post(url, headers=headers, json={"code": "ecc", "name": "ECC", "data_type": "TEXT"})
    assert duplicate.status_code == 409
    edited = await client.patch(f"{url}/{definitions['legacy']['id']}", headers=headers, json={"name": "Legacy"})
    assert edited.status_code == 200
