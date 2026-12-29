"""C-19 real-ledger fixture (M-22): release → issue → complete → close on disposable Postgres.

Unlike the recording-port fixture in ``test_wip_close_c19.py``, this suite injects the **real**
``PostingPort`` so the assertions are on actual ledger/costing/commitment rows:

* the T-19 row exists with ``total_qty_base = 0`` and the residual value, its line is value-only
  (``qty_base = 0``, ``COST_ONLY`` / ``VALUE_ONLY``) and it does not move the assembly on-hand balance;
* ``inventory_commitment`` reconciles ``qty_committed - qty_fulfilled - released_qty == 0`` per component
  and ``inventory_balance.qty_committed`` returns to zero;
* the T-15/T-16/T-17/T-18/T-19 manufacturing events are present in ``platform.outbox_event`` and validate
  against the committed FS-09 event schemas.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from datetime import date
from decimal import Decimal
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from jsonschema import validate
from sqlalchemy import text

from app.api.deps import get_db
from app.api.errors import install_error_handlers
from app.api.routers.manufacturing import router as manufacturing_api_router
from app.api.routers.manufacturing.router import _svc as manufacturing_service_dependency
from app.contracts.manufacturing.build_from_app import HERE as MANUFACTURING_CONTRACTS
from app.modules.inventory_ledger.facade import PostingPort
from app.modules.item_master.service import ItemMasterService
from app.modules.manufacturing.service import ManufacturingService
from app.tests.integration.manufacturing.conftest import seed_manufacturing_world

pytestmark = pytest.mark.integration

STOCK_DATE = date(2026, 1, 15)


class _Live:
    def __init__(self, *, db_session: Any, world: dict[str, Any], client: httpx.AsyncClient, service: Any) -> None:
        self.db_session = db_session
        self.world = world
        self.client = client
        self.service = service
        self.headers = world["headers"]

    async def close(self) -> None:
        await self.client.aclose()

    async def __aenter__(self) -> _Live:
        return self

    async def __aexit__(self, *_: Any) -> None:
        await self.close()


async def _live(db_session: Any) -> _Live:
    world = await seed_manufacturing_world(db_session, code_prefix="C19LIVE")
    port = PostingPort(db_session, world["tenant_id"])
    service = ManufacturingService(
        db_session,
        world["tenant_id"],
        actor_id=world["app_user_id"],
        posting=port,
    )
    application = FastAPI()
    install_error_handlers(application)
    application.include_router(manufacturing_api_router)

    async def _override_db() -> AsyncIterator[Any]:
        yield db_session

    def _override_service() -> ManufacturingService:
        return service

    application.dependency_overrides[get_db] = _override_db
    application.dependency_overrides[manufacturing_service_dependency] = _override_service
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=application), base_url="http://testserver")
    return _Live(db_session=db_session, world=world, client=client, service=service)


async def _seed_component_stock(live: _Live, *, qty: str = "1000") -> None:
    port = PostingPort(live.db_session, live.world["tenant_id"])
    await port.post_receipt(
        transaction_date=STOCK_DATE,
        source_doc_type="ITEM_RECEIPT",
        source_doc_id=uuid.uuid4(),
        idempotency_key=f"c19-receipt-{live.world['tenant_id']}",
        movements=[
            {
                "item_id": str(live.world["component_item_id"]),
                "location_id": str(live.world["location_id"]),
                "inventory_status_id": str(live.world["status_id"]),
                "qty": qty,
                "movement_type": "RECEIPT",
                "source_line_ref": "1",
                "unit_cost": "2",
            }
        ],
    )


async def _new_wip_work_order(live: _Live) -> dict[str, Any]:
    world = live.world
    service = live.service
    item = await ItemMasterService(live.db_session, world["tenant_id"]).create_item(
        {
            "item_number": f"C19LIVE-ASM-{uuid.uuid4().hex[:8]}",
            "display_name": "C19 Live WIP Assembly",
            "item_type_code": "INVENTORY",
            "inventory": {"initial_cost": "5"},
        }
    )
    wip_assembly = await service.create_assembly_item({"item_id": item["id"], "assembly_type": "WIP"})
    bom = await service.create_bom(
        {
            "assembly_item_id": wip_assembly["id"],
            "bom_code": f"C19LIVE-BOM-{uuid.uuid4().hex[:6]}",
            "name": "C19 Live BOM",
        }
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
    work_order = await service.create_work_order(
        {
            "assembly_item_id": wip_assembly["id"],
            "qty_ordered": "10",
            "wo_type": "WIP",
            "start_date": "2026-01-01",
            "end_date": "2026-01-31",
        }
    )
    await service.firm_work_order(work_order["id"])
    return {
        "work_order_id": work_order["id"],
        "assembly_extension_id": wip_assembly["id"],
        "assembly_item_id": str(item["id"]),
        "components": work_order["components"],
    }


async def _run_wip_flow(
    live: _Live,
    *,
    value_issued: str,
    value_completed: str,
    issue_lines: dict[str, Any] | None = None,
) -> dict[str, Any]:
    headers = live.headers
    wip = await _new_wip_work_order(live)
    wo_id = wip["work_order_id"]
    released = await live.client.post(f"/api/v1/work-orders/{wo_id}/release", headers=headers)
    assert released.status_code == 200, released.text
    issue_payload: dict[str, Any] = {"value_issued": value_issued}
    if issue_lines is not None:
        issue_payload["lines"] = issue_lines
    issued = await live.client.post(f"/api/v1/work-orders/{wo_id}/issue", json=issue_payload, headers=headers)
    assert issued.status_code == 200, issued.text
    completed = await live.client.post(
        f"/api/v1/work-orders/{wo_id}/complete",
        json={"qty": "10", "value_completed": value_completed},
        headers=headers,
    )
    assert completed.status_code == 200, completed.text
    return {**wip, "issued": issued.json(), "completed": completed.json()}


async def _fetch_t19(db_session: Any, tenant_id: Any) -> list[dict[str, Any]]:
    rows = await db_session.execute(
        text(
            "SELECT t.id, t.transaction_type, t.total_qty_base, t.total_value_base, t.source_doc_type, "
            "t.source_doc_id, t.idempotency_key FROM inventory_ledger.inventory_transaction t "
            "WHERE t.tenant_id = :tenant AND t.transaction_type = 'T-19' ORDER BY t.ledger_sequence"
        ),
        {"tenant": tenant_id},
    )
    return [dict(row._mapping) for row in rows.all()]


async def _fetch_t19_lines(db_session: Any, tenant_id: Any, txn_id: Any) -> list[dict[str, Any]]:
    rows = await db_session.execute(
        text(
            "SELECT l.qty_base, l.value_base, l.movement_type, l.movement_direction "
            "FROM inventory_ledger.inventory_transaction_line l "
            "WHERE l.tenant_id = :tenant AND l.inventory_transaction_id = :txn ORDER BY l.line_number"
        ),
        {"tenant": tenant_id, "txn": txn_id},
    )
    return [dict(row._mapping) for row in rows.all()]


async def _fetch_commitments(db_session: Any, tenant_id: Any, work_order_id: Any) -> list[dict[str, Any]]:
    rows = await db_session.execute(
        text(
            "SELECT ic.id, ic.source_line_ref, ic.external_ref, ic.qty_committed, ic.qty_fulfilled, "
            "ic.released_qty, ic.status FROM inventory_ledger.inventory_commitment ic "
            "WHERE ic.tenant_id = :tenant AND ic.source_type = 'WORK_ORDER' AND ic.external_ref = :wo "
            "ORDER BY ic.created_at, ic.id"
        ),
        {"tenant": tenant_id, "wo": str(work_order_id)},
    )
    return [dict(row._mapping) for row in rows.all()]


def _assert_reconciled(rows: list[dict[str, Any]]) -> None:
    assert rows, "expected WORK_ORDER commitments"
    for row in rows:
        outstanding = (
            Decimal(str(row["qty_committed"]))
            - Decimal(str(row["qty_fulfilled"]))
            - Decimal(str(row["released_qty"]))
        )
        assert outstanding == 0, row
        assert str(row["status"]).upper() in {"FULFILLED", "RELEASED"}, row


async def _assert_balance_committed_zero(live: _Live, item_id: Any) -> None:
    row = (
        await live.db_session.execute(
            text(
                "SELECT qty_on_hand, qty_committed FROM inventory_ledger.inventory_balance "
                "WHERE tenant_id = :tenant AND item_id = :item AND location_id = :location "
                "AND inventory_status_id = :status AND ownership = 'OWNED' AND qty_class = 'ON_HAND' "
                "AND lot_id IS NULL AND serial_id IS NULL"
            ),
            {
                "tenant": live.world["tenant_id"],
                "item": item_id,
                "location": live.world["location_id"],
                "status": live.world["status_id"],
            },
        )
    ).mappings().first()
    assert row is not None
    assert Decimal(str(row["qty_committed"])) == 0


async def _assert_component_projection_zero(live: _Live, work_order_id: Any) -> None:
    rows = (
        await live.db_session.execute(
            text(
                "SELECT woc.qty_committed, woc.qty_issued FROM manufacturing.work_order_component woc "
                "JOIN manufacturing.work_order_line wol ON wol.tenant_id = woc.tenant_id AND wol.id = woc.work_order_line_id "
                "WHERE woc.tenant_id = :tenant AND wol.work_order_id = :wo"
            ),
            {"tenant": live.world["tenant_id"], "wo": work_order_id},
        )
    ).all()
    assert rows and all(Decimal(str(row[0])) == 0 for row in rows), rows
    assert all(Decimal(str(row[1])) == Decimal("20") for row in rows), rows


async def _events(live: _Live, event_types: list[str] | None = None) -> list[dict[str, Any]]:
    clauses = ["tenant_id = :tenant"]
    params: dict[str, Any] = {"tenant": live.world["tenant_id"]}
    if event_types:
        clauses.append("event_type = ANY(:types)")
        params["types"] = event_types
    rows = await live.db_session.execute(
        text(
            "SELECT event_type, event_version, aggregate_type, aggregate_id, payload "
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


async def _validate_manufacturing_events(live: _Live, events: list[dict[str, Any]]) -> None:
    manufacturing_prefixes = (
        "work_order.",
        "wip.",
        "assembly.",
        "component.",
        "operation.",
        "eco.",
        "scheduling.",
        "available_to_build.",
        "manufacturing.",
    )
    checked = 0
    for event in events:
        if not event["event_type"].startswith(manufacturing_prefixes):
            continue
        schema_path = MANUFACTURING_CONTRACTS / "events" / f"{event['event_type']}.schema.json"
        assert schema_path.exists(), event["event_type"]
        schema = json.loads(schema_path.read_text(encoding="utf-8"))
        validate(instance=event["payload"], schema=schema)
        checked += 1
    assert checked >= 4


async def test_real_ledger_release_issue_complete_close_c19(db_session) -> None:
    async with await _live(db_session) as live:
        await _seed_component_stock(live)
        wip = await _run_wip_flow(live, value_issued="100", value_completed="40")
        wo_id = wip["work_order_id"]
        # Before close: the issue consumed the commitment and completion moved WIP to 10 FG units.
        before = await _fetch_commitments(db_session, live.world["tenant_id"], wo_id)
        assert len(before) == 1
        assert before[0]["status"] == "FULFILLED"
        assert Decimal(str(before[0]["qty_committed"])) == Decimal("20")
        assert Decimal(str(before[0]["qty_fulfilled"])) == Decimal("20")
        await _assert_balance_committed_zero(live, live.world["component_item_id"])

        closed = await live.client.post(f"/api/v1/work-orders/{wo_id}/close", json={}, headers=live.headers)
        assert closed.status_code == 200, closed.text
        body = closed.json()["work_order"]
        assert body["status"] == "CLOSED"
        close_txn_id = body["wip_close"]["wip_transaction_id"]
        assert Decimal(body["wip_close"]["residual_value"]) == Decimal("60")
        posted_txn_id = body["wip_close"]["posted_transaction_id"]
        assert posted_txn_id

        t19 = await _fetch_t19(db_session, live.world["tenant_id"])
        assert len(t19) == 1, t19
        row = t19[0]
        assert str(row["id"]) == str(posted_txn_id)
        assert str(row["source_doc_type"]) == "WIP_TRANSACTION"
        assert str(row["source_doc_id"]) == str(close_txn_id)
        assert Decimal(str(row["total_qty_base"])) == 0
        assert Decimal(str(row["total_value_base"])) == Decimal("60")
        lines = await _fetch_t19_lines(db_session, live.world["tenant_id"], row["id"])
        assert len(lines) == 1
        line = lines[0]
        assert Decimal(str(line["qty_base"])) == 0
        assert Decimal(str(line["value_base"])) == Decimal("60")
        assert line["movement_type"] == "COST_ONLY"
        assert line["movement_direction"] == "VALUE_ONLY"

        # D-09/P4-3: each WIP posting (T-17 issue / T-18 completion / T-19 close) carries a
        # LEDGER_SOURCE edge from its WIP_TRANSACTION source id; the close edge points at the T-19
        # txn with abs header qty/value (0 / 60).
        wip_provenance = [
            dict(found)
            for found in (
                await db_session.execute(
                    text(
                        "SELECT l.from_id, l.to_id, l.qty, l.amount_base, t.transaction_type, t.total_qty_base, "
                        "t.total_value_base FROM platform.document_link l "
                        "JOIN inventory_ledger.inventory_transaction t "
                        "  ON t.tenant_id = l.tenant_id AND t.id = l.to_id "
                        "WHERE l.tenant_id = :tenant AND l.link_type = 'LEDGER_SOURCE' "
                        "  AND l.from_type = 'WIP_TRANSACTION' AND l.to_type = 'INVENTORY_TRANSACTION' "
                        "ORDER BY t.ledger_sequence"
                    ),
                    {"tenant": live.world["tenant_id"]},
                )
            ).mappings().all()
        ]
        assert [row["transaction_type"] for row in wip_provenance] == ["T-17", "T-18", "T-19"]
        for found in wip_provenance:
            assert Decimal(str(found["qty"])) == abs(Decimal(str(found["total_qty_base"])))
            assert Decimal(str(found["amount_base"])) == abs(Decimal(str(found["total_value_base"])))
        close_edge = wip_provenance[-1]
        assert str(close_edge["to_id"]) == str(row["id"]) and str(close_edge["from_id"]) == str(close_txn_id)
        assert Decimal(str(close_edge["qty"])) == Decimal("0")
        assert Decimal(str(close_edge["amount_base"])) == Decimal("60")

        # Value-only T-19 must not move the assembly quantity (10 completed units stay on hand).
        assembly_balance = (
            await db_session.execute(
                text(
                    "SELECT qty_on_hand FROM inventory_ledger.inventory_balance "
                    "WHERE tenant_id = :tenant AND item_id = :item AND location_id = :location "
                    "AND inventory_status_id = :status AND qty_class = 'ON_HAND' AND lot_id IS NULL AND serial_id IS NULL"
                ),
                {
                    "tenant": live.world["tenant_id"],
                    "item": wip["assembly_item_id"],
                    "location": live.world["location_id"],
                    "status": live.world["status_id"],
                },
            )
        ).scalar_one()
        assert Decimal(str(assembly_balance)) == Decimal("10")

        commitments = await _fetch_commitments(db_session, live.world["tenant_id"], wo_id)
        _assert_reconciled(commitments)
        await _assert_balance_committed_zero(live, live.world["component_item_id"])
        await _assert_component_projection_zero(live, wo_id)
        wip_balance = await live.service.get_wip_balance(wo_id)
        assert wip_balance["status"] == "CLOSED"
        assert Decimal(wip_balance["wip_value"]) == 0
        wip_txn = await live.service.get_wip_transaction(close_txn_id)
        assert wip_txn["wip_transaction_type"] == "CLOSE"
        assert wip_txn["status"] == "POSTED"
        assert wip_txn["lines"] == []

        events = await _events(live)
        names = {event["event_type"] for event in events}
        for expected in (
            "work_order.released",
            "wip.issued",
            "component.consumed",
            "wip.completed",
            "work_order.built",
            "wip.closed",
            "work_order.closed",
            "inventory.value.posted",
        ):
            assert expected in names, (expected, sorted(names))
        await _validate_manufacturing_events(live, events)


async def test_real_ledger_generic_wip_post_closes_value_only(db_session) -> None:
    async with await _live(db_session) as live:
        await _seed_component_stock(live)
        wip = await _run_wip_flow(live, value_issued="100", value_completed="75")
        wo_id = wip["work_order_id"]
        assert Decimal((await live.service.get_wip_balance(wo_id))["wip_value"]) == Decimal("25")

        created = await live.client.post(
            "/api/v1/wip-transactions",
            json={"work_order_id": wo_id, "wip_transaction_type": "CLOSE"},
            headers=live.headers,
        )
        assert created.status_code == 201, created.text
        wip_txn = created.json()["wip_transaction"]
        assert wip_txn["status"] == "DRAFT"
        posted = await live.client.post(f"/api/v1/wip-transactions/{wip_txn['id']}/post", headers=live.headers)
        assert posted.status_code == 200, posted.text
        posted_body = posted.json()["wip_transaction"]
        assert posted_body["status"] == "POSTED"
        assert Decimal(posted_body["residual_value"]) == Decimal("25")

        t19 = await _fetch_t19(db_session, live.world["tenant_id"])
        assert len(t19) == 1
        row = t19[0]
        assert str(row["source_doc_id"]) == str(wip_txn["id"])
        assert Decimal(str(row["total_qty_base"])) == 0
        assert Decimal(str(row["total_value_base"])) == Decimal("25")
        line = (await _fetch_t19_lines(db_session, live.world["tenant_id"], row["id"]))[0]
        assert Decimal(str(line["qty_base"])) == 0
        assert line["movement_type"] == "COST_ONLY"
        assert line["movement_direction"] == "VALUE_ONLY"

        order = await live.service.get_work_order(wo_id)
        assert order["status"] == "CLOSED"
        assert (await live.service.get_wip_balance(wo_id))["status"] == "CLOSED"
        commitments = await _fetch_commitments(db_session, live.world["tenant_id"], wo_id)
        _assert_reconciled(commitments)
        await _assert_balance_committed_zero(live, live.world["component_item_id"])
        await _assert_component_projection_zero(live, wo_id)
        events = await _events(live, ["wip.closed", "work_order.closed", "inventory.value.posted"])
        assert {event["event_type"] for event in events} == {
            "wip.closed",
            "work_order.closed",
            "inventory.value.posted",
        }
        await _validate_manufacturing_events(live, await _events(live))


async def test_real_ledger_void_releases_and_partial_close_reconciles(db_session) -> None:
    async with await _live(db_session) as live:
        await _seed_component_stock(live)
        # Partial issue then close from IN_PROCESS: 8 of 20 consumed, 12 released, residual 40.
        wip = await _new_wip_work_order(live)
        wo_id = wip["work_order_id"]
        released = await live.client.post(f"/api/v1/work-orders/{wo_id}/release", headers=live.headers)
        assert released.status_code == 200, released.text
        issued = await live.client.post(
            f"/api/v1/work-orders/{wo_id}/issue",
            json={
                "lines": [{"work_order_component_id": wip["components"][0]["id"], "qty": "8"}],
                "value_issued": "40",
            },
            headers=live.headers,
        )
        assert issued.status_code == 200, issued.text
        before = await _fetch_commitments(db_session, live.world["tenant_id"], wo_id)
        assert before[0]["status"] == "PARTIALLY_FULFILLED"
        assert Decimal(str(before[0]["qty_fulfilled"])) == Decimal("8")
        closed = await live.client.post(f"/api/v1/work-orders/{wo_id}/close", json={}, headers=live.headers)
        assert closed.status_code == 200, closed.text
        assert closed.json()["work_order"]["status"] == "CLOSED"
        commitments = await _fetch_commitments(db_session, live.world["tenant_id"], wo_id)
        assert len(commitments) == 1
        assert commitments[0]["status"] == "RELEASED"
        assert Decimal(str(commitments[0]["qty_fulfilled"])) == Decimal("8")
        assert Decimal(str(commitments[0]["released_qty"])) == Decimal("12")
        _assert_reconciled(commitments)
        await _assert_balance_committed_zero(live, live.world["component_item_id"])
        t19 = await _fetch_t19(db_session, live.world["tenant_id"])
        assert len(t19) == 1
        assert Decimal(str(t19[0]["total_qty_base"])) == 0
        assert Decimal(str(t19[0]["total_value_base"])) == Decimal("40")

        # Void after release releases every outstanding commitment (no WIP postings yet).
        second = await _new_wip_work_order(live)
        second_id = second["work_order_id"]
        assert (await live.client.post(f"/api/v1/work-orders/{second_id}/release", headers=live.headers)).status_code == 200
        voided = await live.client.post(
            f"/api/v1/work-orders/{second_id}/void", json={"reason": "C-19 real void"}, headers=live.headers
        )
        assert voided.status_code == 200, voided.text
        second_commitments = await _fetch_commitments(db_session, live.world["tenant_id"], second_id)
        _assert_reconciled(second_commitments)
        assert second_commitments[0]["status"] == "RELEASED"
        assert Decimal(str(second_commitments[0]["released_qty"])) == Decimal("20")
        await _assert_balance_committed_zero(live, live.world["component_item_id"])
        void_events = await _events(live, ["work_order.voided"])
        assert len(void_events) == 1
        assert void_events[0]["data"]["reason"] == "C-19 real void"
