"""Live-DB integration tests for the external job scheduler/dispatcher (T90).

Covers queued-run dispatch + reporting materialization/freshness, cron due-window dedupe and
eligibility, retries/timeouts/max_attempts, cancellation before and during a run (rollback +
preserved CANCELLED), stale-RUNNING recovery vs. a live lease, multi-dispatcher exclusivity,
singleton deferral/requeue, noop/skipped mapping, unknown handlers, stale QUEUED expiry, allowlist
scoping, graceful-shutdown requeue, and honest refresh failure handling.

All rows are created under random test tenants and removed in the harness fixture cleanup, so the
shared implementation database is left unchanged.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.core.jobs import JOB_SPECS, JobKind, JobSpec
from app.core.repositories import boundary
from app.modules.reporting.service import ReportService
from app.worker import JobWorker
from app.workers.cron import cron_run_key
from app.workers.scheduler import Scheduler, SchedulerConfig

pytestmark = pytest.mark.integration

SYSTEM_TENANT_ID = uuid.UUID("00000000-0000-0000-0000-000000000000")


def _dt(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC)


def _config(**overrides: Any) -> SchedulerConfig:
    defaults: dict[str, Any] = {
        "poll_interval_seconds": 0.05,
        "concurrency": 4,
        "cron_lookback_seconds": 60.0,
        "stale_min_age_seconds": 15.0,
        "max_queued_age_seconds": 86400.0,
        "cancel_poll_seconds": 0.05,
        "shutdown_grace_seconds": 5.0,
        "heartbeat_file": "/tmp/scm-scheduler-test.heartbeat",
    }
    defaults.update(overrides)
    return SchedulerConfig(**defaults)


def _register(monkeypatch: pytest.MonkeyPatch, name: str, handler: Any, **kwargs: Any) -> None:
    spec = JobSpec(
        name=name,
        handler=handler,
        kind=kwargs.pop("kind", JobKind.SWEEP),
        description="scheduler test handler",
        feature_set="TEST",
        **kwargs,
    )
    monkeypatch.setitem(JOB_SPECS, name, spec)


class Harness:
    def __init__(self, engine: Any) -> None:
        self.engine = engine
        self.factory = async_sessionmaker(engine, expire_on_commit=False)
        self.tenants: list[uuid.UUID] = []
        self.schedulers: list[Scheduler] = []
        self._counter = 0

    async def create_tenant(self, *, status: str = "ACTIVE") -> uuid.UUID:
        self._counter += 1
        tenant_id = uuid.uuid4()
        async with self.factory() as session:
            await session.execute(
                text(
                    "INSERT INTO platform.tenant (id, tenant_id, code, name, base_currency_code, timezone, "
                    " status, negative_inventory_policy, rounding_mode, retention_ledger_years, settings, "
                    " version, created_at, updated_at) "
                    "VALUES (:id, :id, :code, :name, 'USD', 'UTC', :status, 'ALLOW', 'PER_MOVEMENT', 7, "
                    " '{}'::jsonb, 1, now(), now())"
                ),
                {
                    "id": tenant_id,
                    "code": f"SCH-{tenant_id.hex[:10].upper()}",
                    "name": f"Scheduler test tenant {self._counter}",
                    "status": status,
                },
            )
            await session.commit()
        self.tenants.append(tenant_id)
        return tenant_id

    async def create_definition(
        self,
        tenant_id: uuid.UUID,
        name: str,
        *,
        cron_expr: str | None = None,
        handler: str | None = None,
        queue: str = "default",
        timeout_seconds: int = 60,
        max_attempts: int = 3,
        singleton: bool = True,
        is_enabled: bool = True,
    ) -> uuid.UUID:
        definition_id = uuid.uuid4()
        async with self.factory() as session:
            await session.execute(
                text(
                    "INSERT INTO platform.job_definition (id, tenant_id, name, queue, handler, cron_expr, "
                    " timeout_seconds, max_attempts, singleton, is_enabled, version, created_at, updated_at) "
                    "VALUES (:id, :tid, :name, :queue, :handler, :cron, :timeout, :maxa, :singleton, "
                    " :enabled, 1, now(), now())"
                ),
                {
                    "id": definition_id,
                    "tid": tenant_id,
                    "name": name,
                    "queue": queue,
                    "handler": handler or name,
                    "cron": cron_expr,
                    "timeout": timeout_seconds,
                    "maxa": max_attempts,
                    "singleton": singleton,
                    "enabled": is_enabled,
                },
            )
            await session.commit()
        return definition_id

    async def enqueue_run(
        self,
        tenant_id: uuid.UUID,
        definition_id: uuid.UUID,
        *,
        run_key: str | None = None,
        status: str = "QUEUED",
        attempt: int = 1,
        cursor: dict[str, Any] | None = None,
        created_at: datetime | None = None,
        started_at: datetime | None = None,
        finished_at: datetime | None = None,
        error: str | None = None,
        result_summary: dict[str, Any] | None = None,
    ) -> uuid.UUID:
        run_id = uuid.uuid4()
        now = datetime.now(UTC)
        created = created_at or now
        async with self.factory() as session:
            await session.execute(
                text(
                    "INSERT INTO platform.job_run (id, tenant_id, job_definition_id, run_key, status, attempt, "
                    " started_at, finished_at, cursor, result_summary, error, correlation_id, version, "
                    " created_at, updated_at) "
                    "VALUES (:id, :tid, :did, :run_key, :status, :attempt, :started_at, :finished_at, "
                    " CAST(:cursor AS jsonb), CAST(:summary AS jsonb), :error, :corr, 1, :created_at, :created_at)"
                ),
                {
                    "id": run_id,
                    "tid": tenant_id,
                    "did": definition_id,
                    "run_key": run_key or f"test-{run_id.hex}",
                    "status": status,
                    "attempt": attempt,
                    "started_at": started_at,
                    "finished_at": finished_at,
                    "cursor": json.dumps(cursor) if cursor is not None else None,
                    "summary": json.dumps(result_summary) if result_summary is not None else None,
                    "error": error,
                    "corr": uuid.uuid4(),
                    "created_at": created,
                },
            )
            await session.commit()
        return run_id

    async def fetch_run(self, run_id: uuid.UUID) -> dict[str, Any] | None:
        async with self.factory() as session:
            row = (
                await session.execute(
                    text("SELECT * FROM platform.job_run WHERE id = :id"), {"id": run_id}
                )
            ).mappings().first()
            return dict(row) if row else None

    async def fetch_runs(self, tenant_id: uuid.UUID) -> list[dict[str, Any]]:
        async with self.factory() as session:
            rows = (
                await session.execute(
                    text(
                        "SELECT * FROM platform.job_run WHERE tenant_id = :tid "
                        "ORDER BY created_at, id"
                    ),
                    {"tid": tenant_id},
                )
            ).mappings().all()
            return [dict(row) for row in rows]

    def make_scheduler(
        self,
        *,
        config: SchedulerConfig | None = None,
        handler_worker: JobWorker | None = None,
        allowlist: tuple[str, ...] | None = None,
        clock: Any = None,
        elevated_worker: JobWorker | None = None,
    ) -> Scheduler:
        if allowlist is None:
            allowlist = tuple(str(tid) for tid in self.tenants)
        cfg = replace(config or _config(), tenant_allowlist=tuple(allowlist))
        scheduler = Scheduler(
            config=cfg,
            control_factory=self.factory,
            handler_worker=handler_worker or JobWorker(session_factory=self.factory),
            elevated_worker=elevated_worker,
            clock=clock,
            control_mode="privileged",
        )
        self.schedulers.append(scheduler)
        return scheduler

    async def cleanup(self) -> None:
        for scheduler in self.schedulers:
            try:
                await scheduler.aclose()
            except Exception:  # noqa: BLE001
                pass
        if not self.tenants:
            return
        async with self.factory() as session:
            for tenant_id in self.tenants:
                for statement in (
                    "DELETE FROM platform.job_run WHERE tenant_id = :t",
                    "DELETE FROM platform.job_definition WHERE tenant_id = :t",
                    "DELETE FROM platform.tenant_setting WHERE tenant_id = :t",
                    "DELETE FROM platform.feature_flag WHERE tenant_id = :t",
                    "DELETE FROM platform.tenant WHERE id = :t",
                ):
                    await session.execute(text(statement), {"t": tenant_id})
            await session.commit()


@pytest.fixture()
async def harness(db_engine: Any):
    h = Harness(db_engine)
    try:
        yield h
    finally:
        await h.cleanup()


# --------------------------------------------------------------------------- dispatch + freshness
async def test_dispatch_reporting_refresh_views_updates_run_and_freshness(harness: Harness) -> None:
    tenant = await harness.create_tenant()
    definition = await harness.create_definition(
        tenant, "reporting.refresh_views", timeout_seconds=120, max_attempts=2
    )
    # Real admin enqueue path (boundary.enqueue_job_run) on a committed session.
    async with harness.factory() as session:
        enqueued = await boundary.enqueue_job_run(
            session, tenant_id=tenant, name="reporting.refresh_views", run_key=f"manual-{uuid.uuid4().hex}"
        )
        await session.commit()
    assert enqueued["status"] == "QUEUED" and enqueued["deduplicated"] is False
    run_id = uuid.UUID(enqueued["job_run_id"])
    scheduler = harness.make_scheduler()

    summary = await scheduler.run_once()
    assert summary["claimed"] == 1, summary
    assert summary["outcomes"] == {"succeeded": 1}, summary
    assert summary["errors"] == 0

    run = await harness.fetch_run(run_id)
    assert run is not None
    assert run["status"] == "SUCCEEDED"
    assert run["attempt"] == 1
    assert run["started_at"] is not None and run["finished_at"] is not None
    assert run["finished_at"] >= run["started_at"]
    assert run["error"] is None
    assert run["job_definition_id"] == definition
    result_summary = run["result_summary"]
    assert result_summary["status"] == "succeeded"
    assert result_summary["attempts"] == 1
    assert result_summary["result"]["refreshed"] == 5
    views = result_summary["result"]["views"]
    assert len(views) == 5 and all(row["refreshed"] is True for row in views), views

    async with harness.factory() as session:
        freshness = await ReportService(session, tenant_id=str(tenant)).get_freshness(
            "v_inventory_turnover_inputs"
        )
    assert freshness["refresh_status"] == "SUCCEEDED", freshness
    assert freshness["degraded"] is False, freshness
    assert freshness["last_refreshed_at"] is not None
    assert _dt(freshness["last_refreshed_at"]) == run["finished_at"]

    # Second tick: nothing queued, nothing pre-created, freshness stays SUCCEEDED.
    second = await scheduler.run_once()
    assert second["claimed"] == 0 and second["cron_enqueued"] == 0, second
    runs = await harness.fetch_runs(tenant)
    assert len(runs) == 1
    async with harness.factory() as session:
        freshness = await ReportService(session, tenant_id=str(tenant)).get_freshness(
            "v_inventory_turnover_inputs"
        )
    assert freshness["refresh_status"] == "SUCCEEDED" and freshness["degraded"] is False


async def test_cron_end_to_end_runs_once_per_window_and_no_future_rows(harness: Harness) -> None:
    tenant = await harness.create_tenant()
    definition = await harness.create_definition(tenant, "reporting.refresh_views", cron_expr="* * * * *")
    now = datetime.now(UTC)
    scheduler = harness.make_scheduler()

    summary = await scheduler.run_once(now=now)
    assert summary["cron_enqueued"] == 1, summary
    assert summary["claimed"] == 1, summary
    assert summary["outcomes"] == {"succeeded": 1}, summary

    runs = await harness.fetch_runs(tenant)
    assert len(runs) == 1, "scheduler must not pre-create future cron runs"
    run = runs[0]
    fire = now.replace(second=0, microsecond=0)
    assert run["run_key"] == cron_run_key("reporting.refresh_views", fire)
    assert run["status"] == "SUCCEEDED"
    assert run["job_definition_id"] == definition
    assert run["finished_at"] is not None
    assert abs((run["finished_at"] - datetime.now(UTC)).total_seconds()) < 30

    async with harness.factory() as session:
        freshness = await ReportService(session, tenant_id=str(tenant)).get_freshness(
            "v_inventory_turnover_inputs"
        )
    assert freshness["refresh_status"] == "SUCCEEDED", freshness
    assert freshness["degraded"] is False, freshness

    # Same window: no duplicate run, no new QUEUED row masking the success.
    again = await scheduler.run_once(now=now)
    assert again["cron_enqueued"] == 0 and again["claimed"] == 0, again
    runs = await harness.fetch_runs(tenant)
    assert len(runs) == 1 and runs[0]["status"] == "SUCCEEDED"
    async with harness.factory() as session:
        freshness = await ReportService(session, tenant_id=str(tenant)).get_freshness(
            "v_inventory_turnover_inputs"
        )
    assert freshness["refresh_status"] == "SUCCEEDED" and freshness["degraded"] is False


# --------------------------------------------------------------------------- cron scheduling ------
async def test_cron_due_windows_dedupe_and_run_key_buckets(harness: Harness) -> None:
    tenant = await harness.create_tenant()
    definition = await harness.create_definition(
        tenant, "reporting.refresh_views", cron_expr="*/5 * * * *"
    )
    scheduler = harness.make_scheduler()

    at_1200 = _dt("2026-12-30T12:00:20Z")
    first = await scheduler.schedule_due_runs(at_1200)
    assert len(first) == 1
    assert first[0]["run_key"] == "cron:reporting.refresh_views:2026-12-30T12:00:00Z"
    assert first[0]["tenant_id"] == str(tenant)

    # Same window a second/third time (restart/replica): unique run_key dedupe.
    assert await scheduler.schedule_due_runs(at_1200) == []
    assert await scheduler.schedule_due_runs(_dt("2026-12-30T12:00:59Z")) == []
    # Window between fires: nothing due.
    assert await scheduler.schedule_due_runs(_dt("2026-12-30T12:01:00Z")) == []
    assert await scheduler.schedule_due_runs(_dt("2026-12-30T12:04:59Z")) == []
    # Next 5-minute fire creates a distinct bucket.
    third = await scheduler.schedule_due_runs(_dt("2026-12-30T12:05:00Z"))
    assert len(third) == 1
    assert third[0]["run_key"] == "cron:reporting.refresh_views:2026-12-30T12:05:00Z"

    runs = await harness.fetch_runs(tenant)
    assert [run["run_key"] for run in runs] == [
        "cron:reporting.refresh_views:2026-12-30T12:00:00Z",
        "cron:reporting.refresh_views:2026-12-30T12:05:00Z",
    ]
    assert all(run["status"] == "QUEUED" and run["attempt"] == 1 for run in runs)
    assert all(run["cursor"] is None for run in runs)
    assert all(run["job_definition_id"] == definition for run in runs)

    # Bounded lookback: restarting at 12:20 does not backfill the missed 12:00-12:15 windows.
    later = await scheduler.schedule_due_runs(_dt("2026-12-30T12:20:30Z"))
    assert [row["run_key"] for row in later] == ["cron:reporting.refresh_views:2026-12-30T12:20:00Z"]


async def test_cron_six_field_seconds_and_lookback_boundary(harness: Harness) -> None:
    tenant = await harness.create_tenant()
    await harness.create_definition(
        tenant, "pricing.apply_effective_updates", cron_expr="*/60 * * * * *"
    )
    scheduler = harness.make_scheduler()

    due = await scheduler.schedule_due_runs(_dt("2026-12-30T22:50:15Z"))
    assert [row["run_key"] for row in due] == [
        "cron:pricing.apply_effective_updates:2026-12-30T22:50:00Z"
    ]
    # 15s later, same bucket; 45s later the next minute's bucket.
    assert await scheduler.schedule_due_runs(_dt("2026-12-30T22:50:30Z")) == []
    nxt = await scheduler.schedule_due_runs(_dt("2026-12-30T22:51:00Z"))
    assert [row["run_key"] for row in nxt] == [
        "cron:pricing.apply_effective_updates:2026-12-30T22:51:00Z"
    ]
    # Restart 5 minutes later: only the current window, no backfill burst.
    restarted = await scheduler.schedule_due_runs(_dt("2026-12-30T22:56:10Z"))
    assert [row["run_key"] for row in restarted] == [
        "cron:pricing.apply_effective_updates:2026-12-30T22:56:00Z"
    ]


async def test_cron_eligibility_disabled_null_invalid_noop_unknown_and_inactive(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    active = await harness.create_tenant()
    suspended = await harness.create_tenant(status="SUSPENDED")
    clock_now = _dt("2026-12-30T12:00:30Z")
    daily_due = "0 12 * * *"

    async def _ok(ctx: Any) -> dict[str, Any]:
        return {"ok": True}

    _register(monkeypatch, "test.scheduler.eligibility", _ok)
    await harness.create_definition(active, "reporting.refresh_views", cron_expr=daily_due)
    await harness.create_definition(active, "test.scheduler.eligibility", cron_expr=daily_due)
    # skipped: no-op, disabled, null cron, invalid cron, unknown handler name
    await harness.create_definition(active, "platform.outbox.relay", cron_expr=daily_due)
    await harness.create_definition(
        active, "pricing.coupon.expire", cron_expr=daily_due, is_enabled=False
    )
    await harness.create_definition(active, "item.reference.validate", cron_expr=None)
    await harness.create_definition(active, "item.inventory.defaults.repair", cron_expr="not a cron")
    await harness.create_definition(active, "test.scheduler.unregistered", cron_expr=daily_due)
    await harness.create_definition(suspended, "reporting.refresh_views", cron_expr=daily_due)

    scheduler = harness.make_scheduler(allowlist=(str(active), str(suspended)))
    async with harness.factory() as session:
        system_runs_before = int(
            await session.scalar(
                text("SELECT count(*) FROM platform.job_run WHERE tenant_id = :s"),
                {"s": SYSTEM_TENANT_ID},
            )
            or 0
        )
    enqueued = await scheduler.schedule_due_runs(clock_now)
    assert {(row["tenant_id"], row["job"]) for row in enqueued} == {
        (str(active), "reporting.refresh_views"),
        (str(active), "test.scheduler.eligibility"),
    }, enqueued
    assert all(row["run_key"].endswith("2026-12-30T12:00:00Z") for row in enqueued)

    # Suspended tenant and SYSTEM tenant never get runs.
    assert await harness.fetch_runs(suspended) == []
    async with harness.factory() as session:
        system_runs = await session.scalar(
            text("SELECT count(*) FROM platform.job_run WHERE tenant_id = :s"), {"s": SYSTEM_TENANT_ID}
        )
        active_ids = await scheduler._active_tenant_ids(session)
    assert int(system_runs or 0) == system_runs_before
    assert SYSTEM_TENANT_ID not in active_ids and active in active_ids and suspended not in active_ids

    # Invalid cron expression is recorded as a warning-level skip, never raised.
    assert scheduler._cron_cache.get("not a cron") is None
    assert "not a cron" in scheduler._cron_cache


# --------------------------------------------------------------------------- retries / timeout ----
async def test_retry_then_success_and_exhausted_max_attempts(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant = await harness.create_tenant()
    flaky_calls: list[int] = []
    always_calls: list[int] = []

    async def _flaky(ctx: Any) -> dict[str, Any]:
        flaky_calls.append(ctx.attempt)
        if len(flaky_calls) < 3:
            raise RuntimeError(f"boom-{len(flaky_calls)}")
        return {"ok": True, "attempt": ctx.attempt}

    async def _always_fail(ctx: Any) -> dict[str, Any]:
        always_calls.append(ctx.attempt)
        raise ValueError(f"always-fail-{len(always_calls)}")

    _register(monkeypatch, "test.scheduler.flaky", _flaky)
    _register(monkeypatch, "test.scheduler.always_fail", _always_fail)
    flaky_def = await harness.create_definition(
        tenant, "test.scheduler.flaky", max_attempts=3, timeout_seconds=30
    )
    fail_def = await harness.create_definition(
        tenant, "test.scheduler.always_fail", max_attempts=2, timeout_seconds=30
    )
    flaky_run = await harness.enqueue_run(tenant, flaky_def, run_key="flaky-1")
    fail_run = await harness.enqueue_run(tenant, fail_def, run_key="fail-1")
    scheduler = harness.make_scheduler()

    first = await scheduler.run_once()
    assert first["claimed"] == 2, first
    assert first["outcomes"] == {"retried": 2}, first
    row = await harness.fetch_run(flaky_run)
    assert row["status"] == "QUEUED" and row["attempt"] == 2 and row["finished_at"] is None
    assert "boom-1" in (row["error"] or "")
    assert row["started_at"] is not None
    row = await harness.fetch_run(fail_run)
    assert row["status"] == "QUEUED" and row["attempt"] == 2 and row["finished_at"] is None
    assert "always-fail-1" in (row["error"] or "")

    second = await scheduler.run_once()
    assert second["outcomes"] == {"retried": 1, "failed": 1}, second
    row = await harness.fetch_run(flaky_run)
    assert row["status"] == "QUEUED" and row["attempt"] == 3
    assert "boom-2" in (row["error"] or "")
    row = await harness.fetch_run(fail_run)
    assert row["status"] == "FAILED" and row["attempt"] == 2
    assert row["finished_at"] is not None
    assert "always-fail-2" in (row["error"] or "")
    assert row["result_summary"]["status"] == "failed" and row["result_summary"]["attempts"] == 2

    third = await scheduler.run_once()
    assert third["claimed"] == 1 and third["outcomes"] == {"succeeded": 1}, third
    row = await harness.fetch_run(flaky_run)
    assert row["status"] == "SUCCEEDED" and row["attempt"] == 3
    assert row["error"] is None and row["finished_at"] is not None
    assert row["result_summary"]["result"] == {"ok": True, "attempt": 3}
    assert row["result_summary"]["attempts"] == 3  # envelope attempt == run attempt

    # Exhausted run is never claimed again / no loop past max_attempts.
    fourth = await scheduler.run_once()
    assert fourth["claimed"] == 0
    assert flaky_calls == [1, 2, 3]
    assert always_calls == [1, 2]
    row = await harness.fetch_run(fail_run)
    assert row["status"] == "FAILED" and row["attempt"] == 2


async def test_timeout_cancels_handler_and_marks_failed(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant = await harness.create_tenant()
    state = {"started": False, "cancelled": False}

    async def _slow(ctx: Any) -> dict[str, Any]:
        state["started"] = True
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            state["cancelled"] = True
            raise
        return {"never": True}

    _register(monkeypatch, "test.scheduler.slow", _slow)
    definition = await harness.create_definition(
        tenant, "test.scheduler.slow", timeout_seconds=1, max_attempts=1
    )
    run_id = await harness.enqueue_run(tenant, definition, run_key="slow-1")
    scheduler = harness.make_scheduler()

    started = asyncio.get_running_loop().time()
    summary = await scheduler.run_once()
    elapsed = asyncio.get_running_loop().time() - started
    assert summary["outcomes"] == {"failed": 1}, summary
    assert 0.8 <= elapsed < 6.0, elapsed
    row = await harness.fetch_run(run_id)
    assert row["status"] == "FAILED" and row["attempt"] == 1
    assert row["finished_at"] is not None
    assert "timeout after 1" in (row["error"] or ""), row["error"]
    assert state == {"started": True, "cancelled": True}
    assert (await scheduler.run_once())["claimed"] == 0


async def test_unknown_handler_fails_cleanly_bounded(harness: Harness) -> None:
    tenant = await harness.create_tenant()
    definition = await harness.create_definition(
        tenant, "test.scheduler.not_registered", max_attempts=2
    )
    run_id = await harness.enqueue_run(tenant, definition, run_key="unknown-1")
    scheduler = harness.make_scheduler()
    first = await scheduler.run_once()
    assert first["outcomes"] == {"retried": 1}, first
    row = await harness.fetch_run(run_id)
    assert row["status"] == "QUEUED" and row["attempt"] == 2
    assert "unknown_job" in (row["error"] or "")
    second = await scheduler.run_once()
    assert second["outcomes"] == {"failed": 1}, second
    row = await harness.fetch_run(run_id)
    assert row["status"] == "FAILED" and "unknown_job" in (row["error"] or "")


# --------------------------------------------------------------------------- cancellation ---------
async def test_cancel_before_claim_never_runs(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant = await harness.create_tenant()
    calls: list[str] = []

    async def _handler(ctx: Any) -> dict[str, Any]:
        calls.append(ctx.run_key)
        return {"ok": True}

    _register(monkeypatch, "test.scheduler.never", _handler)
    definition = await harness.create_definition(tenant, "test.scheduler.never")
    run_id = await harness.enqueue_run(tenant, definition, run_key="cancel-queued")
    async with harness.factory() as session:
        cancelled = await boundary.cancel_job_run(
            session, tenant_id=tenant, run_id=run_id, reason="operator requested"
        )
        await session.commit()
    assert cancelled["status"] == "CANCELLED"
    async with harness.factory() as session:
        before = (
            await session.execute(text("SELECT * FROM platform.job_run WHERE id = :id"), {"id": run_id})
        ).mappings().first()
    scheduler = harness.make_scheduler()
    summary = await scheduler.run_once()
    assert summary["claimed"] == 0, summary
    assert calls == []
    row = await harness.fetch_run(run_id)
    assert row["status"] == "CANCELLED"
    assert row["finished_at"] == before["finished_at"]
    assert row["result_summary"] == {"cancel_reason": "operator requested"}
    assert row["error"] is None


async def test_cancel_during_run_rolls_back_handler_and_preserves_cancelled(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant = await harness.create_tenant()
    started = asyncio.Event()
    marker_key = f"scheduler.cancel.marker.{uuid.uuid4().hex}"
    state = {"cancelled": False}

    async def _blocking(ctx: Any) -> dict[str, Any]:
        await ctx.session.execute(
            text(
                "INSERT INTO platform.tenant_setting (id, tenant_id, namespace, key, value, value_type, "
                " is_default, version, created_at, updated_at) "
                "VALUES (:id, :tid, 'platform', :key, '{\"marker\": true}'::jsonb, 'JSON', false, 1, "
                " now(), now())"
            ),
            {"id": uuid.uuid4(), "tid": tenant, "key": marker_key},
        )
        started.set()
        try:
            await asyncio.sleep(15)
        except asyncio.CancelledError:
            state["cancelled"] = True
            raise
        return {"never": True}

    _register(monkeypatch, "test.scheduler.blocking", _blocking)
    definition = await harness.create_definition(
        tenant, "test.scheduler.blocking", timeout_seconds=60, max_attempts=3
    )
    run_id = await harness.enqueue_run(tenant, definition, run_key="cancel-running")
    scheduler = harness.make_scheduler(
        config=_config(cancel_poll_seconds=0.05, shutdown_grace_seconds=5.0)
    )

    task = asyncio.create_task(scheduler.run_once())
    await asyncio.wait_for(started.wait(), timeout=10)
    # Operator cancels the RUNNING run from a separate connection while the handler sleeps.
    async with harness.factory() as session:
        cancelled = await boundary.cancel_job_run(
            session, tenant_id=tenant, run_id=run_id, reason="operator cancel mid-run"
        )
        await session.commit()
    assert cancelled["status"] == "CANCELLED"
    summary = await asyncio.wait_for(task, timeout=15)
    assert summary["outcomes"] == {"cancelled": 1}, summary
    assert state["cancelled"] is True

    row = await harness.fetch_run(run_id)
    assert row["status"] == "CANCELLED"  # never overwritten with SUCCEEDED/FAILED
    assert row["finished_at"] is not None
    assert row["result_summary"] == {"cancel_reason": "operator cancel mid-run"}
    assert row["error"] is None
    assert row["attempt"] == 1

    # Handler's uncommitted marker insert was rolled back.
    async with harness.factory() as session:
        marker_count = await session.scalar(
            text(
                "SELECT count(*) FROM platform.tenant_setting WHERE tenant_id = :tid AND key = :key"
            ),
            {"tid": tenant, "key": marker_key},
        )
    assert int(marker_count or 0) == 0

    # The per-run lease lock was released.
    async with harness.engine.connect() as conn:
        acquired = await conn.scalar(
            text("SELECT pg_try_advisory_lock(hashtext(:key))"),
            {"key": f"job_run:{run_id}"},
        )
        assert acquired is True
        await conn.execute(
            text("SELECT pg_advisory_unlock(hashtext(:key))"), {"key": f"job_run:{run_id}"}
        )
        await conn.commit()
    assert (await scheduler.run_once())["claimed"] == 0


# --------------------------------------------------------------------------- stale recovery -------
async def test_stale_running_recovery_requeues_dead_never_steals_live_and_respects_attempts(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant = await harness.create_tenant()
    calls: list[str] = []

    async def _handler(ctx: Any) -> dict[str, Any]:
        calls.append(ctx.run_key)
        return {"ok": True}

    _register(monkeypatch, "test.scheduler.stale", _handler)
    definition = await harness.create_definition(
        tenant, "test.scheduler.stale", timeout_seconds=30, max_attempts=2, singleton=False
    )
    now = datetime.now(UTC)
    old = now - timedelta(seconds=120)

    # 1) Dead RUNNING run (no lease held) -> requeued attempt+1.
    dead_id = await harness.enqueue_run(
        tenant, definition, run_key="stale-dead", status="RUNNING", attempt=1, started_at=old
    )
    # 2) Live RUNNING run: another connection holds the lease lock -> never stolen.
    live_id = await harness.enqueue_run(
        tenant, definition, run_key="stale-live", status="RUNNING", attempt=1, started_at=old
    )
    # 3) Exhausted RUNNING run -> FAILED (attempt stays max).
    exhausted_id = await harness.enqueue_run(
        tenant, definition, run_key="stale-exhausted", status="RUNNING", attempt=2, started_at=old
    )
    # 4) CANCELLED is never touched.
    cancelled_id = await harness.enqueue_run(
        tenant,
        definition,
        run_key="stale-cancelled",
        status="CANCELLED",
        attempt=1,
        started_at=old,
        finished_at=old,
        result_summary={"cancel_reason": "operator requested"},
    )
    # 5) Young RUNNING run (within min stale age) is not touched even though no lease is held.
    young_id = await harness.enqueue_run(
        tenant, definition, run_key="stale-young", status="RUNNING", attempt=1,
        started_at=now - timedelta(seconds=1),
    )

    scheduler = harness.make_scheduler(config=_config(stale_min_age_seconds=15.0))
    live_key = f"job_run:{live_id}"
    async with harness.engine.connect() as lease_conn:
        acquired = await lease_conn.scalar(
            text("SELECT pg_try_advisory_lock(hashtext(:key))"), {"key": live_key}
        )
        assert acquired is True
        try:
            recovered = await scheduler.recover_stale_runs(now)
            assert {row["run_id"] for row in recovered} == {str(dead_id), str(exhausted_id)}, recovered
            dead = await harness.fetch_run(dead_id)
            assert dead["status"] == "QUEUED" and dead["attempt"] == 2
            assert dead["finished_at"] is None
            assert "stale_running" in (dead["error"] or "")
            live = await harness.fetch_run(live_id)
            assert live["status"] == "RUNNING" and live["attempt"] == 1 and live["error"] is None
            exhausted = await harness.fetch_run(exhausted_id)
            assert exhausted["status"] == "FAILED" and exhausted["attempt"] == 2
            assert exhausted["finished_at"] is not None
            assert "stale_running" in (exhausted["error"] or "")
            assert exhausted["result_summary"]["status"] == "failed"
            cancelled = await harness.fetch_run(cancelled_id)
            assert cancelled["status"] == "CANCELLED"
            assert cancelled["result_summary"] == {"cancel_reason": "operator requested"}
            young = await harness.fetch_run(young_id)
            assert young["status"] == "RUNNING" and young["attempt"] == 1
        finally:
            await lease_conn.execute(
                text("SELECT pg_advisory_unlock(hashtext(:key))"), {"key": live_key}
            )
            await lease_conn.commit()

    # Once the lease is released, the formerly live old run is recovered too (requeued attempt+1).
    recovered2 = await scheduler.recover_stale_runs(now)
    assert {row["run_id"] for row in recovered2} == {str(live_id)}, recovered2
    live = await harness.fetch_run(live_id)
    assert live["status"] == "QUEUED" and live["attempt"] == 2
    assert "stale_running" in (live["error"] or "")

    # Requeued dead run is claimed next tick and succeeds at attempt 2.
    summary = await scheduler.run_once()
    assert summary["claimed"] >= 1, summary
    dead = await harness.fetch_run(dead_id)
    assert dead["status"] == "SUCCEEDED" and dead["attempt"] == 2
    assert calls.count("stale-dead") == 1


async def test_stale_recovery_and_execution_same_tick_without_leaked_probe_lock(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression: a recovered run is claimable in the same tick and the lease is not stranded."""
    tenant = await harness.create_tenant()
    calls: list[str] = []

    async def _handler(ctx: Any) -> dict[str, Any]:
        calls.append(ctx.run_key)
        return {"ok": True}

    _register(monkeypatch, "test.scheduler.same_tick", _handler)
    definition = await harness.create_definition(
        tenant, "test.scheduler.same_tick", timeout_seconds=30, max_attempts=3, singleton=False
    )
    now = datetime.now(UTC)
    run_id = await harness.enqueue_run(
        tenant,
        definition,
        run_key="same-tick-1",
        status="RUNNING",
        attempt=1,
        started_at=now - timedelta(seconds=600),
    )
    scheduler = harness.make_scheduler(config=_config(stale_min_age_seconds=15.0))

    summary = await scheduler.run_once(now=now)
    assert summary["stale_recovered"] == 1, summary
    assert summary["claimed"] == 1, summary
    assert summary["outcomes"] == {"succeeded": 1}, summary
    row = await harness.fetch_run(run_id)
    assert row["status"] == "SUCCEEDED" and row["attempt"] == 2
    assert calls == ["same-tick-1"]

    # The per-run lease is free after execution (no leftover advisory-lock reference on a pooled
    # connection from the recovery probe or the lease session).
    async with harness.engine.connect() as conn:
        acquired = await conn.scalar(
            text("SELECT pg_try_advisory_xact_lock(hashtext(:key))"), {"key": f"job_run:{run_id}"}
        )
        assert acquired is True, "run lease must be released after finalize"


# --------------------------------------------------------------------------- concurrency ----------
async def test_multi_dispatcher_exactly_once_and_bounded_claims(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant = await harness.create_tenant()
    seen: list[str] = []

    async def _handler(ctx: Any) -> dict[str, Any]:
        seen.append(ctx.run_key)
        await asyncio.sleep(0.15)
        return {"ok": True}

    _register(monkeypatch, "test.scheduler.parallel", _handler)
    definition = await harness.create_definition(
        tenant, "test.scheduler.parallel", singleton=False, max_attempts=2
    )
    run_keys = [f"par-{index}" for index in range(4)]
    run_ids = [
        await harness.enqueue_run(tenant, definition, run_key=key) for key in run_keys
    ]

    one = harness.make_scheduler(config=_config(concurrency=2))
    two = harness.make_scheduler(config=_config(concurrency=2))
    results = await asyncio.gather(one.run_once(), two.run_once(), return_exceptions=True)
    for result in results:
        assert not isinstance(result, Exception), result
    claimed_total = sum(int(result["claimed"]) for result in results)
    assert claimed_total == 4, results
    for result in results:
        assert result["outcomes"] == {"succeeded": 2}, result
    assert sorted(seen) == sorted(run_keys), f"expected each run exactly once, saw {seen}"

    for run_id in run_ids:
        row = await harness.fetch_run(run_id)
        assert row["status"] == "SUCCEEDED" and row["attempt"] == 1
    # No duplicate execution happened while both schedulers held claims.
    assert len(seen) == 4 and len(set(seen)) == 4

    # Single run, two schedulers: only one claims/executes it.
    seen.clear()
    solo_id = await harness.enqueue_run(tenant, definition, run_key="solo-1")
    solo = await asyncio.gather(one.run_once(), two.run_once(), return_exceptions=True)
    assert sum(int(result["claimed"]) for result in solo) == 1, solo
    assert seen == ["solo-1"]
    assert (await harness.fetch_run(solo_id))["status"] == "SUCCEEDED"


# --------------------------------------------------------------------------- singleton ------------
async def test_singleton_held_defers_without_attempt_increment_then_runs(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant = await harness.create_tenant()
    calls: list[str] = []

    async def _handler(ctx: Any) -> dict[str, Any]:
        calls.append(ctx.run_key)
        return {"ok": True}

    _register(monkeypatch, "test.scheduler.singleton", _handler)
    job_name = "test.scheduler.singleton"
    definition = await harness.create_definition(
        tenant, job_name, singleton=True, max_attempts=3, timeout_seconds=30
    )
    run_id = await harness.enqueue_run(tenant, definition, run_key="single-1")
    scheduler = harness.make_scheduler()

    # External holder (e.g. another tenant's run) owns the singleton job lock.
    holder_key = f"job:{job_name}"
    async with harness.engine.connect() as holder:
        acquired = await holder.scalar(
            text("SELECT pg_try_advisory_lock(hashtext(:key))"), {"key": holder_key}
        )
        assert acquired is True
        try:
            first = await scheduler.run_once()
            assert first["claimed"] == 1, first
            assert first["outcomes"] == {"deferred": 1}, first
            row = await harness.fetch_run(run_id)
            assert row["status"] == "QUEUED"
            assert row["attempt"] == 1, "singleton deferral must not consume an attempt"
            assert row["error"] is None and row["finished_at"] is None
            assert calls == [], "handler must not run while the singleton lock is held"
        finally:
            await holder.execute(
                text("SELECT pg_advisory_unlock(hashtext(:key))"), {"key": holder_key}
            )
            await holder.commit()

    second = await scheduler.run_once()
    assert second["outcomes"] == {"succeeded": 1}, second
    row = await harness.fetch_run(run_id)
    assert row["status"] == "SUCCEEDED" and row["attempt"] == 1
    assert calls == ["single-1"]


async def test_singleton_two_tenants_same_job_serializes_via_requeue(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant_a = await harness.create_tenant()
    tenant_b = await harness.create_tenant()
    calls: list[str] = []

    async def _handler(ctx: Any) -> dict[str, Any]:
        calls.append(f"{ctx.tenant_id}:{ctx.run_key}")
        await asyncio.sleep(0.4)
        return {"ok": True}

    _register(monkeypatch, "test.scheduler.serial", _handler)
    job_name = "test.scheduler.serial"
    def_a = await harness.create_definition(tenant_a, job_name, singleton=True, max_attempts=2)
    def_b = await harness.create_definition(tenant_b, job_name, singleton=True, max_attempts=2)
    run_a = await harness.enqueue_run(tenant_a, def_a, run_key="serial-a")
    run_b = await harness.enqueue_run(tenant_b, def_b, run_key="serial-b")
    scheduler = harness.make_scheduler(config=_config(concurrency=2))

    first = await scheduler.run_once()
    assert first["outcomes"] == {"succeeded": 1, "deferred": 1}, first
    row_a = await harness.fetch_run(run_a)
    row_b = await harness.fetch_run(run_b)
    assert sorted([row_a["status"], row_b["status"]]) == ["QUEUED", "SUCCEEDED"]
    assert len(calls) == 1

    second = await scheduler.run_once()
    assert second["outcomes"] == {"succeeded": 1}, second
    assert (await harness.fetch_run(run_a))["status"] == "SUCCEEDED"
    assert (await harness.fetch_run(run_b))["status"] == "SUCCEEDED"
    assert len(calls) == 2 and len(set(calls)) == 2
    # Both ran at attempt 1 (the deferred one was never charged an attempt).
    assert (await harness.fetch_run(run_a))["attempt"] == 1
    assert (await harness.fetch_run(run_b))["attempt"] == 1


# --------------------------------------------------------------------------- noop / skipped ------
async def test_noop_and_skipped_handlers_finalize_succeeded_with_envelope_status(
    harness: Harness,
) -> None:
    tenant = await harness.create_tenant()
    noop_def = await harness.create_definition(tenant, "platform.outbox.relay")
    skip_def = await harness.create_definition(tenant, "counts.snapshot.refresh")
    noop_run = await harness.enqueue_run(tenant, noop_def, run_key="noop-1")
    skip_run = await harness.enqueue_run(tenant, skip_def, run_key="skip-1")
    scheduler = harness.make_scheduler()

    summary = await scheduler.run_once()
    assert summary["claimed"] == 2, summary
    assert summary["outcomes"] == {"noop": 1, "skipped": 1}, summary

    noop_row = await harness.fetch_run(noop_run)
    assert noop_row["status"] == "SUCCEEDED" and noop_row["finished_at"] is not None
    assert noop_row["error"] is None
    assert noop_row["result_summary"]["status"] == "noop"
    assert "dedicated relay" in noop_row["result_summary"]["result"]["reason"]

    skip_row = await harness.fetch_run(skip_run)
    assert skip_row["status"] == "SUCCEEDED" and skip_row["finished_at"] is not None
    assert skip_row["error"] is None
    assert skip_row["result_summary"]["status"] == "skipped"
    assert "count_id" in skip_row["result_summary"]["result"]["reason"]


# --------------------------------------------------------------------------- expiry / allowlist ---
async def test_expire_old_queued_and_allowlist_scoping(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    allowed = await harness.create_tenant()
    other = await harness.create_tenant()
    calls: list[str] = []

    async def _handler(ctx: Any) -> dict[str, Any]:
        calls.append(ctx.run_key)
        return {"ok": True}

    _register(monkeypatch, "test.scheduler.expiry", _handler)
    def_allowed = await harness.create_definition(allowed, "test.scheduler.expiry")
    def_other = await harness.create_definition(other, "test.scheduler.expiry")
    now = datetime.now(UTC)

    old_allowed = await harness.enqueue_run(
        allowed, def_allowed, run_key="old-allowed", created_at=now - timedelta(hours=25)
    )
    fresh_allowed = await harness.enqueue_run(
        allowed, def_allowed, run_key="fresh-allowed", created_at=now - timedelta(hours=1)
    )
    old_other = await harness.enqueue_run(
        other, def_other, run_key="old-other", created_at=now - timedelta(hours=25)
    )
    # Out-of-allowlist stale RUNNING row must not be recovered either.
    stale_other = await harness.enqueue_run(
        other,
        def_other,
        run_key="stale-other",
        status="RUNNING",
        attempt=1,
        started_at=now - timedelta(seconds=600),
    )
    stale_allowed = await harness.enqueue_run(
        allowed,
        def_allowed,
        run_key="stale-allowed",
        status="RUNNING",
        attempt=1,
        started_at=now - timedelta(seconds=600),
    )

    scheduler = harness.make_scheduler(
        config=_config(max_queued_age_seconds=86400.0, stale_min_age_seconds=15.0),
        allowlist=(str(allowed),),
    )

    expired = await scheduler.expire_old_queued(now)
    assert {row["run_id"] for row in expired} == {str(old_allowed)}, expired
    row = await harness.fetch_run(old_allowed)
    assert row["status"] == "CANCELLED" and row["finished_at"] is not None
    assert "queued run expired" in row["result_summary"]["cancel_reason"]
    other_old = await harness.fetch_run(old_other)
    assert other_old["status"] == "QUEUED", "allowlist must scope queued-run expiry"
    fresh = await harness.fetch_run(fresh_allowed)
    assert fresh["status"] == "QUEUED"

    recovered = await scheduler.recover_stale_runs(now)
    assert {row["run_id"] for row in recovered} == {str(stale_allowed)}, recovered
    other_stale = await harness.fetch_run(stale_other)
    assert other_stale["status"] == "RUNNING" and other_stale["attempt"] == 1, (
        "allowlist must scope stale recovery"
    )

    # Startup counts are scoped as well: only the allowlisted tenant's rows are counted.
    await harness.enqueue_run(allowed, def_allowed, run_key="queued-allowed")
    await harness.enqueue_run(other, def_other, run_key="queued-other")
    startup = await scheduler.startup_check()
    assert startup["active_tenants"] == 1
    # fresh_allowed + stale_allowed (requeued) + queued_row; out-of-allowlist rows not counted.
    assert startup["queued_runs"] == 3, startup
    assert startup["running_runs"] == 0, startup

    # 0 disables expiry; out-of-allowlist rows stay untouched.
    disabled = harness.make_scheduler(config=_config(max_queued_age_seconds=0.0), allowlist=(str(other),))
    assert await disabled.expire_old_queued(now) == []
    assert (await harness.fetch_run(old_other))["status"] == "QUEUED"


async def test_graceful_shutdown_requeues_interrupted_run_without_consuming_attempt(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant = await harness.create_tenant()
    started = asyncio.Event()
    state = {"cancelled": False, "calls": 0}

    async def _handler(ctx: Any) -> dict[str, Any]:
        state["calls"] += 1
        if state["calls"] == 1:
            started.set()
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                state["cancelled"] = True
                raise
        return {"ok": True}

    _register(monkeypatch, "test.scheduler.shutdown", _handler)
    definition = await harness.create_definition(
        tenant, "test.scheduler.shutdown", max_attempts=3, timeout_seconds=60
    )
    run_id = await harness.enqueue_run(tenant, definition, run_key="shutdown-1")
    heartbeat = f"/tmp/scm-scheduler-test-{uuid.uuid4().hex}.heartbeat"
    scheduler = harness.make_scheduler(
        config=_config(
            poll_interval_seconds=0.05,
            shutdown_grace_seconds=0.2,
            heartbeat_file=heartbeat,
        )
    )
    loop_task = asyncio.create_task(scheduler.run_forever())
    await asyncio.wait_for(started.wait(), timeout=10)
    scheduler.request_stop()
    await asyncio.wait_for(loop_task, timeout=15)
    assert state["cancelled"] is True

    row = await harness.fetch_run(run_id)
    assert row["status"] == "QUEUED", "interrupted run must be returned to QUEUED by shutdown"
    assert row["attempt"] == 1, "graceful requeue must not consume an attempt"
    assert row["error"] is None and row["finished_at"] is None

    # Next scheduler picks it up and completes it at attempt 1.
    scheduler2 = harness.make_scheduler()
    summary = await scheduler2.run_once()
    assert summary["claimed"] == 1 and summary["outcomes"] == {"succeeded": 1}, summary
    row = await harness.fetch_run(run_id)
    assert row["status"] == "SUCCEEDED" and row["attempt"] == 1
    assert state["calls"] == 2


# --------------------------------------------------------------------------- honest refresh ------
async def test_partial_refresh_failure_is_retried_then_failed_and_freshness_degrades(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant = await harness.create_tenant()
    definition = await harness.create_definition(
        tenant, "reporting.refresh_views", max_attempts=2, timeout_seconds=30
    )
    run_id = await harness.enqueue_run(tenant, definition, run_key="refresh-partial")
    scheduler = harness.make_scheduler()

    async def _partial(session: Any, *, concurrent: bool = True) -> list[dict[str, object]]:
        return [
            {"view_name": "v_inventory_turnover_inputs", "refreshed": True},
            {"view_name": "v_inventory_profitability_inputs", "refreshed": False},
        ]

    monkeypatch.setattr("app.modules.reporting.refresh.refresh_materialized_views", _partial)

    first = await scheduler.run_once()
    assert first["outcomes"] == {"retried": 1}, first
    row = await harness.fetch_run(run_id)
    assert row["status"] == "QUEUED" and row["attempt"] == 2
    assert "reporting refresh failed for view(s): v_inventory_profitability_inputs" in (
        row["error"] or ""
    ), row["error"]

    second = await scheduler.run_once()
    assert second["outcomes"] == {"failed": 1}, second
    row = await harness.fetch_run(run_id)
    assert row["status"] == "FAILED" and row["attempt"] == 2 and row["finished_at"] is not None
    assert "reporting refresh failed" in (row["error"] or "")
    assert row["result_summary"]["failed_views"] == ["v_inventory_profitability_inputs"], (
        row["result_summary"]
    )

    async with harness.factory() as session:
        freshness = await ReportService(session, tenant_id=str(tenant)).get_freshness(
            "v_inventory_turnover_inputs"
        )
    assert freshness["refresh_status"] == "FAILED"
    assert freshness["last_refreshed_at"] is None
    assert freshness["degraded"] is True


# --------------------------------------------------------------------------- wiring --------------
def test_compose_and_deploy_wiring_for_scheduler_service() -> None:
    from pathlib import Path

    root = Path(__file__).resolve().parents[4]
    compose = (root / "docker-compose.prod.yml").read_text()
    deploy = (root / "deployment" / "deploy-app.sh").read_text()
    docs = (root / "deployment" / "VPS-DEPLOYMENT.md").read_text()

    assert "\n  scheduler:\n" in compose
    scheduler_block = compose.split("\n  scheduler:\n", 1)[1].split("\n  caddy:\n", 1)[0]
    assert 'command: ["python", "-m", "app.workers.scheduler"]' in scheduler_block
    assert "SCHEDULER_DATABASE_URL: ${MIGRATIONS_DATABASE_URL" in scheduler_block
    assert "stop_grace_period: 30s" in scheduler_block
    assert "scm-scheduler.heartbeat" in scheduler_block
    assert "app.workers.scheduler" not in compose.split("\n  worker:\n", 1)[1].split("\n  outbox-relay:\n", 1)[0]
    # Existing worker / outbox-relay services stay intact.
    assert 'command: ["python", "-m", "app.workers.worker"]' in compose
    assert 'command: ["python", "-m", "app.core.outbox_relay"]' in compose
    assert "worker outbox-relay scheduler caddy" in deploy
    assert "SCHEDULER_DATABASE_URL" in docs and "app.workers.scheduler" in docs
