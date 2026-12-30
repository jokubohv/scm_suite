"""BUG-046 regression: materialized report freshness only counts SUCCEEDED refreshes and degrades.

Covers: UNKNOWN/no runs, QUEUED-only, RUNNING-only, CANCELLED, FAILED, SUCCEEDED, SUCCEEDED followed by
CANCELLED/FAILED, stale SUCCEEDED (> 900 s), fresh SUCCEEDED, latest-attempt status ordering
(`created_at DESC, id DESC`), latest-finished-outcome degradation, and non-materialized views
(always degraded=false / max_staleness_seconds=0). Also checks the HTTP freshness payload via
`/api/v1/reports/turnover` and `/api/v1/reports`.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import pytest

from app.core.models import platform as p
from app.modules.reporting.service import MATERIALIZED_MAX_STALENESS_SECONDS, ReportService

pytestmark = pytest.mark.integration

MATERIALIZED = "v_inventory_turnover_inputs"
PLAIN = "v_stock_ledger"


async def _seed_job_history(db_session: Any) -> tuple[Any, Any]:
    tenant = uuid4()
    await db_session.execute(
        p.tenant.insert().values(
            id=tenant,
            tenant_id=tenant,
            code=f"FR-{tenant.hex[:12]}",
            name="Freshness Tenant",
            base_currency_code="USD",
            timezone="UTC",
            status="ACTIVE",
            negative_inventory_policy="ALLOW",
            rounding_mode="PER_MOVEMENT",
            retention_ledger_years=7,
            settings={},
            version=1,
        )
    )
    definition = uuid4()
    await db_session.execute(
        p.job_definition.insert().values(
            id=definition,
            tenant_id=tenant,
            name="reporting.refresh_views",
            queue="default",
            handler="reporting.refresh_views",
            is_enabled=True,
            version=1,
        )
    )
    await db_session.flush()
    return tenant, definition


async def _insert_run(
    db_session: Any,
    tenant: Any,
    definition: Any,
    *,
    status: str,
    created_at: datetime,
    finished_at: datetime | None = None,
    started_at: datetime | None = None,
) -> None:
    await db_session.execute(
        p.job_run.insert().values(
            id=uuid4(),
            tenant_id=tenant,
            job_definition_id=definition,
            run_key=uuid4().hex,
            status=status,
            created_at=created_at,
            updated_at=created_at,
            started_at=started_at,
            finished_at=finished_at,
        )
    )
    await db_session.flush()


async def test_unknown_no_runs_materialized_is_degraded(db_session: Any) -> None:
    tenant, _ = await _seed_job_history(db_session)
    service = ReportService(db_session, tenant_id=str(tenant))

    freshness = await service.get_freshness(MATERIALIZED)
    assert freshness == {
        "view_name": MATERIALIZED,
        "materialized": True,
        "last_refreshed_at": None,
        "refresh_status": "UNKNOWN",
        "max_staleness_seconds": MATERIALIZED_MAX_STALENESS_SECONDS,
        "degraded": True,
    }

    plain = await service.get_freshness(PLAIN)
    assert plain["materialized"] is False
    assert plain["refresh_status"] == "UNKNOWN"
    assert plain["last_refreshed_at"] is None
    assert plain["max_staleness_seconds"] == 0
    assert plain["degraded"] is False


async def test_queued_only_and_running_only_are_degraded_without_refresh_time(db_session: Any) -> None:
    tenant, definition = await _seed_job_history(db_session)
    now = datetime.now(UTC)
    await _insert_run(db_session, tenant, definition, status="QUEUED", created_at=now - timedelta(seconds=30))
    service = ReportService(db_session, tenant_id=str(tenant))

    queued = await service.get_freshness(MATERIALIZED)
    assert queued["refresh_status"] == "QUEUED"
    assert queued["last_refreshed_at"] is None
    assert queued["degraded"] is True

    await _insert_run(
        db_session, tenant, definition, status="RUNNING",
        created_at=now - timedelta(seconds=10), started_at=now - timedelta(seconds=9),
    )
    running = await service.get_freshness(MATERIALIZED)
    assert running["refresh_status"] == "RUNNING"
    assert running["last_refreshed_at"] is None
    assert running["degraded"] is True


async def test_cancelled_only_never_reports_cancel_time_as_last_refreshed(db_session: Any) -> None:
    """The production repro: cancel_job_run sets CANCELLED + finished_at without running the refresh."""
    tenant, definition = await _seed_job_history(db_session)
    now = datetime.now(UTC)
    await _insert_run(
        db_session, tenant, definition, status="CANCELLED",
        created_at=now - timedelta(seconds=5), finished_at=now - timedelta(seconds=4),
    )
    service = ReportService(db_session, tenant_id=str(tenant))

    freshness = await service.get_freshness(MATERIALIZED)
    assert freshness["refresh_status"] == "CANCELLED"
    assert freshness["last_refreshed_at"] is None
    assert freshness["degraded"] is True


async def test_failed_only_is_degraded_without_refresh_time(db_session: Any) -> None:
    tenant, definition = await _seed_job_history(db_session)
    now = datetime.now(UTC)
    await _insert_run(
        db_session, tenant, definition, status="FAILED",
        created_at=now - timedelta(seconds=5), started_at=now - timedelta(seconds=5),
        finished_at=now - timedelta(seconds=4),
    )
    service = ReportService(db_session, tenant_id=str(tenant))

    freshness = await service.get_freshness(MATERIALIZED)
    assert freshness["refresh_status"] == "FAILED"
    assert freshness["last_refreshed_at"] is None
    assert freshness["degraded"] is True


async def test_fresh_succeeded_run_is_not_degraded_and_reports_finished_at(db_session: Any) -> None:
    tenant, definition = await _seed_job_history(db_session)
    now = datetime.now(UTC)
    finished = now - timedelta(seconds=60)
    await _insert_run(
        db_session, tenant, definition, status="SUCCEEDED",
        created_at=finished - timedelta(seconds=2), started_at=finished - timedelta(seconds=2),
        finished_at=finished,
    )
    service = ReportService(db_session, tenant_id=str(tenant))

    freshness = await service.get_freshness(MATERIALIZED)
    assert freshness["refresh_status"] == "SUCCEEDED"
    assert freshness["last_refreshed_at"] == finished.isoformat()
    assert freshness["max_staleness_seconds"] == 900
    assert freshness["degraded"] is False


async def test_stale_succeeded_run_is_degraded_but_keeps_last_refreshed_at(db_session: Any) -> None:
    tenant, definition = await _seed_job_history(db_session)
    now = datetime.now(UTC)
    finished = now - timedelta(seconds=MATERIALIZED_MAX_STALENESS_SECONDS + 60)
    await _insert_run(
        db_session, tenant, definition, status="SUCCEEDED",
        created_at=finished - timedelta(seconds=2), started_at=finished - timedelta(seconds=2),
        finished_at=finished,
    )
    service = ReportService(db_session, tenant_id=str(tenant))

    freshness = await service.get_freshness(MATERIALIZED)
    assert freshness["refresh_status"] == "SUCCEEDED"
    assert freshness["last_refreshed_at"] == finished.isoformat()
    assert freshness["degraded"] is True


@pytest.mark.parametrize("later_status", ["CANCELLED", "FAILED"])
async def test_success_then_failed_or_cancelled_keeps_success_time_and_degrades(
    db_session: Any, later_status: str
) -> None:
    tenant, definition = await _seed_job_history(db_session)
    now = datetime.now(UTC)
    success_at = now - timedelta(minutes=3)
    later_at = now - timedelta(seconds=30)
    await _insert_run(
        db_session, tenant, definition, status="SUCCEEDED",
        created_at=success_at - timedelta(seconds=2), started_at=success_at - timedelta(seconds=2),
        finished_at=success_at,
    )
    await _insert_run(
        db_session, tenant, definition, status=later_status,
        created_at=later_at - timedelta(seconds=2), started_at=later_at - timedelta(seconds=2),
        finished_at=later_at,
    )
    service = ReportService(db_session, tenant_id=str(tenant))

    freshness = await service.get_freshness(MATERIALIZED)
    assert freshness["refresh_status"] == later_status
    assert freshness["last_refreshed_at"] == success_at.isoformat()
    assert freshness["degraded"] is True


async def test_newer_queued_retry_reports_queued_and_stays_degraded_after_failure(db_session: Any) -> None:
    """Latest-attempt status reports the retry, while the latest finished FAILED outcome stays degraded."""
    tenant, definition = await _seed_job_history(db_session)
    now = datetime.now(UTC)
    failed_at = now - timedelta(seconds=90)
    await _insert_run(
        db_session, tenant, definition, status="FAILED",
        created_at=failed_at - timedelta(seconds=2), started_at=failed_at - timedelta(seconds=2),
        finished_at=failed_at,
    )
    await _insert_run(
        db_session, tenant, definition, status="QUEUED",
        created_at=now - timedelta(seconds=5),
    )
    service = ReportService(db_session, tenant_id=str(tenant))

    freshness = await service.get_freshness(MATERIALIZED)
    assert freshness["refresh_status"] == "QUEUED"
    assert freshness["last_refreshed_at"] is None
    assert freshness["degraded"] is True


@pytest.mark.parametrize("retry_status", ["QUEUED", "RUNNING"])
async def test_newer_unfinished_retry_after_fresh_success_reports_retry_and_stays_fresh(
    db_session: Any, retry_status: str
) -> None:
    tenant, definition = await _seed_job_history(db_session)
    now = datetime.now(UTC)
    success_at = now - timedelta(seconds=60)
    await _insert_run(
        db_session, tenant, definition, status="SUCCEEDED",
        created_at=success_at - timedelta(seconds=2), started_at=success_at - timedelta(seconds=2),
        finished_at=success_at,
    )
    await _insert_run(
        db_session, tenant, definition, status=retry_status,
        created_at=now - timedelta(seconds=5),
        started_at=now - timedelta(seconds=4) if retry_status == "RUNNING" else None,
    )
    service = ReportService(db_session, tenant_id=str(tenant))

    freshness = await service.get_freshness(MATERIALIZED)
    assert freshness["refresh_status"] == retry_status
    assert freshness["last_refreshed_at"] == success_at.isoformat()
    assert freshness["degraded"] is False


async def test_queued_retry_after_newer_cancelled_run_reports_queued_but_degrades(db_session: Any) -> None:
    tenant, definition = await _seed_job_history(db_session)
    now = datetime.now(UTC)
    success_at = now - timedelta(minutes=3)
    cancelled_at = now - timedelta(seconds=40)
    await _insert_run(
        db_session, tenant, definition, status="SUCCEEDED",
        created_at=success_at - timedelta(seconds=2), started_at=success_at - timedelta(seconds=2),
        finished_at=success_at,
    )
    await _insert_run(
        db_session, tenant, definition, status="CANCELLED",
        created_at=cancelled_at - timedelta(seconds=2), finished_at=cancelled_at,
    )
    await _insert_run(
        db_session, tenant, definition, status="QUEUED",
        created_at=now - timedelta(seconds=5),
    )
    service = ReportService(db_session, tenant_id=str(tenant))

    freshness = await service.get_freshness(MATERIALIZED)
    assert freshness["refresh_status"] == "QUEUED"
    assert freshness["last_refreshed_at"] == success_at.isoformat()
    assert freshness["degraded"] is True


async def test_non_materialized_view_never_degrades_even_with_failed_latest_run(db_session: Any) -> None:
    tenant, definition = await _seed_job_history(db_session)
    now = datetime.now(UTC)
    stale_success = now - timedelta(hours=5)
    await _insert_run(
        db_session, tenant, definition, status="SUCCEEDED",
        created_at=stale_success - timedelta(seconds=2), started_at=stale_success - timedelta(seconds=2),
        finished_at=stale_success,
    )
    await _insert_run(
        db_session, tenant, definition, status="CANCELLED",
        created_at=now - timedelta(seconds=10), finished_at=now - timedelta(seconds=9),
    )
    service = ReportService(db_session, tenant_id=str(tenant))

    freshness = await service.get_freshness(PLAIN)
    assert freshness["materialized"] is False
    assert freshness["refresh_status"] == "CANCELLED"
    assert freshness["last_refreshed_at"] == stale_success.isoformat()
    assert freshness["max_staleness_seconds"] == 0
    assert freshness["degraded"] is False


async def test_http_turnover_and_catalogue_expose_degraded_freshness(
    db_session: Any, reporting_client_for: Any
) -> None:
    tenant, definition = await _seed_job_history(db_session)
    now = datetime.now(UTC)
    success_at = now - timedelta(minutes=2)
    await _insert_run(
        db_session, tenant, definition, status="SUCCEEDED",
        created_at=success_at - timedelta(seconds=2), started_at=success_at - timedelta(seconds=2),
        finished_at=success_at,
    )

    async with reporting_client_for(tenant_id=str(tenant)) as client:
        fresh = await client.get("/api/v1/reports/turnover")
        assert fresh.status_code == 200, fresh.text
        freshness = fresh.json()["freshness"]
        assert freshness["view_name"] == MATERIALIZED
        assert freshness["materialized"] is True
        assert freshness["refresh_status"] == "SUCCEEDED"
        assert freshness["last_refreshed_at"] == success_at.isoformat()
        assert freshness["max_staleness_seconds"] == 900
        assert freshness["degraded"] is False

        # A never-executed CANCELLED run must neither become last_refreshed_at nor clear degraded.
        await _insert_run(
            db_session, tenant, definition, status="CANCELLED",
            created_at=now - timedelta(seconds=5), finished_at=now - timedelta(seconds=4),
        )
        degraded = await client.get("/api/v1/reports/turnover")
        assert degraded.status_code == 200, degraded.text
        body = degraded.json()["freshness"]
        assert body["refresh_status"] == "CANCELLED"
        assert body["last_refreshed_at"] == success_at.isoformat()
        assert body["degraded"] is True

        catalogue = await client.get("/api/v1/reports")
        assert catalogue.status_code == 200, catalogue.text
        items = {row["view_name"]: row for row in catalogue.json()["items"]}
        assert items[MATERIALIZED]["freshness"]["degraded"] is True
        assert items[MATERIALIZED]["freshness"]["refresh_status"] == "CANCELLED"
        assert items[MATERIALIZED]["freshness"]["last_refreshed_at"] == success_at.isoformat()
        assert items[PLAIN]["freshness"]["degraded"] is False
        assert items[PLAIN]["freshness"]["max_staleness_seconds"] == 0
