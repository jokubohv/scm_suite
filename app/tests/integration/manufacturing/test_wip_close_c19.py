"""C-19 manufacturing/WIP fixture (M-22): release → issue → complete → close.

Covers:
* T-19 WIP close as a **value-only** ledger posting (qty 0 + residual value) through both
  ``POST /work-orders/{id}/close`` and the generic ``POST /wip-transactions/{id}/post`` path;
* WO component commitments are consumed on issue/backflush and released on close/void with
  ``qty_committed - qty_fulfilled - released_qty == 0`` per component (D-03);
* assembly/WIP events (T-15..T-19) are emitted with the FS-09 contract names/payloads.

These tests run with the recording ``FakePostingPort`` (document/state/event/commitment projection
behaviour). The real-ledger C-19 check lives in ``test_wip_close_real_ledger.py``.
"""

from __future__ import annotations

import json
import uuid
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import text

from app.modules.item_master.service import ItemMasterService
from app.modules.manufacturing.testing import FakePostingPort

pytestmark = pytest.mark.integration


async def _wip_assembly(db_session: Any, service: Any, world: dict[str, Any]) -> dict[str, Any]:
    item = await ItemMasterService(db_session, world["tenant_id"]).create_item(
        {
            "item_number": f"WIP-ASM-{world['tenant_id'].hex[:6]}-{uuid.uuid4().hex[:6]}",
            "display_name": "C-19 WIP Assembly",
            "item_type_code": "INVENTORY",
            "inventory": {"initial_cost": "5"},
        }
    )
    return await service.create_assembly_item({"item_id": item["id"], "assembly_type": "WIP"})


async def _wip_work_order(
    db_session: Any,
    service: Any,
    world: dict[str, Any],
    *,
    qty_ordered: str = "10",
    qty_per: str = "2",
) -> dict[str, Any]:
    wip_assembly = await _wip_assembly(db_session, service, world)
    bom = await service.create_bom(
        {"assembly_item_id": wip_assembly["id"], "bom_code": f"C19-BOM-{wip_assembly['id'][:6]}", "name": "C19 BOM"}
    )
    await service.activate_bom(bom["id"])
    revision = await service.create_bom_revision(bom["id"], {"revision_code": "R1", "effective_from": "2020-01-01"})
    await service.add_bom_component(
        revision["id"],
        {
            "line_number": 1,
            "component_item_id": str(world["component_item_id"]),
            "qty_per": qty_per,
            "uom_id": str(world["uom_id"]),
        },
    )
    await service.activate_bom_revision(revision["id"])
    work_order = await service.create_work_order(
        {
            "assembly_item_id": wip_assembly["id"],
            "qty_ordered": qty_ordered,
            "wo_type": "WIP",
            "start_date": "2026-01-01",
            "end_date": "2026-01-31",
        }
    )
    assert (await service.firm_work_order(work_order["id"]))["status"] == "FIRM_PLANNED"
    return {**work_order, "assembly_item_master_id": wip_assembly["item_id"]}


async def _events(db_session: Any, tenant_id: Any, event_types: list[str] | None = None) -> list[dict[str, Any]]:
    clauses = ["tenant_id = :tenant"]
    params: dict[str, Any] = {"tenant": tenant_id}
    if event_types:
        clauses.append("event_type = ANY(:types)")
        params["types"] = event_types
    rows = await db_session.execute(
        text(
            "SELECT event_type, event_version, aggregate_type, aggregate_id, payload, occurred_at "
            "FROM platform.outbox_event WHERE " + " AND ".join(clauses) + " ORDER BY occurred_at, id"
        ),
        params,
    )
    events = []
    for row in rows.all():
        payload = row.payload if isinstance(row.payload, dict) else json.loads(row.payload)
        events.append(
            {
                "event_type": row.event_type,
                "event_version": row.event_version,
                "aggregate_type": row.aggregate_type,
                "aggregate_id": str(row.aggregate_id),
                "payload": payload,
                "data": payload["data"],
            }
        )
    return events


async def _component_commitments(world: dict[str, Any], work_order_id: Any) -> list[dict[str, Any]]:
    """Commitment rows as seen through the posting port (FakePostingPort here; real ledger elsewhere)."""
    page = await world["posting"].list_commitments(
        source_type="WORK_ORDER", external_ref=str(work_order_id), limit=500
    )
    return list(page["items"])


def _assert_reconciled(commitments: list[dict[str, Any]]) -> None:
    assert commitments, "expected at least one WORK_ORDER commitment"
    for row in commitments:
        outstanding = (
            Decimal(str(row["qty_committed"]))
            - Decimal(str(row["qty_fulfilled"]))
            - Decimal(str(row["released_qty"]))
        )
        assert outstanding == 0, row
        assert str(row["status"]).upper() in {"FULFILLED", "RELEASED"}, row


async def _assert_component_projection_zero(db_session: Any, tenant_id: Any, work_order_id: Any) -> None:
    rows = await db_session.execute(
        text(
            "SELECT woc.qty_committed FROM manufacturing.work_order_component woc "
            "JOIN manufacturing.work_order_line wol ON wol.tenant_id = woc.tenant_id AND wol.id = woc.work_order_line_id "
            "WHERE woc.tenant_id = :tenant AND wol.work_order_id = :wo"
        ),
        {"tenant": tenant_id, "wo": work_order_id},
    )
    values = [Decimal(str(row[0])) for row in rows.all()]
    assert values and all(value == 0 for value in values), values


async def _assert_t19_value_only(world: dict[str, Any], *, residual: str) -> dict[str, Any]:
    posting: FakePostingPort = world["posting"]
    close_calls = [call for call in posting.calls if call["posting_type"] == "T-19"]
    assert close_calls, "expected a T-19 WIP close posting"
    call = close_calls[-1]
    assert len(call["movements"]) == 1
    movement = call["movements"][0]
    assert movement["qty"] == "0"
    assert Decimal(str(movement["value_base"])) == Decimal(residual)
    assert movement["movement_type"] == "COST_ONLY"
    return call


async def test_wip_close_value_only_and_commitments_reconcile(client, world, db_session) -> None:
    headers = world["headers"]
    work_order = await _wip_work_order(db_session, world["service"], world)
    wo_id = work_order["id"]

    released = await client.post(f"/api/v1/work-orders/{wo_id}/release", headers=headers)
    assert released.status_code == 200, released.text
    assert released.json()["work_order"]["components_committed"] == 1
    commitments = await _component_commitments(world, wo_id)
    assert len(commitments) == 1
    assert Decimal(str(commitments[0]["qty_committed"])) == Decimal("20")
    assert commitments[0]["status"] == "ACTIVE"
    assert Decimal(str(released.json()["work_order"]["components"][0]["qty_committed"])) == Decimal("20")

    issued = await client.post(f"/api/v1/work-orders/{wo_id}/issue", json={"value_issued": "100"}, headers=headers)
    assert issued.status_code == 200, issued.text
    assert issued.json()["wip_transaction"]["posting"]["posting_type"] == "T-17"
    assert len(issued.json()["wip_transaction"]["commitments_consumed"]) == 1
    commitments = await _component_commitments(world, wo_id)
    assert commitments[0]["status"] == "FULFILLED"
    assert Decimal(str(commitments[0]["qty_fulfilled"])) == Decimal("20")

    completed = await client.post(
        f"/api/v1/work-orders/{wo_id}/complete",
        json={"qty": "10", "value_completed": "40"},
        headers=headers,
    )
    assert completed.status_code == 200, completed.text
    assert completed.json()["wip_transaction"]["posting"]["posting_type"] == "T-18"
    balance = await client.get(f"/api/v1/work-orders/{wo_id}/wip-balance", headers=headers)
    assert Decimal(balance.json()["wip_value"]) == Decimal("60")

    closed = await client.post(f"/api/v1/work-orders/{wo_id}/close", json={}, headers=headers)
    assert closed.status_code == 200, closed.text
    body = closed.json()["work_order"]
    assert body["status"] == "CLOSED"
    assert Decimal(body["wip_close"]["residual_value"]) == Decimal("60")
    assert body["wip_close"]["status"] == "POSTED"
    assert body["wip_close"]["posted_transaction_id"]

    # T-19 is value-only: qty 0 + residual value 60, COST_ONLY movement class.
    await _assert_t19_value_only(world, residual="60")
    close_txn = await world["service"].get_wip_transaction(body["wip_close"]["wip_transaction_id"])
    assert close_txn["wip_transaction_type"] == "CLOSE"
    assert close_txn["status"] == "POSTED"
    assert close_txn["lines"] == []  # value-only WIP close carries no quantity lines

    # Components: commitment on the full qty was consumed; no residual commitment/commitment leak.
    commitments = await _component_commitments(world, wo_id)
    _assert_reconciled(commitments)
    await _assert_component_projection_zero(db_session, world["tenant_id"], wo_id)
    final_balance = await world["service"].get_wip_balance(wo_id)
    assert Decimal(final_balance["wip_value"]) == 0
    assert final_balance["status"] == "CLOSED"

    events = await _events(db_session, world["tenant_id"])
    by_type: dict[str, list[dict[str, Any]]] = {}
    for event in events:
        by_type.setdefault(event["event_type"], []).append(event)
    for expected in (
        "work_order.released",
        "wip.issued",
        "component.consumed",
        "wip.completed",
        "work_order.built",
        "wip.closed",
        "work_order.closed",
    ):
        assert expected in by_type, (expected, sorted(by_type))
    assert by_type["wip.closed"][-1]["data"]["wip_transaction_id"] == body["wip_close"]["wip_transaction_id"]
    assert Decimal(str(by_type["wip.closed"][-1]["data"]["residual_value"])) == Decimal("60")
    assert by_type["wip.closed"][-1]["data"]["value_only"] is True
    assert by_type["wip.closed"][-1]["data"]["qty_base"] == "0"


async def test_generic_wip_transaction_post_closes_value_only(client, world, db_session) -> None:
    headers = world["headers"]
    work_order = await _wip_work_order(db_session, world["service"], world)
    wo_id = work_order["id"]
    assert (await client.post(f"/api/v1/work-orders/{wo_id}/release", headers=headers)).status_code == 200
    assert (
        await client.post(f"/api/v1/work-orders/{wo_id}/issue", json={"value_issued": "100"}, headers=headers)
    ).status_code == 200
    completed = await client.post(
        f"/api/v1/work-orders/{wo_id}/complete", json={"qty": "10", "value_completed": "75"}, headers=headers
    )
    assert completed.status_code == 200, completed.text
    assert Decimal((await world["service"].get_wip_balance(wo_id))["wip_value"]) == Decimal("25")

    created = await client.post(
        "/api/v1/wip-transactions",
        json={"work_order_id": wo_id, "wip_transaction_type": "CLOSE"},
        headers=headers,
    )
    assert created.status_code == 201, created.text
    txn = created.json()["wip_transaction"]
    assert txn["status"] == "DRAFT"
    assert txn["lines"] == []

    # CLOSE is value-only: a caller cannot attach qty lines to it.
    rejected = await client.post(
        "/api/v1/wip-transactions",
        json={
            "work_order_id": wo_id,
            "wip_transaction_type": "CLOSE",
            "lines": [{"item_id": str(world["component_item_id"]), "qty": "1"}],
        },
        headers=headers,
    )
    assert rejected.status_code == 422, rejected.text

    posted = await client.post(f"/api/v1/wip-transactions/{txn['id']}/post", headers=headers)
    assert posted.status_code == 200, posted.text
    posted_body = posted.json()["wip_transaction"]
    assert posted_body["status"] == "POSTED"
    assert Decimal(posted_body["residual_value"]) == Decimal("25")
    assert posted_body["posting"]["posting_type"] == "T-19"
    assert posted_body["posted_transaction_id"]
    await _assert_t19_value_only(world, residual="25")

    order = await world["service"].get_work_order(wo_id)
    assert order["status"] == "CLOSED"
    final_balance = await world["service"].get_wip_balance(wo_id)
    assert final_balance["status"] == "CLOSED"
    assert Decimal(final_balance["wip_value"]) == 0
    commitments = await _component_commitments(world, wo_id)
    _assert_reconciled(commitments)
    await _assert_component_projection_zero(db_session, world["tenant_id"], wo_id)
    events = await _events(db_session, world["tenant_id"], ["wip.closed", "work_order.closed"])
    assert {event["event_type"] for event in events} == {"wip.closed", "work_order.closed"}


async def test_close_releases_unissued_commitments_and_void_releases(client, world, db_session) -> None:
    headers = world["headers"]
    # Short close from RELEASED: issue 8 of the required 20, then close and release the remaining 12.
    work_order = await _wip_work_order(db_session, world["service"], world)
    wo_id = work_order["id"]
    assert (await client.post(f"/api/v1/work-orders/{wo_id}/release", headers=headers)).status_code == 200
    issued = await client.post(
        f"/api/v1/work-orders/{wo_id}/issue",
        json={"lines": [{"work_order_component_id": work_order["components"][0]["id"], "qty": "8"}], "value_issued": "40"},
        headers=headers,
    )
    assert issued.status_code == 200, issued.text
    commitments = await _component_commitments(world, wo_id)
    assert Decimal(str(commitments[0]["qty_fulfilled"])) == Decimal("8")
    assert commitments[0]["status"] == "PARTIALLY_FULFILLED"

    closed = await client.post(f"/api/v1/work-orders/{wo_id}/close", json={}, headers=headers)
    assert closed.status_code == 200, closed.text
    assert closed.json()["work_order"]["status"] == "CLOSED"
    await _assert_t19_value_only(world, residual="40")
    commitments = await _component_commitments(world, wo_id)
    assert len(commitments) == 1
    assert commitments[0]["status"] == "RELEASED"
    assert Decimal(str(commitments[0]["qty_fulfilled"])) == Decimal("8")
    assert Decimal(str(commitments[0]["released_qty"])) == Decimal("12")
    _assert_reconciled(commitments)
    await _assert_component_projection_zero(db_session, world["tenant_id"], wo_id)

    # Void after release releases all outstanding commitments.
    second = await _wip_work_order(db_session, world["service"], world)
    second_id = second["id"]
    assert (await client.post(f"/api/v1/work-orders/{second_id}/release", headers=headers)).status_code == 200
    voided = await client.post(
        f"/api/v1/work-orders/{second_id}/void", json={"reason": "C-19 fixture void"}, headers=headers
    )
    assert voided.status_code == 200, voided.text
    assert voided.json()["work_order"]["status"] == "VOID"
    assert len(voided.json()["work_order"]["released_commitments"]) == 1
    second_commitments = await _component_commitments(world, second_id)
    assert second_commitments[0]["status"] == "RELEASED"
    assert Decimal(str(second_commitments[0]["released_qty"])) == Decimal("20")
    _assert_reconciled(second_commitments)
    await _assert_component_projection_zero(db_session, world["tenant_id"], second_id)
    void_events = await _events(db_session, world["tenant_id"], ["work_order.voided"])
    assert len(void_events) == 1
    assert void_events[0]["data"]["reason"] == "C-19 fixture void"
    assert len(void_events[0]["data"]["released_commitments"]) == 1


async def test_zero_residual_wip_close_skips_t19_but_releases(client, world, db_session) -> None:
    headers = world["headers"]
    work_order = await _wip_work_order(db_session, world["service"], world)
    wo_id = work_order["id"]
    assert (await client.post(f"/api/v1/work-orders/{wo_id}/release", headers=headers)).status_code == 200
    assert (
        await client.post(f"/api/v1/work-orders/{wo_id}/issue", json={"value_issued": "100"}, headers=headers)
    ).status_code == 200
    # Complete the full quantity with value_completed == value_issued -> residual 0.
    completed = await client.post(
        f"/api/v1/work-orders/{wo_id}/complete", json={"qty": "10", "value_completed": "100"}, headers=headers
    )
    assert completed.status_code == 200, completed.text
    closed = await client.post(f"/api/v1/work-orders/{wo_id}/close", json={}, headers=headers)
    assert closed.status_code == 200, closed.text
    assert closed.json()["work_order"]["status"] == "CLOSED"
    assert "wip_close" not in closed.json()["work_order"]
    posting: FakePostingPort = world["posting"]
    assert not [call for call in posting.calls if call["posting_type"] == "T-19"]
    commitments = await _component_commitments(world, wo_id)
    _assert_reconciled(commitments)
    await _assert_component_projection_zero(db_session, world["tenant_id"], wo_id)
    events = await _events(db_session, world["tenant_id"], ["work_order.closed", "wip.closed"])
    assert {event["event_type"] for event in events} == {"work_order.closed"}


async def test_backflush_consumes_commitments_and_emits_events(client, world, db_session) -> None:
    headers = world["headers"]
    work_order = await _wip_work_order(db_session, world["service"], world)
    wo_id = work_order["id"]
    assert (await client.post(f"/api/v1/work-orders/{wo_id}/release", headers=headers)).status_code == 200
    completed = await client.post(
        f"/api/v1/work-orders/{wo_id}/complete",
        json={"qty": "10", "value_completed": "50", "backflush": True},
        headers=headers,
    )
    assert completed.status_code == 200, completed.text
    commitments = await _component_commitments(world, wo_id)
    assert commitments[0]["status"] == "FULFILLED"
    assert Decimal(str(commitments[0]["qty_fulfilled"])) == Decimal("20")
    events = await _events(db_session, world["tenant_id"])
    names = {event["event_type"] for event in events}
    assert {"wip.completed", "wip.backflushed", "component.consumed", "work_order.built"} <= names


async def test_t15_t16_build_unbuild_emit_events(client, world, db_session) -> None:
    """T-15 (assembly build) and T-16 (assembly unbuild) manufacturing events."""
    from app.contracts.manufacturing.build_from_app import HERE as MANUFACTURING_CONTRACTS

    headers = world["headers"]
    service = world["service"]
    bom = await service.create_bom(
        {"assembly_item_id": world["assembly_item_id"], "bom_code": "C19-T15-BOM", "name": "T15 BOM"}
    )
    await service.activate_bom(bom["id"])
    revision = await service.create_bom_revision(bom["id"], {"revision_code": "R1", "effective_from": "2020-01-01"})
    await service.add_bom_component(
        revision["id"],
        {
            "line_number": 1,
            "component_item_id": str(world["component_item_id"]),
            "qty_per": "2",
            "uom_id": str(world["uom_id"]),
        },
    )
    await service.activate_bom_revision(revision["id"])
    build = await client.post(
        "/api/v1/assembly-builds",
        json={
            "assembly_item_id": str(world["assembly_item_id"]),
            "qty_built": "2",
            "location_id": str(world["location_id"]),
        },
        headers=headers,
    )
    assert build.status_code == 201, build.text
    build_id = build.json()["build"]["id"]
    assert (await client.post(f"/api/v1/assembly-builds/{build_id}/post", headers=headers)).status_code == 200
    built_events = await _events(db_session, world["tenant_id"], ["assembly.built", "component.consumed"])
    names = [event["event_type"] for event in built_events]
    assert names.count("assembly.built") == 1
    assert names.count("component.consumed") == 1
    assembled = next(event for event in built_events if event["event_type"] == "assembly.built")
    assert assembled["data"]["build_ref"] == build_id
    assert assembled["data"]["cost_txn_ref"]
    assert Decimal(str(assembled["data"]["qty"])) == Decimal("2")
    consumed = next(event for event in built_events if event["event_type"] == "component.consumed")
    assert consumed["data"]["components"][0]["qty"] == "4.000000000000"

    unbuild = await client.post(
        "/api/v1/assembly-unbuilds",
        json={
            "assembly_item_id": str(world["assembly_item_id"]),
            "qty_unbuilt": "1",
            "location_id": str(world["location_id"]),
            "lines": [{"component_item_id": str(world["component_item_id"]), "disposition": "RETURN_TO_STOCK"}],
        },
        headers=headers,
    )
    assert unbuild.status_code == 201, unbuild.text
    unbuild_id = unbuild.json()["unbuild"]["id"]
    assert (await client.post(f"/api/v1/assembly-unbuilds/{unbuild_id}/post", headers=headers)).status_code == 200
    unbuilt_events = await _events(db_session, world["tenant_id"], ["assembly.unbuilt"])
    assert len(unbuilt_events) == 1
    assert unbuilt_events[0]["data"]["unbuild_ref"] == unbuild_id
    assert Decimal(str(unbuilt_events[0]["data"]["qty"])) == Decimal("1")

    # Every emitted manufacturing event validates against the committed FS-09 event schema envelope.
    from jsonschema import validate

    for event in await _events(db_session, world["tenant_id"]):
        if str(event["event_type"]).split(".")[0] not in {
            "work_order",
            "wip",
            "assembly",
            "component",
            "operation",
            "eco",
            "scheduling",
            "available_to_build",
            "manufacturing",
        }:
            continue
        schema_path = MANUFACTURING_CONTRACTS / "events" / f"{event['event_type']}.schema.json"
        assert schema_path.exists(), event["event_type"]
        validate(instance=event["payload"], schema=json.loads(schema_path.read_text(encoding="utf-8")))


async def test_generic_wip_issue_completion_close_full_path(client, world, db_session) -> None:
    """The generic /wip-transactions path can drive issue → completion → close on its own."""
    headers = world["headers"]
    work_order = await _wip_work_order(db_session, world["service"], world)
    wo_id = work_order["id"]
    component_id = work_order["components"][0]["id"]
    assert (await client.post(f"/api/v1/work-orders/{wo_id}/release", headers=headers)).status_code == 200

    issue_txn = await client.post(
        "/api/v1/wip-transactions",
        json={
            "work_order_id": wo_id,
            "wip_transaction_type": "ISSUE",
            "lines": [
                {
                    "item_id": str(world["component_item_id"]),
                    "qty": "20",
                    "value_base": "100",
                    "work_order_component_id": component_id,
                }
            ],
        },
        headers=headers,
    )
    assert issue_txn.status_code == 201, issue_txn.text
    issued = await client.post(f"/api/v1/wip-transactions/{issue_txn.json()['wip_transaction']['id']}/post", headers=headers)
    assert issued.status_code == 200, issued.text
    assert issued.json()["wip_transaction"]["posting"]["posting_type"] == "T-17"
    assert issued.json()["wip_transaction"]["commitments_consumed"][0]["qty_consumed"] == "20.000000000000"
    assert (await world["service"].get_work_order(wo_id))["status"] == "IN_PROCESS"
    mid = await world["service"].get_wip_balance(wo_id)
    assert Decimal(mid["qty_issued"]) == Decimal("20")
    assert Decimal(mid["value_issued"]) == Decimal("100")
    commitments = await _component_commitments(world, wo_id)
    assert commitments[0]["status"] == "FULFILLED"

    completion_txn = await client.post(
        "/api/v1/wip-transactions",
        json={
            "work_order_id": wo_id,
            "wip_transaction_type": "COMPLETION",
            "lines": [
                {
                    "item_id": work_order["assembly_item_master_id"],
                    "qty": "10",
                    "value_base": "40",
                    "is_assembly_output": True,
                }
            ],
        },
        headers=headers,
    )
    assert completion_txn.status_code == 201, completion_txn.text
    completed = await client.post(
        f"/api/v1/wip-transactions/{completion_txn.json()['wip_transaction']['id']}/post", headers=headers
    )
    assert completed.status_code == 200, completed.text
    assert completed.json()["wip_transaction"]["posting"]["posting_type"] == "T-18"
    assert (await world["service"].get_work_order(wo_id))["status"] == "BUILT"
    mid = await world["service"].get_wip_balance(wo_id)
    assert Decimal(mid["qty_completed"]) == Decimal("10")
    assert Decimal(mid["value_completed"]) == Decimal("40")
    assert Decimal(mid["wip_value"]) == Decimal("60")

    close_txn = await client.post(
        "/api/v1/wip-transactions",
        json={"work_order_id": wo_id, "wip_transaction_type": "CLOSE"},
        headers=headers,
    )
    assert close_txn.status_code == 201, close_txn.text
    closed = await client.post(
        f"/api/v1/wip-transactions/{close_txn.json()['wip_transaction']['id']}/post", headers=headers
    )
    assert closed.status_code == 200, closed.text
    assert closed.json()["wip_transaction"]["posting"]["posting_type"] == "T-19"
    await _assert_t19_value_only(world, residual="60")
    assert (await world["service"].get_work_order(wo_id))["status"] == "CLOSED"
    _assert_reconciled(await _component_commitments(world, wo_id))
    await _assert_component_projection_zero(db_session, world["tenant_id"], wo_id)
    events = await _events(db_session, world["tenant_id"])
    names = {event["event_type"] for event in events}
    assert {"work_order.built", "wip.issued", "wip.completed", "wip.closed", "work_order.closed"} <= names


async def test_non_wip_close_releases_and_reopen_recommits(client, world, db_session) -> None:
    headers = world["headers"]
    service = world["service"]
    bom = await service.create_bom(
        {"assembly_item_id": world["assembly_item_id"], "bom_code": "C19-REOPEN-BOM", "name": "Reopen BOM"}
    )
    await service.activate_bom(bom["id"])
    revision = await service.create_bom_revision(bom["id"], {"revision_code": "R1", "effective_from": "2020-01-01"})
    await service.add_bom_component(
        revision["id"],
        {
            "line_number": 1,
            "component_item_id": str(world["component_item_id"]),
            "qty_per": "2",
            "uom_id": str(world["uom_id"]),
        },
    )
    await service.activate_bom_revision(revision["id"])
    created = await client.post(
        "/api/v1/work-orders",
        json={
            "assembly_item_id": str(world["assembly_item_id"]),
            "qty_ordered": "5",
            "start_date": "2026-01-01",
            "end_date": "2026-01-31",
        },
        headers=headers,
    )
    assert created.status_code == 201, created.text
    wo_id = created.json()["work_order"]["id"]
    assert (await client.post(f"/api/v1/work-orders/{wo_id}/firm", headers=headers)).status_code == 200
    released = await client.post(f"/api/v1/work-orders/{wo_id}/release", headers=headers)
    assert released.status_code == 200, released.text
    commitments = await _component_commitments(world, wo_id)
    assert commitments[0]["status"] == "ACTIVE"
    assert Decimal(str(commitments[0]["qty_committed"])) == Decimal("10")

    closed = await client.post(f"/api/v1/work-orders/{wo_id}/close", json={}, headers=headers)
    assert closed.status_code == 200, closed.text
    commitments = await _component_commitments(world, wo_id)
    assert commitments[0]["status"] == "RELEASED"
    _assert_reconciled(commitments)
    await _assert_component_projection_zero(db_session, world["tenant_id"], wo_id)
    assert not [call for call in world["posting"].calls if call["posting_type"] == "T-19"]  # non-WIP: status-only

    reopened = await client.post(
        f"/api/v1/work-orders/{wo_id}/reopen", json={"reason": "reopen fixture"}, headers=headers
    )
    assert reopened.status_code == 200, reopened.text
    assert reopened.json()["work_order"]["status"] == "RELEASED"
    assert reopened.json()["work_order"]["components_recommitted"] == 1
    rows = await _component_commitments(world, wo_id)
    active = [row for row in rows if row["status"] == "ACTIVE"]
    assert len(active) == 1, rows
    assert Decimal(str(active[0]["qty_committed"])) == Decimal("10")
    assert Decimal(str(reopened.json()["work_order"]["components"][0]["qty_committed"])) == Decimal("10")
    reopened_events = await _events(db_session, world["tenant_id"], ["work_order.reopened"])
    assert len(reopened_events) == 1
    assert reopened_events[0]["data"]["reason"] == "reopen fixture"
