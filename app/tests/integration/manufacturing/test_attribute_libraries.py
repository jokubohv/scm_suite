"""Library lifecycle through the mounted HTTP API with real tenant and item rows."""

from copy import deepcopy

import pytest

from app.api.deps import token_service
from app.modules.item_master.service import ItemMasterService
from app.tests.integration.manufacturing.conftest import seed_manufacturing_world
from app.tests.integration.manufacturing.test_compat_paths import _bom_with_two, _wo_payload

pytestmark = pytest.mark.integration
BASE = "/api/v1/manufacturing/attribute-libraries"


async def request(client, world, path="", data=None, status=200, **kwargs):
    response = await client.request(
        "POST" if data is not None else "GET", BASE + path, headers=world["headers"], json=data, **kwargs
    )
    assert response.status_code == status, response.text
    return response.json()


def cpu(category):
    return {
        "code": "computing",
        "selections": [
            {
                "group_code": "cpu",
                "category_id": category,
                "overrides": {"server_socket": {"label": "Socket family", "is_required": True}},
            }
        ],
    }


async def install(client, world, data):
    preview = await request(client, world, "/preview", data)
    return await request(client, world, "/apply", {**data, "preview_token": preview["preview_token"]})


async def test_category_inheritance_save_use_and_reassignment(client, world, db_session):
    catalog = ItemMasterService(db_session, world["tenant_id"])
    parent = await catalog.create_category({"code": "PROCESSORS"})
    child = await catalog.create_category({"code": "SERVER_CPU", "parent_id": parent["id"]})
    item = str(world["component_item_id"])
    await catalog.patch_item(item, {"item_category_id": child["id"]})
    await _bom_with_two(client, world, code="LIBRARY-CPU")
    templates = await request(client, world)
    assert {s["code"] for s in templates["templates"]} == {
        "computing",
        "pharmacy",
        "medical",
        "industrial",
        "additive",
        "agriculture",
    }
    spec = cpu(parent["id"])
    preview = await request(client, world, "/preview", spec)
    assert preview["affected_items"] == 1 and "server_socket" in preview["create"]
    assert (await request(client, world))["installed"] == []
    assert not await world["service"].list_attribute_defs()
    command = {**spec, "preview_token": preview["preview_token"]}
    assert (await request(client, world, "/apply", command))["revision"] == 1
    await request(client, world, "/apply", command, status=412)
    schema = await request(client, world, "/effective", params={"item_id": item})
    assert schema["missing"] == ["server_socket"]
    fields = {f["code"]: f for f in schema["fields"]}
    assert fields["server_socket"]["label"] == "Socket family"
    assert fields["server_socket"]["sources"][0]["inherited"]
    assert "server_dimm_slots" not in fields
    wo = await client.post("/api/v1/work-orders", json=_wo_payload(world), headers=world["headers"])
    assert wo.status_code == 409 and wo.json()["code"] == "COMPATIBILITY_VIOLATION", wo.text
    route = f"/api/v1/items/{item}/compat-attributes"

    async def save(values):
        return await client.put(
            route,
            headers=world["headers"],
            json={"values": [{"attribute_code": k, "value": v} for k, v in values.items()]},
        )

    assert (await save({"server_cores": 4})).status_code == 422
    assert (await save({"server_socket": "SP5", "server_cores": 0})).status_code == 422
    assert (await request(client, world, "/effective", params={"item_id": item}))["missing"] == ["server_socket"]
    assert (await save({"server_socket": "SP5", "server_cores": 64})).status_code == 200
    assert (await save({"server_cores": 96})).status_code == 200
    ok = await client.post("/api/v1/work-orders", json=_wo_payload(world), headers=world["headers"])
    assert ok.status_code == 201, ok.text
    await catalog.patch_item(item, {"item_category_id": None})
    assert not (await request(client, world, "/effective", params={"item_id": item}))["fields"]
    assert (await save({"server_socket": "AM5"})).status_code == 422


async def test_private_upgrade_combines_without_losing_local_settings(client, world, db_session):
    catalog = ItemMasterService(db_session, world["tenant_id"])
    category = (await catalog.create_category({"code": "HARDWARE"}))["id"]
    await install(client, world, cpu(category))
    spec = {
        "code": "shop",
        "custom": {
            "name": "Shop",
            "version": 1,
            "groups": [
                {
                    "code": "hardware",
                    "name": "Hardware",
                    "fields": [
                        {"code": "finish", "name": "Finish", "data_type": "SELECT", "choices": ["Black", "Silver"]}
                    ],
                }
            ],
        },
        "selections": [
            {
                "group_code": "hardware",
                "category_id": category,
                "overrides": {"finish": {"label": "Finish color", "is_required": True}},
            }
        ],
    }
    await install(client, world, spec)
    item = str(world["component_item_id"])
    await catalog.patch_item(item, {"item_category_id": category})

    async def finish(color):
        return await client.put(
            f"/api/v1/items/{item}/compat-attributes",
            headers=world["headers"],
            json={
                "values": [
                    {"attribute_code": "server_socket", "value": "SP5"},
                    {"attribute_code": "finish", "value": color},
                ]
            },
        )

    assert (await finish("Purple")).status_code == 422
    assert (await finish("Black")).status_code == 200
    update = deepcopy(spec)
    update["custom"]["version"] = 2
    update.pop("selections")
    update["custom"]["groups"][0]["fields"].append({"code": "rated", "name": "Rated", "data_type": "BOOL"})
    assert (await install(client, world, update))["revision"] == 2
    current = await request(client, world, "/effective", params={"item_id": item})
    fields = {f["code"]: f for f in current["fields"]}
    assert fields["finish"]["label"] == "Finish color" and fields["finish"]["is_required"]
    assert {"server_socket", "rated"} <= fields.keys() and not current["missing"]
    history = await request(client, world, "/shop/history")
    assert [v["revision"] for v in history["items"]] == [2, 1]
    incompatible = deepcopy(update)
    incompatible["custom"]["version"] = 3
    incompatible["custom"]["groups"][0]["fields"][0]["choices"] = ["Silver"]
    await request(client, world, "/preview", incompatible, status=409)
    assert len((await request(client, world, "/shop/history"))["items"]) == 2


async def test_tenant_conflicts_and_permissions(client, world, db_session):
    token, _ = token_service().issue_access_token(
        identity_id=str(world["identity_id"]),
        app_user_id=str(world["app_user_id"]),
        tenant_id=str(world["tenant_id"]),
        token_version=0,
        scopes={"manufacturing.read"},
    )
    limited = {"headers": {"Authorization": f"Bearer {token}"}}
    await request(client, limited, status=403)
    other = await seed_manufacturing_world(db_session, code_prefix="OTHER")
    foreign = await ItemMasterService(db_session, other["tenant_id"]).create_category({"code": "FOREIGN"})
    await request(client, world, "/preview", cpu(foreign["id"]), status=404)
    own = await ItemMasterService(db_session, world["tenant_id"]).create_category({"code": "OWN"})
    await request(client, limited, "/preview", cpu(own["id"]), status=403)
    await world["service"].create_attribute_def({"code": "server_socket", "name": "Legacy", "data_type": "TEXT"})
    await request(client, world, "/preview", cpu(own["id"]), status=409)
    assert len(await world["service"].list_attribute_defs()) == 1
    assert not (await request(client, world))["installed"]


async def test_exact_numeric_bound_and_replayed_install(client, world, db_session):
    cat = await ItemMasterService(db_session, world["tenant_id"]).create_category({"code": "PRECISION"})
    spec = {
        "code": "metrology",
        "custom": {
            "version": 1,
            "name": "Metrology",
            "groups": [
                {
                    "code": "gauge",
                    "name": "Gauge",
                    "fields": [
                        {
                            "code": "resolution",
                            "name": "Resolution",
                            "data_type": "NUMERIC",
                            "minimum": "1.00000000000000000000000000001",
                        }
                    ],
                }
            ],
        },
        "selections": [{"category_id": cat["id"], "group_code": "gauge"}],
    }
    await request(client, world, "/preview", spec, status=422)
    spec["custom"]["groups"][0]["fields"][0]["minimum"] = "0.000000000001"
    plan = await request(client, world, "/preview", spec)
    command = {**spec, "preview_token": plan["preview_token"]}
    actor = {"headers": {**world["headers"], "Idempotency-Key": "library-install-0001"}}
    first = await request(client, actor, "/apply", command)
    assert await request(client, actor, "/apply", command) == first
    assert len((await request(client, world, "/metrology/history"))["items"]) == 1
