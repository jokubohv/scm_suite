"""B1 — real-writer 22-gate evidence for serial-only, lot, transfer-order and import tenants.

Review 14 B1: the tightened C-06 `policy_over_commitment` gate compared the aggregate ON_HAND row's
`qty_on_hand` (0 when stock sits on lot/serial rows) with `qty_committed` (projected on that
aggregate row), so any lot/serial-allocated commitment failed the gate. C-06 now compares
`qty_committed` with total ON_HAND across aggregate + lot + serial rows at the stock key (B1/M4).

This module drives the **real ledger API** on a fresh disposable DB migrated to head for four
tenants and runs the full read-only 22-gate runner against each:
* serial-only: T-01 receipt of 1 serial, sales commitment qty 1 (allocated to the serial);
* lot: T-07 adjustment with two lots qty 2+1, commitment qty 1 (allocated to a lot);
* transfer order: stock receipt, TO approved -> fulfilled -> received (DAP);
* import: ADJUSTMENT import batch -> real T-07 posting.

Every tenant must be **22/22 PASS**; the serial/lot tenants must additionally report C-06
`policy_over_commitment` 0 over-committed positions (no false positive on dimensioned stock).
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import text

from app.tests.integration.phase3._helpers import create_temp_db, drop_temp_db, resolve_test_dsn, run_alembic, run_tool

pytestmark = pytest.mark.integration


async def _gate_report(dsn: str, tenant: Any) -> dict[str, Any]:
    proc = run_tool(dsn, "--json", "--tenant", str(tenant))
    assert proc.returncode in (0, 1), proc.stderr
    report = json.loads(proc.stdout)
    assert proc.returncode == 0, (
        report["summary"],
        [(c["id"], [comp["name"] for comp in c["components"] if comp.get("violations")]) for c in report["checks"] if c["status"] != "PASS"],
    )
    summary = report["summary"]
    assert summary["selected"] == 22 and summary["gates"] == 22
    assert summary["gates_passed"] == 22 and summary["gates_failed"] == 0
    assert summary["gate_failures"] == [] and summary["gate_violations"] == 0
    return report


def _check(report: dict[str, Any], check_id: str) -> dict[str, Any]:
    return next(row for row in report["checks"] if row["id"] == check_id)


def _component(check: dict[str, Any], name: str) -> dict[str, Any]:
    return next(row for row in check["components"] if row["name"] == name)


async def _ledger_client_for(session: Any) -> httpx.AsyncClient:
    from app.api.deps import get_db
    from app.api.errors import install_error_handlers
    from app.api.routers.inventory_ledger import router as ledger_router

    application = FastAPI()
    install_error_handlers(application)
    application.include_router(ledger_router)

    async def _override_db() -> AsyncIterator[Any]:
        yield session

    application.dependency_overrides[get_db] = _override_db
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=application), base_url="http://testserver")


async def _post(ledger_client: Any, world: dict[str, Any], posting_type: str, movements: list[dict[str, Any]], *, key: str | None = None):
    response = await ledger_client.post(
        "/api/v1/inventory-transactions",
        json={"posting_type": posting_type, "transaction_date": "2026-10-23", "movements": movements},
        headers=world["headers"] | {"Idempotency-Key": key or f"c06-{uuid.uuid4().hex}"},
    )
    assert response.status_code == 201, response.text
    return response.json()


async def _commit(ledger_client: Any, world: dict[str, Any], *, qty: str = "1", ref: str, key: str | None = None):
    response = await ledger_client.post(
        "/api/v1/inventory/commitments",
        json={
            "source_type": "SALES_ORDER",
            "source_line_ref": ref,
            "item_id": str(world["item_id"]),
            "location_id": str(world["location_id"]),
            "inventory_status_id": str(world["status_id"]),
            "qty": qty,
        },
        headers=world["headers"] | {"Idempotency-Key": key or f"c06-commit-{uuid.uuid4().hex}"},
    )
    assert response.status_code == 201, response.text
    return response.json()


async def test_real_writer_serial_lot_to_import_tenants_pass_all_22_gates() -> None:
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from app.tests.integration.inventory_ledger.conftest import _insert_location, seed_world
    from app.tests.integration.inventory_ledger.test_commitments_allocation import _commitment

    base_dsn = resolve_test_dsn()
    assert base_dsn, "PHASE3_CHECKS_TEST_DSN / TEST_DATABASE_URL required"
    db_name, dsn = await create_temp_db(base_dsn, prefix="inv_p3_c06rw")
    engine = None
    try:
        up = run_alembic(dsn, "upgrade", "head")
        assert up.returncode == 0, up.stdout + up.stderr
        async_url = dsn.replace("postgresql://", "postgresql+asyncpg://", 1)
        engine = create_async_engine(async_url)
        Session = async_sessionmaker(engine, expire_on_commit=False)

        # ------------------------------------------------------------------ 1. serial-only tenant
        async with Session() as session:
            world = await seed_world(session, code_prefix="C06S")
            tenant = world["tenant_id"]
            serial_id = uuid.uuid4()
            await session.execute(
                text(
                    "INSERT INTO traceability.serial_number (id, tenant_id, item_id, serial_number, state, ownership) "
                    "VALUES (:id, :tenant, :item, :number, 'UNKNOWN', 'OWNED')"
                ),
                {"id": serial_id, "tenant": tenant, "item": world["item_id"], "number": f"C06S-SN-{uuid.uuid4().hex[:8]}"},
            )
            async with await _ledger_client_for(session) as client:
                await _post(
                    client,
                    world,
                    "T-01",
                    [
                        {
                            "item_id": str(world["item_id"]),
                            "location_id": str(world["location_id"]),
                            "inventory_status_id": str(world["status_id"]),
                            "qty": "1",
                            "movement_type": "RECEIPT",
                            "unit_cost": "5",
                            "source_line_ref": "1",
                            "details": [
                                {
                                    "serial_id": str(serial_id),
                                    "qty": "1",
                                    "inventory_status_id": str(world["status_id"]),
                                    "ownership": "OWNED",
                                }
                            ],
                        }
                    ],
                )
                commitment = await _commit(client, world, qty="1", ref="C06S-1")
                assert commitment["qty_allocated"] == "1" and commitment["qty_backordered"] == "0"
                detail = await _commitment(client, world, commitment["commitment_id"])
                active = [row for row in detail["allocations"] if row["released_at"] is None]
                assert len(active) == 1 and active[0]["serial_id"] == str(serial_id)
            await session.commit()

        report = await _gate_report(dsn, tenant)
        c06 = _component(_check(report, "C-06"), "policy_over_commitment")
        # KEY-LEVEL: aggregate committed 1 == total on-hand 1 (the stock is on the serial row) -> 0.
        assert c06["metrics"]["over_committed_positions"] == 0, c06
        assert c06["metrics"]["over_committed_without_backorder"] == 0

        # ------------------------------------------------------------------ 2. lot tenant
        async with Session() as session:
            world = await seed_world(session, code_prefix="C06L")
            tenant = world["tenant_id"]
            lot_ids = [uuid.uuid4(), uuid.uuid4()]
            for index, lot_id in enumerate(lot_ids):
                await session.execute(
                    text(
                        "INSERT INTO traceability.lot (id, tenant_id, item_id, lot_number, is_active) "
                        "VALUES (:id, :tenant, :item, :number, true)"
                    ),
                    {"id": lot_id, "tenant": tenant, "item": world["item_id"], "number": f"C06L-LOT-{index}-{uuid.uuid4().hex[:6]}"},
                )
            async with await _ledger_client_for(session) as client:
                await _post(
                    client,
                    world,
                    "T-07",
                    [
                        {
                            "item_id": str(world["item_id"]),
                            "location_id": str(world["location_id"]),
                            "inventory_status_id": str(world["status_id"]),
                            "qty": "3",
                            "movement_type": "ADJUSTMENT",
                            "unit_cost": "5",
                            "source_line_ref": "1",
                            "details": [
                                {"qty": "2", "lot_id": str(lot_ids[0]), "inventory_status_id": str(world["status_id"]), "ownership": "OWNED"},
                                {"qty": "1", "lot_id": str(lot_ids[1]), "inventory_status_id": str(world["status_id"]), "ownership": "OWNED"},
                            ],
                        }
                    ],
                )
                commitment = await _commit(client, world, qty="1", ref="C06L-1")
                assert commitment["qty_allocated"] == "1" and commitment["qty_backordered"] == "0"
                detail = await _commitment(client, world, commitment["commitment_id"])
                active = [row for row in detail["allocations"] if row["released_at"] is None]
                assert len(active) == 1 and active[0]["lot_id"] in {str(lot) for lot in lot_ids}
            await session.commit()

        report = await _gate_report(dsn, tenant)
        c06 = _component(_check(report, "C-06"), "policy_over_commitment")
        # KEY-LEVEL: committed 1 vs total ON_HAND across the two lot rows (2 + 1 = 3) -> 0.
        assert c06["metrics"]["over_committed_positions"] == 0, c06
        assert c06["metrics"]["over_committed_without_backorder"] == 0

        # ------------------------------------------------------------------ 3. transfer-order tenant
        from app.tests.integration.inventory_ledger.test_transfer_order_flow import _approve, _fulfil, _receive, _to

        async with Session() as session:
            world = await seed_world(session, code_prefix="C06T")
            tenant = world["tenant_id"]
            destination = await _insert_location(session, tenant, code=f"C06T-DEST-{uuid.uuid4().hex[:5]}")
            await session.flush()
            async with await _ledger_client_for(session) as client:
                await _post(
                    client,
                    world,
                    "T-07",
                    [
                        {
                            "item_id": str(world["item_id"]),
                            "location_id": str(world["location_id"]),
                            "inventory_status_id": str(world["status_id"]),
                            "qty": "10",
                            "movement_type": "ADJUSTMENT",
                            "unit_cost": "4",
                            "source_line_ref": "1",
                        }
                    ],
                )
                order = await _to(client, world, destination, lines=[{"item_id": str(world["item_id"]), "qty_requested": "4"}], ownership="DAP")
                await _approve(client, world, order["id"])
                fulfilled = await _fulfil(client, world, order["id"], [{"line_number": 1}], key="c06t-fulfil")
                assert fulfilled.status_code == 200, fulfilled.text
                received = await _receive(client, world, order["id"], [{"line_number": 1}], key="c06t-receive")
                assert received.status_code == 200, received.text
            await session.commit()

        await _gate_report(dsn, tenant)

        # ------------------------------------------------------------------ 4. import tenant
        from app.tests.integration.inventory_ledger.test_imports_posting import _create_import, _post_batch

        async with Session() as session:
            world = await seed_world(session, code_prefix="C06I")
            tenant = world["tenant_id"]
            async with await _ledger_client_for(session) as client:
                created = await _create_import(
                    client,
                    world,
                    import_type="ADJUSTMENT",
                    rows=[
                        {
                            "item_id": str(world["item_id"]),
                            "location_id": str(world["location_id"]),
                            "inventory_status_id": str(world["status_id"]),
                            "qty": "6",
                            "unit_cost": "3",
                        }
                    ],
                )
                assert created.status_code == 201, created.text
                batch_id = created.json()["id"]
                posted = await _post_batch(client, world, batch_id)
                assert posted.status_code == 200 and posted.json()["status"] == "POSTED", posted.text
            await session.commit()

        await _gate_report(dsn, tenant)
    finally:
        if engine is not None:
            await engine.dispose()
        try:
            await drop_temp_db(base_dsn, db_name)
        except Exception:  # pragma: no cover - defensive cleanup
            pass
