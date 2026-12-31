"""Production-like DB-role tests for the external scheduler (T90): RLS, split DSN, fallback mode.

Superuser tests on the shared implementation DB hide RLS behaviour. These tests create a disposable
database + a non-superuser app login (member of ``platform_app``; and, for the opt-in fallback test,
member of BYPASSRLS ``platform_auth``) *before* running migrations, exactly like
``deployment/provision-db-roles.sh`` does in production, then exercise the scheduler:

1. ``test_split_dsn_owner_control_app_handlers_rls_and_elevated`` — production compose wiring:
   control plane on the owner DSN (tenant enumeration + lease/finalize + partition DDL); handlers on
   the app login with RLS + ``SET LOCAL app.tenant_id`` per run. Always runs (needs only
   ``platform_app`` + a unique login role; no global BYPASSRLS role is created).
2. ``test_fallback_role_switch_dispatch_and_multi_candidate_stale_recovery`` — no owner DSN:
   control plane switches with transaction-local ``SET LOCAL ROLE platform_auth``; handlers stay on
   the app login. Gated on ``TEST_PLATFORM_AUTH_BOOTSTRAP=1`` because creating the cluster-global
   ``platform_auth`` role can race with concurrent migration tests that run ``ALTER ROLE
   platform_auth BYPASSRLS`` (same opt-in convention as
   ``app/tests/integration/reporting/test_reporting_app_role_refresh.py``).

Evidence for both modes is recorded in ``SWARM-20261230/scheduler/REPORT.md``.
"""

from __future__ import annotations

import os
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import asyncpg
import pytest
from sqlalchemy import text
from sqlalchemy.engine import URL, make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.jobs import JOB_SPECS, JobKind, JobSpec
from app.modules.reporting.service import ReportService
from app.tests.utils.migration_lock import serialized_migrations
from app.tests.utils.phase2_fixtures import (
    SYSTEM_TENANT_ID,
    create_temp_db,
    drop_temp_db,
    raw_url,
    run_alembic,
)
from app.workers.scheduler import Scheduler, SchedulerConfig

pytestmark = pytest.mark.integration

ROLE_LOCK_KEY = "scheduler_app_role_fixture"
BOOTSTRAP_PLATFORM_AUTH = os.environ.get("TEST_PLATFORM_AUTH_BOOTSTRAP", "").strip().lower() in {
    "1",
    "true",
    "yes",
    "on",
}


def _admin_dsn() -> str:
    return raw_url().rsplit("/", 1)[0] + "/postgres"


async def _create_roles(
    admin: Any,
    *,
    app_role: str,
    password: str | None,
    with_platform_auth: bool,
) -> bool:
    """Create platform_app (+ optionally BYPASSRLS platform_auth) and a unique app login role.

    Returns whether this call created ``platform_auth``.
    """
    created_auth = False
    await admin.execute("SELECT pg_advisory_lock(hashtext($1))", ROLE_LOCK_KEY)
    with serialized_migrations():
        try:
            await admin.execute(
                "DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'platform_app') "
                "THEN CREATE ROLE platform_app NOLOGIN; END IF; END $$;"
            )
            if with_platform_auth:
                created_auth = not await admin.fetchval(
                    "SELECT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'platform_auth')"
                )
                await admin.execute(
                    "DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'platform_auth') "
                    "THEN CREATE ROLE platform_auth NOLOGIN BYPASSRLS; END IF; END $$;"
                )
            await admin.execute(f'DROP ROLE IF EXISTS "{app_role}"')
            memberships = "platform_app, platform_auth" if with_platform_auth else "platform_app"
            ddl = f'CREATE ROLE "{app_role}" LOGIN IN ROLE {memberships}'
            if password:
                ddl += " PASSWORD '" + password.replace("'", "''") + "'"
            await admin.execute(ddl)
        finally:
            await admin.execute("SELECT pg_advisory_unlock(hashtext($1))", ROLE_LOCK_KEY)
        return created_auth


async def _drop_role(app_role: str) -> None:
    try:
        admin = await asyncpg.connect(_admin_dsn())
    except (OSError, asyncpg.PostgresError):
        return
    try:
        await admin.execute(f'DROP ROLE IF EXISTS "{app_role}"')
    except asyncpg.PostgresError:
        pass
    finally:
        await admin.close()


async def _seed_tenant(factory: async_sessionmaker[AsyncSession], name: str) -> uuid.UUID:
    tenant_id = uuid.uuid4()
    async with factory() as session:
        await session.execute(
            text(
                "INSERT INTO platform.tenant (id, tenant_id, code, name, base_currency_code, timezone, "
                " status, negative_inventory_policy, rounding_mode, retention_ledger_years, settings, "
                " version, created_at, updated_at) "
                "VALUES (:id, :id, :code, :name, 'USD', 'UTC', 'ACTIVE', 'ALLOW', 'PER_MOVEMENT', 7, "
                " '{}'::jsonb, 1, now(), now())"
            ),
            {"id": tenant_id, "code": f"RLS-{tenant_id.hex[:10].upper()}", "name": name},
        )
        await session.commit()
    return tenant_id


async def _seed_definition(
    factory: async_sessionmaker[AsyncSession],
    tenant_id: uuid.UUID,
    name: str,
    *,
    cron_expr: str | None = None,
    max_attempts: int = 3,
    timeout_seconds: int = 120,
    singleton: bool = True,
) -> uuid.UUID:
    definition_id = uuid.uuid4()
    async with factory() as session:
        await session.execute(
            text(
                "INSERT INTO platform.job_definition (id, tenant_id, name, queue, handler, cron_expr, "
                " timeout_seconds, max_attempts, singleton, is_enabled, version, created_at, updated_at) "
                "VALUES (:id, :tid, :name, 'default', :name, :cron, :timeout, :maxa, :singleton, true, "
                " 1, now(), now())"
            ),
            {
                "id": definition_id,
                "tid": tenant_id,
                "name": name,
                "cron": cron_expr,
                "timeout": timeout_seconds,
                "maxa": max_attempts,
                "singleton": singleton,
            },
        )
        await session.commit()
    return definition_id


async def _seed_run(
    factory: async_sessionmaker[AsyncSession],
    tenant_id: uuid.UUID,
    definition_id: uuid.UUID,
    *,
    run_key: str | None = None,
    status: str = "QUEUED",
    attempt: int = 1,
    cursor: dict[str, Any] | None = None,
    started_at: datetime | None = None,
) -> uuid.UUID:
    import json

    run_id = uuid.uuid4()
    async with factory() as session:
        await session.execute(
            text(
                "INSERT INTO platform.job_run (id, tenant_id, job_definition_id, run_key, status, attempt, "
                " started_at, finished_at, cursor, result_summary, error, correlation_id, version, "
                " created_at, updated_at) "
                "VALUES (:id, :tid, :did, :rk, :status, :attempt, :started, NULL, CAST(:cursor AS jsonb), "
                " NULL, NULL, :corr, 1, now(), now())"
            ),
            {
                "id": run_id,
                "tid": tenant_id,
                "did": definition_id,
                "rk": run_key or f"rls-{run_id.hex}",
                "status": status,
                "attempt": attempt,
                "started": started_at,
                "cursor": json.dumps(cursor) if cursor is not None else None,
                "corr": uuid.uuid4(),
            },
        )
        await session.commit()
    return run_id


async def _fetch_run(factory: async_sessionmaker[AsyncSession], run_id: uuid.UUID) -> dict[str, Any]:
    async with factory() as session:
        row = (
            await session.execute(text("SELECT * FROM platform.job_run WHERE id = :id"), {"id": run_id})
        ).mappings().one()
        return dict(row)


def _config(**overrides: Any) -> SchedulerConfig:
    defaults: dict[str, Any] = {
        "poll_interval_seconds": 0.05,
        "concurrency": 4,
        "cron_lookback_seconds": 60.0,
        "stale_min_age_seconds": 15.0,
        "max_queued_age_seconds": 86400.0,
        "cancel_poll_seconds": 0.05,
        "shutdown_grace_seconds": 5.0,
        "heartbeat_file": "/tmp/scm-scheduler-rls-test.heartbeat",
    }
    defaults.update(overrides)
    return SchedulerConfig(**defaults)


def _app_session_scope(factory: async_sessionmaker[AsyncSession]):
    """Build a stand-in for ``app.db.session.session_scope`` bound to the app login."""

    @asynccontextmanager
    async def _scope():
        async with factory() as session:
            try:
                yield session
                await session.commit()
            except BaseException:
                await session.rollback()
                raise

    return _scope


def _register_whoami(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    async def _whoami(ctx: Any) -> dict[str, Any]:
        row = (
            await ctx.session.execute(
                text(
                    "SELECT current_user AS current_user, "
                    "       current_setting('app.tenant_id', true) AS tenant_guc, "
                    "       (SELECT count(*) FROM platform.tenant) AS visible_tenants, "
                    "       (SELECT count(*) FROM platform.job_run) AS visible_runs, "
                    "       (SELECT count(*) FROM platform.job_definition) AS visible_definitions"
                )
            )
        ).mappings().one()
        return {
            "current_user": row["current_user"],
            "tenant_guc": row["tenant_guc"],
            "visible_tenants": int(row["visible_tenants"]),
            "visible_runs": int(row["visible_runs"]),
            "visible_definitions": int(row["visible_definitions"]),
            "marker": ctx.get("marker"),
        }

    monkeypatch.setitem(
        JOB_SPECS,
        name,
        JobSpec(
            name=name,
            handler=_whoami,
            kind=JobKind.SWEEP,
            description="RLS whoami probe",
            feature_set="TEST",
        ),
    )


@pytest.fixture()
async def temp_env():
    """Disposable DB + production-like roles before migrations. Yields a context object."""
    db_name, temp_url = await create_temp_db("inv_sched_rls")
    admin_dsn = _admin_dsn()
    app_role = f"sched_app_{uuid.uuid4().hex[:10]}"
    created_auth = False
    admin_engine = None
    app_engine = None
    try:
        role_conn = None
        try:
            role_conn = await asyncpg.connect(admin_dsn)
            created_auth = await _create_roles(
                role_conn,
                app_role=app_role,
                password=make_url(raw_url().rsplit("/", 1)[0] + f"/{db_name}").password,
                with_platform_auth=BOOTSTRAP_PLATFORM_AUTH,
            )
        except asyncpg.InsufficientPrivilegeError as exc:
            pytest.skip(f"database role cannot create login roles; app-role scheduler test skipped ({exc})")
        finally:
            if role_conn is not None:
                await role_conn.close()

        up = run_alembic(temp_url, "upgrade", "head")
        assert up.returncode == 0, up.stdout + up.stderr

        async_url = temp_url.replace("postgresql://", "postgresql+asyncpg://", 1)
        admin_engine = create_async_engine(async_url, pool_pre_ping=True)
        admin_factory = async_sessionmaker(admin_engine, expire_on_commit=False)

        raw = make_url(async_url)
        app_url = URL.create(
            "postgresql+asyncpg",
            username=app_role,
            password=raw.password,
            host=raw.host,
            port=raw.port,
            database=db_name,
        )
        app_engine = create_async_engine(app_url, pool_pre_ping=True)
        app_factory = async_sessionmaker(app_engine, expire_on_commit=False)

        class Env:
            pass

        env = Env()
        env.db_name = db_name
        env.admin_engine = admin_engine
        env.admin_factory = admin_factory
        env.app_engine = app_engine
        env.app_factory = app_factory
        env.app_role = app_role
        env.created_platform_auth = created_auth
        yield env
    finally:
        for engine in (app_engine, admin_engine):
            if engine is not None:
                try:
                    await engine.dispose()
                except Exception:  # noqa: BLE001
                    pass
        await drop_temp_db(db_name)
        await _drop_role(app_role)


def _replace_worker_scope(monkeypatch: pytest.MonkeyPatch, app_factory: async_sessionmaker[AsyncSession]) -> None:
    """Route the default JobWorker() (and Scheduler's default handler engine) through the app login."""
    monkeypatch.setattr("app.worker.session_scope", _app_session_scope(app_factory))


# --------------------------------------------------------------------------- split DSN (compose)
async def test_split_dsn_owner_control_app_handlers_rls_and_elevated(
    temp_env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Owner control plane + app-role RLS handlers + owner-only partition maintenance."""
    admin_factory = temp_env.admin_factory
    app_factory = temp_env.app_factory
    app_role = temp_env.app_role
    app_engine = temp_env.app_engine

    _register_whoami(monkeypatch, "test.scheduler.whoami")
    _replace_worker_scope(monkeypatch, app_factory)

    tenant_a = await _seed_tenant(admin_factory, "RLS Tenant A")
    tenant_b = await _seed_tenant(admin_factory, "RLS Tenant B")
    def_whoami = await _seed_definition(admin_factory, tenant_a, "test.scheduler.whoami", max_attempts=1)
    # Both tenants run reporting.refresh_views in the same tick; non-singleton so the test asserts a
    # single-tick completion (production keeps singleton=true and serializes/deferrals across ticks).
    def_refresh_a = await _seed_definition(
        admin_factory, tenant_a, "reporting.refresh_views", max_attempts=1, singleton=False
    )
    def_refresh_b = await _seed_definition(
        admin_factory, tenant_b, "reporting.refresh_views", max_attempts=1, singleton=False
    )
    def_maint = await _seed_definition(admin_factory, tenant_a, "ledger.partition.maintenance", max_attempts=1)
    run_whoami = await _seed_run(
        admin_factory, tenant_a, def_whoami, run_key="whoami-a", cursor={"params": {"marker": "payload-ok"}}
    )
    run_refresh_a = await _seed_run(admin_factory, tenant_a, def_refresh_a, run_key="refresh-a")
    run_refresh_b = await _seed_run(admin_factory, tenant_b, def_refresh_b, run_key="refresh-b")
    run_maint = await _seed_run(admin_factory, tenant_a, def_maint, run_key="maint-a")

    # Production wiring: control plane = owner DSN; default JobWorker handler engine = app login;
    # elevated worker is auto-created on the control (owner) DSN because handler_worker is NOT injected.
    scheduler = Scheduler(
        config=_config(concurrency=4),
        control_factory=admin_factory,
        control_mode="privileged",
    )
    try:
        summary = await scheduler.run_once()
        assert summary["claimed"] == 4, summary
        assert summary["errors"] == 0, summary
        assert summary["outcomes"] == {"succeeded": 4}, summary["results"]

        whoami_row = await _fetch_run(admin_factory, run_whoami)
        assert whoami_row["status"] == "SUCCEEDED", whoami_row
        probe = whoami_row["result_summary"]["result"]
        # Handler executed as the non-superuser app login with tenant context under RLS.
        assert probe["current_user"] == app_role, probe
        assert probe["tenant_guc"] == str(tenant_a), probe
        assert probe["visible_tenants"] == 2, probe  # own tenant + SYSTEM (system_tenant_read)
        assert probe["visible_definitions"] == 62, probe  # 3 own defs + 59 SYSTEM defs
        assert probe["visible_runs"] == 3, probe  # own tenant's 3 runs, never tenant B's
        assert probe["marker"] == "payload-ok"  # cursor["params"] propagated to handler payload

        for run_id in (run_refresh_a, run_refresh_b):
            row = await _fetch_run(admin_factory, run_id)
            assert row["status"] == "SUCCEEDED", row
            assert row["result_summary"]["result"]["refreshed"] == 5, row

        maint_row = await _fetch_run(admin_factory, run_maint)
        assert maint_row["status"] == "SUCCEEDED", maint_row
        assert maint_row["result_summary"]["result"]["job"] == "ledger.partition.maintenance"

        # Both tenants' freshness is SUCCEEDED (materialized views refreshed by their own runs).
        for tenant in (tenant_a, tenant_b):
            async with admin_factory() as session:
                freshness = await ReportService(session, tenant_id=str(tenant)).get_freshness(
                    "v_inventory_turnover_inputs"
                )
            assert freshness["refresh_status"] == "SUCCEEDED", (tenant, freshness)
            assert freshness["degraded"] is False, (tenant, freshness)

        # RLS proof from the app login: the SYSTEM context sees only SYSTEM rows; a tenant context
        # sees that tenant's rows + SYSTEM and never the other tenant's. (An authenticated API
        # request always carries an app.tenant_id; public auth paths use platform_auth instead.)
        async with app_engine.connect() as connection:
            transaction = await connection.begin()
            try:
                await connection.execute(
                    text("SELECT set_config('app.tenant_id', :t, true)"),
                    {"t": str(SYSTEM_TENANT_ID)},
                )
                tenants_visible = (
                    await connection.execute(text("SELECT count(*) FROM platform.tenant"))
                ).scalar()
                runs_visible = (
                    await connection.execute(text("SELECT count(*) FROM platform.job_run"))
                ).scalar()
                defs_visible = (
                    await connection.execute(text("SELECT count(*) FROM platform.job_definition"))
                ).scalar()
                assert int(tenants_visible) == 1  # SYSTEM only
                assert int(runs_visible) == 0
                assert int(defs_visible) == 59  # SYSTEM catalogue only

                await connection.execute(
                    text("SELECT set_config('app.tenant_id', :t, true)"), {"t": str(tenant_a)}
                )
                tenant_rows = (
                    await connection.execute(
                        text("SELECT id::text FROM platform.tenant ORDER BY id")
                    )
                ).scalars().all()
                run_tenants = (
                    await connection.execute(
                        text("SELECT DISTINCT tenant_id::text FROM platform.job_run")
                    )
                ).scalars().all()
                assert set(tenant_rows) == {str(tenant_a), str(SYSTEM_TENANT_ID)}
                assert run_tenants == [str(tenant_a)], run_tenants
            finally:
                await transaction.rollback()
    finally:
        await scheduler.aclose()


# --------------------------------------------------------------------------- fallback mode (opt-in)
@pytest.mark.skipif(
    not BOOTSTRAP_PLATFORM_AUTH,
    reason="set TEST_PLATFORM_AUTH_BOOTSTRAP=1 to create cluster-global platform_auth and run the fallback test",
)
async def test_fallback_role_switch_dispatch_and_multi_candidate_stale_recovery(
    temp_env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No-owner fallback: control uses SET LOCAL ROLE platform_auth; handlers stay app-role."""
    if not temp_env.created_platform_auth and BOOTSTRAP_PLATFORM_AUTH:
        # platform_auth already existed; membership/grant checks below still validate the path.
        pass
    admin_factory = temp_env.admin_factory
    app_factory = temp_env.app_factory
    app_role = temp_env.app_role

    _register_whoami(monkeypatch, "test.scheduler.fallback_probe")
    _replace_worker_scope(monkeypatch, app_factory)

    tenant_a = await _seed_tenant(admin_factory, "Fallback Tenant A")
    tenant_b = await _seed_tenant(admin_factory, "Fallback Tenant B")
    def_probe = await _seed_definition(
        admin_factory, tenant_a, "test.scheduler.fallback_probe", max_attempts=2
    )
    def_refresh_a = await _seed_definition(
        admin_factory, tenant_a, "reporting.refresh_views", max_attempts=2, singleton=False
    )
    def_refresh_b = await _seed_definition(
        admin_factory, tenant_b, "reporting.refresh_views", max_attempts=2, singleton=False
    )
    def_maint = await _seed_definition(
        admin_factory, tenant_a, "ledger.partition.maintenance", max_attempts=1
    )
    _register_whoami(monkeypatch, "test.scheduler.fallback_stale")
    def_stale = await _seed_definition(
        admin_factory, tenant_a, "test.scheduler.fallback_stale", max_attempts=1
    )
    run_probe = await _seed_run(
        admin_factory,
        tenant_a,
        def_probe,
        run_key="fb-probe",
        cursor={"params": {"marker": "fallback-payload"}},
    )
    run_refresh_a = await _seed_run(admin_factory, tenant_a, def_refresh_a, run_key="fb-refresh-a")
    run_refresh_b = await _seed_run(admin_factory, tenant_b, def_refresh_b, run_key="fb-refresh-b")
    run_maint = await _seed_run(admin_factory, tenant_a, def_maint, run_key="fb-maint")

    now = datetime.now(UTC)
    stale_old = now - timedelta(seconds=600)
    # Three stale RUNNING candidates in one tenant: a per-candidate commit resets SET LOCAL ROLE,
    # so recovery must re-apply the role for every candidate (F3 regression).
    stale_ids = [
        await _seed_run(
            admin_factory,
            tenant_a,
            def_stale,
            run_key=f"fb-stale-{index}",
            status="RUNNING",
            attempt=1,
            started_at=stale_old,
        )
        for index in range(3)
    ]

    # Control plane = app login (no owner DSN); mode detection must choose role_switch.
    scheduler = Scheduler(
        config=_config(concurrency=4),
        control_factory=app_factory,
        control_mode=None,
    )
    try:
        assert await scheduler._ensure_mode() == "role_switch"

        recovered = await scheduler.recover_stale_runs(now)
        assert {row["run_id"] for row in recovered} == {str(run_id) for run_id in stale_ids}, recovered
        for run_id in stale_ids:
            row = await _fetch_run(admin_factory, run_id)
            assert row["status"] == "FAILED", row
            assert row["attempt"] == 1 and row["finished_at"] is not None
            assert "stale_running" in (row["error"] or ""), row

        summary = await scheduler.run_once()
        assert summary["claimed"] == 4, summary
        assert summary["errors"] == 0, summary
        assert summary["outcomes"] == {"succeeded": 3, "failed": 1}, summary

        probe_row = await _fetch_run(admin_factory, run_probe)
        assert probe_row["status"] == "SUCCEEDED", probe_row
        probe = probe_row["result_summary"]["result"]
        assert probe["current_user"] == app_role, probe
        assert probe["tenant_guc"] == str(tenant_a), probe
        assert probe["visible_tenants"] == 2, probe
        assert probe["marker"] == "fallback-payload"

        for run_id in (run_refresh_a, run_refresh_b):
            row = await _fetch_run(admin_factory, run_id)
            assert row["status"] == "SUCCEEDED", row
        for tenant in (tenant_a, tenant_b):
            async with admin_factory() as session:
                freshness = await ReportService(session, tenant_id=str(tenant)).get_freshness(
                    "v_inventory_turnover_inputs"
                )
            assert freshness["refresh_status"] == "SUCCEEDED", (tenant, freshness)
            assert freshness["degraded"] is False, (tenant, freshness)

        # Fallback (non-owner) cannot run partition DDL: bounded FAILED with actionable handler error.
        maint_row = await _fetch_run(admin_factory, run_maint)
        assert maint_row["status"] == "FAILED", maint_row
        assert maint_row["attempt"] == 1 and maint_row["finished_at"] is not None
        assert "partition maintenance requires a DB role" in (maint_row["error"] or ""), maint_row["error"]
    finally:
        await scheduler.aclose()
