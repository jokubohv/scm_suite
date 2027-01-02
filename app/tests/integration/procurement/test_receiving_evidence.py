"""Acceptance against the frozen purchase decision, including the real quality and stock boundaries."""

from uuid import UUID, uuid4

import pytest
from sqlalchemy import insert, text

from app.api.deps import token_service
from app.api.routers.quality import router as quality_router
from app.core.models.platform import feature_flag, number_sequence
from app.modules.item_master.service import ItemMasterService
from app.modules.manufacturing.service import ManufacturingService
from app.modules.procurement.testing import seed_procurement_world
from app.modules.traceability_numbered.service import NumberedService
from app.tests.integration.procurement.test_p2p_flow import _create_po, _receipt, _submit_and_approve
from app.tests.integration.quality.conftest import ALL_SCOPES, create_active_spec, create_plan, idem

pytestmark = pytest.mark.integration


async def test_ordinary_receipt_needs_no_checks(client, world):
    po = await _create_po(client, world)
    receipt = await _receipt(client, world, await _submit_and_approve(client, world, po["id"]), 1)
    state = await client.get(f"/api/v1/item-receipts/{receipt['id']}/checks", headers=world["headers"])
    assert state.status_code == 200, state.text
    assert state.json()["checks"] == []


async def _enable(db, client, world, *flags):
    for key in flags:
        await db.execute(
            insert(feature_flag).values(
                id=uuid4(),
                tenant_id=world["tenant_id"],
                flag_key=key,
                is_enabled=True,
                source="TEST",
            )
        )
    token, _ = token_service().issue_access_token(
        identity_id=str(world["identity_id"]),
        app_user_id=str(world["app_user_id"]),
        tenant_id=str(world["tenant_id"]),
        token_version=0,
        scopes=world["scopes"] | ALL_SCOPES | {"procurement.receiving.manage", "manufacturing.compat.manage"},
    )
    world["headers"] = {"Authorization": f"Bearer {token}"}
    client.headers.update(world["headers"])


async def _complete(client, inspection, spec, count):
    url = f"/api/v1/quality/inspections/{inspection}"
    rows = [
        {"quality_spec_line_id": line["id"], "sequence": line["sequence"], **value}
        for line, value in zip(
            spec["lines"],
            [
                {"measured_value_number": "10"},
                {"measured_value_text": "PASS"},
                {"measured_value_text": "checked"},
            ],
            strict=True,
        )
    ]
    results = await client.post(url + "/results", json={"results": rows[:count]}, headers=idem())
    assert results.status_code == 200, results.text
    result = await client.post(url + "/complete", json={}, headers=idem())
    assert result.status_code == 200, result.text
    assert result.json()["inspection"]["status"] == "PASSED"


async def test_pending_inspection_certificate_and_correction(client, procurement_app, world, db_session):
    from app.tests.integration.procurement.test_receiving_requirements import approved, publish

    procurement_app.include_router(quality_router)
    limited = world["headers"]
    await _enable(db_session, client, world, "quality.management.enabled")
    await db_session.execute(
        insert(number_sequence).values(
            id=uuid4(),
            tenant_id=world["tenant_id"],
            doc_type="INSP",
            scope_key="TENANT",
            prefix="INSP-",
            padding=6,
            next_value=1,
            reset_policy="NEVER",
            gap_policy="NON_GAPLESS",
        )
    )
    spec = await create_active_spec(client, world["item_id"])
    plan = await create_plan(client, spec["id"], world["item_id"])
    await publish(
        client,
        world,
        {
            "checks": [{"key": "weight", "unit": "kg", "minimum": "10", "maximum": "12"}],
            "certificates": ["COC"],
            "inspection_plan_id": plan["id"],
        },
    )
    order = await approved(client, world)
    receipt = await _receipt(client, world, order, 1, post=False)
    url = f"/api/v1/item-receipts/{receipt['id']}"
    state = (await client.get(url + "/checks")).json()
    inspection = next(c for c in state["checks"] if c["kind"] == "INSPECTION")
    assert inspection["status"] == "PENDING"
    trigger = await client.post(
        "/api/v1/quality/inspection-triggers",
        headers=idem(),
        json={
            "code": "RCV",
            "name": "Incoming",
            "trigger_event": "ITEM_RECEIPT",
            "inspection_plan_id": plan["id"],
            "condition": {"frequency": 1},
        },
    )
    assert trigger.status_code == 201, trigger.text
    event = await client.post(
        f"/api/v1/quality/inspection-triggers/{trigger.json()['trigger']['id']}/evaluate",
        headers=idem(),
        json={
            "source_entity_type": "ITEM_RECEIPT",
            "source_entity_id": receipt["id"],
            "item_id": str(world["item_id"]),
            "location_id": str(world["location_id"]),
        },
    )
    assert event.json()["created"] is False and event.json()["inspection"]["id"] == inspection["inspection_id"], (
        event.text
    )
    await _complete(client, inspection["inspection_id"], spec, 1)
    body = {
        "line_id": receipt["lines"][0]["id"],
        "version": state["version"],
        "observations": [{"key": "weight", "unit": "kg", "value": "9.9999"}],
    }
    saved = await client.post(url + "/checks", json=body, headers=idem())
    assert saved.status_code == 200, saved.text
    assert [c["status"] for c in saved.json()["checks"] if c["kind"] != "CERTIFICATE"] == ["FAILED", "FAILED"]
    stale = await client.post(url + "/checks", json=body, headers=idem())
    assert stale.status_code == 412, stale.text
    body["version"] = saved.json()["version"]
    body["observations"][0]["value"] = "10.00"
    corrected = await client.post(url + "/checks", json={**body, "reinspect": True}, headers=idem())
    assert corrected.status_code == 200, corrected.text
    second = next(c for c in corrected.json()["checks"] if c["kind"] == "INSPECTION")
    assert second["inspection_id"] != inspection["inspection_id"]
    await _complete(client, second["inspection_id"], spec, 3)
    blocked = await client.post(url + "/post", json={}, headers=idem())
    assert blocked.json()["code"] == "RECEIPT_CHECKS_PENDING", blocked.text
    cert = {"key": "COC", "issuer": "Supplier", "reference": "COC-19", "sha256": "a" * 64, "valid_until": "2099-01-01"}
    evidence = {"line_id": body["line_id"], "version": corrected.json()["version"], "certificates": [cert]}
    headers = idem()
    denied = await client.post(url + "/checks", json=evidence, headers={**limited, **headers})
    assert denied.status_code == 403, denied.text
    passed = await client.post(url + "/checks", json=evidence, headers=headers)
    assert passed.status_code == 200, passed.text
    assert passed.json()["accepted"]
    replay = await client.post(url + "/checks", json=evidence, headers=headers)
    assert replay.json() == passed.json()
    lost_access = await client.post(url + "/checks", json=evidence, headers={**limited, **headers})
    assert lost_access.status_code == 403, lost_access.text
    posted = await client.post(url + "/post", json={}, headers=idem())
    assert posted.status_code == 200, posted.text

    # A second delivery receives its own quality work. Voiding it closes only that pending inspection.
    pending = await _receipt(client, world, order, 1, post=False)
    next_url = f"/api/v1/item-receipts/{pending['id']}"
    checklist = (await client.get(next_url + "/checks")).json()
    pending_id = next(c["inspection_id"] for c in checklist["checks"] if c["kind"] == "INSPECTION")
    voided = await client.post(next_url + "/void", json={"reason": "wrong delivery"}, headers=idem())
    assert voided.status_code == 200, voided.text
    cancelled = await client.get(f"/api/v1/quality/inspections/{pending_id}")
    assert cancelled.json()["inspection"]["status"] == "CANCELLED", cancelled.text


async def test_installed_positions_are_evidence_only(client, world, db_session):
    from app.tests.integration.procurement.test_receiving_requirements import approved, publish

    await _enable(db_session, client, world, "manufacturing.enabled", "inventory.numbered.enabled")
    tenant = world["tenant_id"]
    part = str(world["item_id"])
    master = ItemMasterService(db_session, tenant)
    parent = await master.create_item(
        {
            "item_number": "CHASSIS",
            "display_name": "Server",
            "item_type_code": "ASSEMBLY",
            "inventory": {"assembly_tracking_mode": "SERIAL"},
            "purchasing": {"purchase_price": "5"},
        }
    )
    world["item_id"] = UUID(parent["id"])
    manufacturing = ManufacturingService(db_session, tenant, actor_id=world["app_user_id"])
    assembly = await manufacturing.create_assembly_item({"item_id": parent["id"]})
    bom = await manufacturing.create_bom({"assembly_item_id": assembly["id"], "bom_code": "CPU", "name": "CPU"})
    await manufacturing.activate_bom(bom["id"])
    rev = await manufacturing.create_bom_revision(bom["id"], {"revision_code": "R1", "effective_from": "2020-01-01"})
    unit = next(u for u in await master.list_uoms() if u["code"] == "EA")
    await manufacturing.add_bom_component(
        rev["id"],
        {
            "line_number": 1,
            "component_item_id": part,
            "qty_per": 1,
            "uom_id": unit["id"],
        },
    )
    await manufacturing.activate_bom_revision(rev["id"])
    rules = await manufacturing.create_rule_set(
        {
            "code": "SERVER",
            "scope_type": "ASSEMBLY",
            "scope_ref_id": assembly["id"],
            "name": "Allowed equipment",
            "enforcement_mode": "HARD",
            "effective_from": "2020-01-01",
        }
    )
    await manufacturing.add_rule(
        rules["id"],
        {
            "code": "CPU",
            "rule_type": "SUBSET_OF",
            "subject_type": "ITEM_SET",
            "constraint_expr": {"items": [part]},
            "effective_from": "2020-01-01",
        },
    )
    await manufacturing.activate_rule_set(rules["id"])
    await publish(
        client,
        world,
        {
            "bom_revision_id": rev["id"],
            "components": [
                {"slot": "CPU", "item_id": part, "require_serial": True},
            ],
        },
    )
    po = await approved(client, world)
    await manufacturing.retire_rule_set(rules["id"])
    numbered = NumberedService(db_session)
    serials = [
        await numbered.register_serial(tenant_id=tenant, item_id=parent["id"], serial_number=f"S{i}") for i in (1, 2)
    ]
    response = await client.post(
        "/api/v1/item-receipts",
        headers=idem(),
        json={
            "purchase_order_id": po["id"],
            "vendor_id": str(world["vendor_id"]),
            "location_id": str(world["location_id"]),
            "lines": [
                {
                    "purchase_order_line_id": po["lines"][0]["id"],
                    "item_id": parent["id"],
                    "unit_cost": po["lines"][0]["unit_price"],
                    "location_id": str(world["location_id"]),
                    "inventory_status_id": str(world["status_id"]),
                    "qty_received": 2,
                    "details": [
                        {"serial_id": s["id"], "qty_received": 1, "inventory_status_id": str(world["status_id"])}
                        for s in serials
                    ],
                }
            ],
        },
    )
    assert response.status_code == 201, response.text
    receipt = response.json()
    url = f"/api/v1/item-receipts/{receipt['id']}"
    line = receipt["lines"][0]
    first, second = line["details"]

    async def capture(detail, item, serial):
        return await client.post(
            url + "/checks",
            headers=idem(),
            json={
                "version": (await client.get(url + "/checks")).json()["version"],
                "line_id": line["id"],
                "detail_id": detail["id"],
                "installed": [{"slot": "CPU", "item_id": item, "serial": serial}],
            },
        )

    foreign = await seed_procurement_world(db_session, code_prefix="OTHER")
    rejected = await capture(first, str(foreign["item_id"]), "FOREIGN")
    assert rejected.status_code == 422, rejected.text
    wrong = await master.create_item({"item_number": "OTHER", "display_name": "Other", "item_type_code": "INVENTORY"})
    mismatch = await capture(first, wrong["id"], "WRONG")
    assert mismatch.status_code == 200 and not mismatch.json()["accepted"], mismatch.text
    assert any(c["kind"] == "COMPATIBILITY" and c["status"] == "FAILED" for c in mismatch.json()["checks"])
    assert (await capture(first, part, "CPU-1")).status_code == 200
    duplicate = await capture(second, part, "CPU-1")
    assert duplicate.status_code == 409, duplicate.text
    ready = await capture(second, part, "CPU-2")
    assert ready.status_code == 200 and ready.json()["accepted"], ready.text
    posted = await client.post(url + "/post", json={}, headers=idem())
    assert posted.status_code == 200, posted.text
    stock = (
        await db_session.execute(
            text(
                "SELECT item_id, sum(qty_on_hand) FROM inventory_ledger.inventory_balance WHERE tenant_id=:t GROUP BY item_id"
            ),
            {"t": tenant},
        )
    ).all()
    assert dict(stock) == {world["item_id"]: 2}
    reversed_ = await client.post(url + "/reverse", json={"reason": "recount"}, headers=idem())
    assert reversed_.status_code == 200, reversed_.text
    assert (
        await db_session.scalar(
            text("SELECT count(*) FROM procurement.receipt_check WHERE tenant_id=:t AND ended_at IS NULL"),
            {"t": tenant},
        )
    ) == 0
