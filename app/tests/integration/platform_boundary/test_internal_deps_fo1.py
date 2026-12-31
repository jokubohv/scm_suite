"""Live-DB integration tests for the real ``GET /internal/deps`` metrics (FO1).

Runs against a disposable production-like database (non-superuser RLS app login created before
migrations) so every query in the route executes with the real app-role grants. Verifies:

* ``migrations_head`` comes from ``public.alembic_version`` (not the old hardcoded 0031 value);
* ``outbox.depth``/``oldest_age_s``/``failed`` and ``jobs.queued``/``running``/``oldest_pending_s``
  reflect real rows across tenants (global metrics via the pinned aggregate helper) and change when
  rows are added;
* ``scheduler.last_tick`` is derived from real ``platform.job_run`` start/finish timestamps and
  ``leader`` names the external scheduler service;
* the response keeps its existing shape (additive fields only), exposes aggregates only, and auth is
  unchanged: anonymous -> 401, wrong scope -> 403 FORBIDDEN_SCOPE, platform.internal -> 200.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import asyncpg
import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app import __version__
from app.api.deps import Principal, get_current_principal, get_request_db
from app.api.errors import install_error_handlers
from app.api.main import create_app
from app.api.routers.platform import internal as internal_router
from app.tests.utils.outbox_relay_fixtures import (
    ProdDatabase,
    insert_job_definition,
    insert_job_run,
    insert_outbox,
    prod_like_database,
    seed_tenant,
)

pytestmark = pytest.mark.integration

DEPS = "/internal/deps"


def _principal(scopes: set[str]) -> Principal:
    return Principal(
        identity_id=str(uuid.uuid4()),
        app_user_id=str(uuid.uuid4()),
        tenant_id=str(uuid.uuid4()),
        token_version=0,
        scopes=frozenset(scopes),
    )


def _app_for(session: AsyncSession, principal: Principal) -> FastAPI:
    """Mount the real internal router with the real route dependencies, overriding only auth/session."""
    app = FastAPI()
    install_error_handlers(app)
    app.include_router(internal_router.router)

    async def _override_db() -> Any:
        yield session

    app.dependency_overrides[get_request_db] = _override_db
    app.dependency_overrides[get_current_principal] = lambda: principal
    return app


@pytest.fixture()
async def deps_db() -> Any:
    try:
        async with prod_like_database("inv_deps_fo1") as db:
            yield db
    except asyncpg.InsufficientPrivilegeError as exc:  # pragma: no cover - privilege-limited CI
        pytest.skip(f"database role cannot create login roles; prod-like deps test skipped ({exc})")


def test_internal_deps_auth_is_unchanged() -> None:
    # Anonymous request is rejected before any handler/DB work (platform.internal scope required).
    with TestClient(create_app()) as client:
        response = client.get(DEPS)
    assert response.status_code == 401
    assert response.headers.get("content-type", "").startswith("application/problem+json")


async def test_internal_deps_returns_real_metrics_as_app_role(deps_db: ProdDatabase) -> None:
    admin = await asyncpg.connect(deps_db.admin_dsn)
    engine = create_async_engine(deps_db.app_async_dsn, poolclass=NullPool)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        now = datetime.now(UTC)
        t1, t2 = uuid.uuid4(), uuid.uuid4()
        await seed_tenant(admin, t1)
        await seed_tenant(admin, t2)
        # Global outbox: 2 pending across two tenants (one poison at attempts=5) + 1 published.
        pending_old = await insert_outbox(admin, tenant_id=t1, occurred_at=now - timedelta(seconds=70))
        pending_poison = await insert_outbox(
            admin, tenant_id=t2, occurred_at=now - timedelta(seconds=20), attempts=5
        )
        await insert_outbox(
            admin, tenant_id=t2, occurred_at=now - timedelta(seconds=300), published_at=now, attempts=1
        )
        # Jobs across tenants: 2 QUEUED, 1 RUNNING, 1 SUCCEEDED; latest real tick = now - 15s.
        def_t1 = await insert_job_definition(admin, t1, name="fo1.deps.job")
        def_t2 = await insert_job_definition(admin, t2, name="fo1.deps.job")
        await insert_job_run(
            admin, tenant_id=t1, definition_id=def_t1, status="QUEUED", created_at=now - timedelta(seconds=45)
        )
        await insert_job_run(
            admin, tenant_id=t2, definition_id=def_t2, status="QUEUED", created_at=now - timedelta(seconds=5)
        )
        await insert_job_run(
            admin,
            tenant_id=t1,
            definition_id=def_t1,
            status="RUNNING",
            created_at=now - timedelta(seconds=25),
            started_at=now - timedelta(seconds=15),
        )
        await insert_job_run(
            admin,
            tenant_id=t1,
            definition_id=def_t1,
            status="SUCCEEDED",
            created_at=now - timedelta(seconds=90),
            started_at=now - timedelta(seconds=80),
            finished_at=now - timedelta(seconds=60),
        )
        alembic_head = await admin.fetchval("SELECT version_num FROM public.alembic_version")
        assert alembic_head

        async with factory() as session:
            # Wrong scope: denied (403), no metrics leaked.
            wrong_app = _app_for(session, _principal({"platform.audit.read"}))
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=wrong_app), base_url="http://testserver"
            ) as client:
                denied = await client.get(DEPS)
            assert denied.status_code == 403, denied.text
            assert denied.json()["code"] == "FORBIDDEN_SCOPE"

            # Correct service scope: real metrics.
            app = _app_for(session, _principal({"platform.internal"}))
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://testserver"
            ) as client:
                response = await client.get(DEPS)
                assert response.status_code == 200, response.text
                body = response.json()
                assert body["platform_version"] == __version__
                assert body["plan_version"] == "1.5.0"
                assert body["metrics_scope"] == "global"
                assert body["migrations_head"] == alembic_head
                assert body["migrations_head"] != "0031_count_post_txn_idx"
                # Existing keys are preserved; additive keys are allowed.
                assert {"depth", "oldest_age_s", "failed"} <= set(body["outbox"])
                assert {"queued", "running", "oldest_pending_s"} <= set(body["jobs"])
                assert {"leader", "last_tick"} <= set(body["scheduler"])
                assert body["outbox"]["depth"] == 2
                assert body["outbox"]["failed"] == 1
                assert 40.0 <= body["outbox"]["oldest_age_s"] <= 120.0
                assert body["jobs"]["queued"] == 2
                assert body["jobs"]["running"] == 1
                assert 25.0 <= body["jobs"]["oldest_pending_s"] <= 90.0
                assert body["scheduler"]["leader"] == "scheduler"
                tick = datetime.fromisoformat(body["scheduler"]["last_tick"])
                expected_tick = now - timedelta(seconds=15)
                assert abs((tick - expected_tick).total_seconds()) < 10.0
                assert abs((tick - datetime.now(UTC)).total_seconds()) > 5.0  # real DB state, not now()
                # Aggregates only: no tenant ids / event rows / job run ids leak.
                raw = response.text
                for key in ("tenant_id", str(t1), str(t2), str(pending_old["event_id"]), str(pending_poison["event_id"])):
                    assert key not in raw

                # Values change when the underlying rows change (still global across tenants).
                await insert_outbox(admin, tenant_id=t1, occurred_at=now - timedelta(seconds=10))
                await insert_job_run(
                    admin, tenant_id=t2, definition_id=def_t2, status="QUEUED", created_at=now - timedelta(seconds=1)
                )
                changed = (await client.get(DEPS)).json()
                assert changed["outbox"]["depth"] == 3
                assert changed["jobs"]["queued"] == 3
                assert changed["migrations_head"] == alembic_head
    finally:
        await admin.close()
        await engine.dispose()
