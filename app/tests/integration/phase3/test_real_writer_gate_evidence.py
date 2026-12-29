"""F6 — committed real-writer evidence for the C-19 (WIP) and C-21 (cost version) gates.

Review 13 (F6): the 22-gate runner's C-19/C-21 positives were fixture-seeded direct SQL; the
real-writer paths passed their own suites but the "real-writer 22/22" smoke was ad-hoc/uncommitted.
This module closes that gap: on a **fresh disposable database migrated to head**, it drives the
real services (ManufacturingService + PostingPort for WIP; CostingService via the costing router for
cost versions), commits the data, then runs the read-only ``tools/phase3_checks.py`` CLI against the
same database for that tenant and asserts C-19 / C-21 pass with **non-zero** row metrics.

No direct gate-fixture seeding is used for the WIP/cost-version facts: all ledger rows, commitments,
events, cost versions, T-24 and cost entries are produced by the writers.

B1/M8: **both** tenants are checked with the **full 22-gate runner**. The WIP tenant is a complete
real-writer tenant. For the cost-version tenant the pre-existing ``_seed_on_hand`` helper seeds the
initial on-hand into ``costing.item_cost`` directly (no ledger receipt); to keep that synthetic
starting position internally cost-consistent for C-10, this test adds the matching initial ``IN``
cost-ledger entry (qty 10 @ 5, period = the T-24 posting period) after the real version/T-24 flow;
the cost versions, standard-cost rows, T-24 revaluation document and REVALUE entry are all produced
by the real costing writers. The 22/22 real-writer evidence for ledger-shaped tenants (serial-only,
lot, transfer-order, import) is in ``test_real_writer_gate_matrix.py``.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from datetime import date
from typing import Any

import httpx
import pytest
from sqlalchemy import text

from app.tests.integration.phase3._helpers import create_temp_db, drop_temp_db, run_alembic, run_tool

pytestmark = pytest.mark.integration


async def _gate_report(dsn: str, tenant: Any, checks: str | None = None) -> dict[str, Any]:
    args = ["--json", "--tenant", str(tenant)]
    if checks is not None:
        args += ["--checks", checks]
    proc = run_tool(dsn, *args)
    assert proc.returncode in (0, 1), proc.stderr
    report = json.loads(proc.stdout)
    assert proc.returncode == 0, report["summary"]
    if checks is None:
        summary = report["summary"]
        assert summary["selected"] == 22 and summary["gates"] == 22
        assert summary["gates_passed"] == 22 and summary["gates_failed"] == 0
        assert summary["gate_failures"] == [] and summary["gate_violations"] == 0
    return report


def _check(report: dict[str, Any], check_id: str) -> dict[str, Any]:
    return next(row for row in report["checks"] if row["id"] == check_id)


def _component(check: dict[str, Any], name: str) -> dict[str, Any]:
    return next(row for row in check["components"] if row["name"] == name)


async def test_real_writer_evidence_c19_wip_and_c21_cost_version() -> None:
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from app.tests.integration.phase3._helpers import resolve_test_dsn

    base_dsn = resolve_test_dsn()
    assert base_dsn, "PHASE3_CHECKS_TEST_DSN / TEST_DATABASE_URL required"
    db_name, url = await create_temp_db(base_dsn, prefix="inv_p3_f6_rw")
    engine = None
    try:
        up = run_alembic(url, "upgrade", "head")
        assert up.returncode == 0, up.stdout + up.stderr
        async_url = url.replace("postgresql://", "postgresql+asyncpg://", 1)
        engine = create_async_engine(async_url)
        Session = async_sessionmaker(engine, expire_on_commit=False)

        # ---------------------------------------------------------------- C-19: WIP real writer
        # The existing real-ledger WIP helpers are reused; only the session differs (a committed
        # temp-DB session instead of the rollback-isolated test session).
        from app.tests.integration.manufacturing.test_wip_close_real_ledger import (
            _live,
            _run_wip_flow,
            _seed_component_stock,
        )

        async with Session() as session:
            async with await _live(session) as live:
                await _seed_component_stock(live)
                wip = await _run_wip_flow(live, value_issued="100", value_completed="40")
                closed = await live.client.post(
                    f"/api/v1/work-orders/{wip['work_order_id']}/close", json={}, headers=live.headers
                )
                assert closed.status_code == 200, closed.text
                wip_tenant = live.world["tenant_id"]
            await session.commit()

        # Full 22-gate run on the real-writer WIP tenant (B1/M8: not just C-19).
        report = await _gate_report(url, wip_tenant)
        c19 = _check(report, "C-19")
        assert c19["status"] == "PASS"
        close_comp = _component(c19, "wip_close_t19_transaction")
        assert close_comp["violations"] == 0
        assert close_comp["metrics"]["close_txns_checked"] >= 1, close_comp["metrics"]
        line_comp = _component(c19, "wip_close_t19_line_shape")
        assert line_comp["violations"] == 0 and line_comp["metrics"]["close_txns_with_txn"] >= 1
        # The T-19 was produced by the real close writer, not a gate fixture.
        assert _component(c19, "wip_close_t19_transaction")["metrics"]["missing_txn"] == 0

        # ---------------------------------------------------------------- C-21: cost versions
        from fastapi import FastAPI

        from app.api.deps import Principal, get_current_principal, get_db
        from app.api.errors import install_error_handlers
        from app.api.routers.costing import router as costing_router
        from app.tests.integration.costing.conftest import ALL_COSTING_SCOPES, create_category, seeded
        from app.tests.integration.costing.test_cost_versions import (
            _create_version,
            _plan,
            _seed_on_hand,
            _standard_item,
        )

        async with Session() as session:
            world = await getattr(seeded, "__wrapped__", seeded)(session)
            tenant = world["tenant_id"]
            principal = Principal(
                identity_id=str(uuid.uuid4()),
                app_user_id=str(uuid.uuid4()),
                tenant_id=str(tenant),
                token_version=0,
                scopes=ALL_COSTING_SCOPES,
            )
            application = FastAPI()
            install_error_handlers(application)
            application.include_router(costing_router)

            async def _override_db() -> AsyncIterator[Any]:
                yield session

            application.dependency_overrides[get_db] = _override_db
            application.dependency_overrides[get_current_principal] = lambda: principal
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=application), base_url="http://testserver"
            ) as client:
                material = await create_category(client, code="MATERIAL")
                item_id = await _standard_item(session)
                await _seed_on_hand(session, item_id)
                v1 = await _create_version(client, "F6V2026")
                await _plan(
                    client,
                    v1,
                    [{"item_id": str(item_id), "cost_category_id": material["id"], "unit_cost": "5"}],
                )
                first = await client.post(f"/api/v1/cost-versions/{v1}/activate", headers=_idem())
                assert first.status_code == 200, first.text
                v2 = await _create_version(client, "F6V2027", effective_from=date.today().isoformat())
                await _plan(
                    client,
                    v2,
                    [{"item_id": str(item_id), "cost_category_id": material["id"], "unit_cost": "6"}],
                )
                second = await client.post(f"/api/v1/cost-versions/{v2}/activate", headers=_idem())
                assert second.status_code == 200, second.text
                assert second.json()["status"] == "ACTIVE"
                assert second.json()["revaluation_transaction_id"] is not None
                tenant = world["tenant_id"]
                # C-10 coherence for the synthetic starting position: the pre-existing helper seeded
                # item_cost 10 @ 5 directly (no receipt). Add the matching initial IN cost-ledger
                # entry (period = the real T-24 posting period, same effective date) so the cost
                # journal explains the seeded on-hand; versions/T-24/REVALUE are real writers.
                t24_period = (
                    await session.execute(
                        text(
                            "SELECT fiscal_period_id, transaction_date FROM inventory_ledger.inventory_transaction "
                            "WHERE tenant_id = :t AND transaction_type = 'T-24' ORDER BY created_at DESC LIMIT 1"
                        ),
                        {"t": tenant},
                    )
                ).mappings().one()
                item_cost_id = (
                    await session.execute(
                        text("SELECT id FROM costing.item_cost WHERE tenant_id = :t AND item_id = :i"),
                        {"t": tenant, "i": item_id},
                    )
                ).scalar_one()
                await session.execute(
                    text(
                        "INSERT INTO costing.cost_ledger_entry "
                        "(tenant_id, id, entry_seq, item_cost_id, movement_type, qty_delta, unit_cost, value_delta, "
                        " costing_method, effective_date, fiscal_period_id) "
                        "VALUES (:t, :id, (SELECT COALESCE(MAX(entry_seq), 0) + 1 FROM costing.cost_ledger_entry WHERE tenant_id = :t), "
                        "        :ic, 'IN', 10, 5, 50, 'STANDARD', :d, :fp)"
                    ),
                    {
                        "t": tenant,
                        "id": uuid.uuid4(),
                        "ic": item_cost_id,
                        "d": t24_period["transaction_date"],
                        "fp": t24_period["fiscal_period_id"],
                    },
                )
            await session.commit()

        # Full 22-gate run on the real-writer cost-version tenant (see module docstring for the
        # seeded initial IN cost-ledger entry that reconciles the pre-existing item_cost seed).
        report = await _gate_report(url, tenant)
        c21 = _check(report, "C-21")
        assert c21["status"] == "PASS"
        versions = _component(c21, "active_cost_version_uniqueness")["metrics"]
        assert versions["versions_checked"] >= 2, versions
        assert versions["active_versions"] == 1, versions
        assert versions["superseded_versions"] >= 1, versions
        reval = _component(c21, "standard_change_revaluation_chain")["metrics"]
        assert reval["revaluations_checked"] >= 1, reval
        events = _component(c21, "standard_cost_revalued_events")["metrics"]
        assert events["standard_cost_revalued_events"] >= 2, events
    finally:
        if engine is not None:
            await engine.dispose()
        try:
            await drop_temp_db(base_dsn, db_name)
        except Exception:  # pragma: no cover - defensive cleanup
            pass


def _idem() -> dict[str, str]:
    return {"Idempotency-Key": uuid.uuid4().hex}

