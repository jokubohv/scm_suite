"""BUG-003 regression: tenant job definitions are provisioned + reporting refresh/reports work."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, date, datetime
from uuid import uuid4

import pytest
from sqlalchemy import text

from app.core.models import platform as p
from app.core.repositories import boundary, ops
from app.core.tenant_provisioning import provision_tenant_defaults
from app.modules.inventory_ledger.service import LedgerService
from app.modules.reporting.service import ReportService
from app.tests.integration.inventory_ledger.conftest import seed_world
from app.worker import JobWorker

pytestmark = pytest.mark.integration


async def test_tenant_jobs_provisioned_and_reporting_refresh_materialises_views(db_session) -> None:
    world = await seed_world(db_session, code_prefix="JOB")
    tenant = world["tenant_id"]
    counts = await provision_tenant_defaults(db_session, tenant)
    assert counts["job_definitions"] == 59
    # 5 defaults: INVENTORY_COUNT, INVENTORY_WORKSHEET, QUALITY_HOLD, WAIVE_INSPECTION (F10/m4),
    # WARRANTY_CLAIM_OVERRIDE.
    assert counts["approval_definitions"] == 5

    # Tenant-scoped admin job catalogue now contains the migration-seeded jobs (BUG-003 root cause).
    jobs = await ops.list_jobs(db_session, tenant_id=str(tenant))
    names = {row["name"] for row in jobs}
    assert {"reporting.refresh_views", "ledger.reconcile_balances"} <= names
    definition = next(row for row in jobs if row["name"] == "reporting.refresh_views")
    assert definition["is_enabled"] is True
    assert definition["handler"] == "reporting.refresh_views"

    # Seed one receipt + its costing entries so turnover/profitability have real rows to materialise.
    await db_session.execute(
        text("UPDATE platform.feature_flag SET is_enabled = true WHERE tenant_id = :t AND flag_key = 'reporting.readmodels.enabled'"),
        {"t": tenant},
    )
    ledger = LedgerService(db_session, tenant)
    await ledger.post({
        "posting_type": "T-01",
        "transaction_date": "2026-11-02",
        "idempotency_key": f"job-{uuid4().hex}",
        "movements": [{
            "item_id": str(world["item_id"]), "location_id": str(world["location_id"]),
            "inventory_status_id": str(world["status_id"]), "qty": "10", "value_base": "100",
            "movement_type": "RECEIPT", "ownership": "OWNED", "qty_class": "ON_HAND",
        }],
    })
    line_id = await db_session.scalar(
        text(
            "SELECT l.id FROM inventory_ledger.inventory_transaction_line l "
            "WHERE l.tenant_id = :t AND l.item_id = :i AND l.transaction_date = '2026-11-02' LIMIT 1"
        ),
        {"t": tenant, "i": world["item_id"]},
    )
    item_cost_id = uuid4()
    await db_session.execute(
        text(
            "INSERT INTO costing.item_cost (id, tenant_id, item_id, location_id, costing_method, qty_on_hand, "
            "value_base, avg_cost, status, cost_provisional) "
            "VALUES (:id, :t, :i, :l, 'AVERAGE', 9, 90, 10, 'CURRENT', false)"
        ),
        {"id": item_cost_id, "t": tenant, "i": world["item_id"], "l": world["location_id"]},
    )
    for seq, mt, qty, val in ((1, "IN", 10, 100), (2, "OUT", -1, -10)):
        await db_session.execute(
            text(
                "INSERT INTO costing.cost_ledger_entry (id, tenant_id, entry_seq, item_cost_id, "
                "inventory_transaction_line_id, movement_type, qty_delta, unit_cost, value_delta, "
                "costing_method, estimated, rounding_residual, effective_date) "
                "VALUES (:id, :t, :seq, :ic, :line, :mt, :qty, 10, :val, 'AVERAGE', false, false, :eff)"
            ),
            {"id": uuid4(), "t": tenant, "seq": seq, "ic": item_cost_id, "line": line_id,
             "mt": mt, "qty": qty, "val": val, "eff": date(2026, 11, 5)},
        )
    await db_session.execute(
        text(
            "INSERT INTO reporting.revenue_transaction (id, tenant_id, transaction_number, line_number, "
            "transaction_date, item_id, location_id, quantity_sold, sales_price, total_revenue, "
            "currency_code, external_ref) "
            "VALUES (:id, :t, :num, 1, '2026-11-06', :i, :l, 1, 30, 30, 'USD', 'JOB-REF')"
        ),
        {"id": uuid4(), "t": tenant, "num": f"JOB-SO-{uuid4().hex[:6]}", "i": world["item_id"], "l": world["location_id"]},
    )

    # Admin enqueue path creates the QUEUED run against the tenant's cloned definition.
    enqueued = await boundary.enqueue_job_run(
        db_session, tenant_id=tenant, name="reporting.refresh_views", run_key=f"job-refresh-{uuid4().hex}"
    )
    assert enqueued["status"] == "QUEUED"
    assert enqueued["deduplicated"] is False
    run_id = enqueued["job_run_id"]

    @asynccontextmanager
    async def _session_factory():
        yield db_session

    worker = JobWorker(session_factory=_session_factory)
    envelope = await worker.run_job(
        "reporting.refresh_views", tenant_id=str(tenant), payload={"concurrent": False},
        run_key=enqueued["run_key"],
    )
    assert envelope["status"] == "succeeded", envelope
    refreshed = {row["view_name"]: row["refreshed"] for row in envelope["result"]["views"]}
    assert refreshed["v_inventory_turnover_inputs"] is True
    assert refreshed["v_inventory_profitability_inputs"] is True

    # The external scheduler/worker completion writes the job_run finish (RESIDUAL §5); simulate it
    # so the reporting freshness projection (which reads the latest finished job run) is fresh.
    now = datetime.now(UTC)
    await db_session.execute(
        p.job_run.update().where(p.job_run.c.tenant_id == tenant, p.job_run.c.id == run_id)
        .values(status="SUCCEEDED", started_at=now, finished_at=now, result_summary=envelope["result"])
    )

    service = ReportService(db_session, tenant_id=str(tenant))
    for view in ("v_inventory_turnover_inputs", "v_inventory_profitability_inputs"):
        freshness = await service.get_freshness(view)
        assert freshness["degraded"] is False, freshness
        assert freshness["refresh_status"] == "SUCCEEDED", freshness
        assert freshness["last_refreshed_at"] is not None, freshness

    # The materialised /reports/turnover and /reports/profitability queries now return the seeded item.
    turnover = await service.query("v_inventory_turnover_inputs", filters={}, cursor=None, limit=100, fields=None)
    assert turnover.items, "turnover report returned no rows after refresh"
    assert str(turnover.items[0]["item_id"]) == str(world["item_id"])
    profitability = await service.query(
        "v_inventory_profitability_inputs", filters={}, cursor=None, limit=100, fields=None
    )
    assert profitability.items, "profitability report returned no rows after refresh"
    rows = [row for row in profitability.items if str(row["item_id"]) == str(world["item_id"])]
    assert rows, profitability.items
    assert any(float(row.get("revenue_base") or 0) == 30.0 for row in rows), rows
