"""Review 23 BLOCKER-1 app-role proof: non-owner API login runs the revenue feed + refresh path.

Production connects as ``inventory_app`` (a login role that is a member of ``platform_app``); the
reporting views/matviews are owned by the migration role and ``platform_app`` has only SELECT on the
views, EXECUTE on the refresh functions and DML on ``reporting.revenue_transaction``. This test:

* creates ``platform_app`` plus a unique ``reporting_app_<hex>`` LOGIN role (IN ROLE platform_app)
  **before** running migrations, so the migration grants apply to it exactly like production;
* runs ``alembic upgrade head`` as the migration/admin role (functions stay owned by that role);
* connects as the app login and proves the BLOCKER-1 precondition: a direct
  ``REFRESH MATERIALIZED VIEW`` is denied (permission denied — not the owner);
* proves both SECURITY DEFINER refresh functions succeed under the app role (all five matviews
  refreshed=true, concurrent and non-concurrent) through the ``refresh_materialized_views`` job
  wrapper;
* exercises the real HTTP revenue feed endpoint (``PUT /api/v1/internal/order-boundary/
  revenue-transactions``) under the app login with tenant RLS context, then reads
  ``GET /api/v1/reports/profitability`` and sees the feed's revenue reflected in the refreshed V-12
  (revenue_base/cogs_base/gross_margin), and verifies persistence as the admin role.
"""

from __future__ import annotations

import os
import uuid
from decimal import Decimal
from typing import Any

import asyncpg
import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.api.deps import Principal, get_current_principal, get_db
from app.api.errors import install_error_handlers
from app.api.routers.platform import boundary as boundary_router
from app.api.routers.reporting.router import router as reporting_router
from app.modules.reporting.refresh import refresh_materialized_views
from app.tests.utils.migration_lock import serialized_migrations
from app.tests.utils.phase2_fixtures import (
    SYSTEM_TENANT_ID,
    create_temp_db,
    drop_temp_db,
    raw_url,
    run_alembic,
    seed_core,
)

pytestmark = pytest.mark.integration

APP_MATVIEWS = {
    "v_inventory_valuation_detail",
    "v_inventory_turnover_inputs",
    "v_inventory_profitability_inputs",
    "v_manufacturing_workbench",
    "v_available_to_build",
}
FEED_PATH = "/api/v1/internal/order-boundary/revenue-transactions"
APP_SCOPES = frozenset(
    {"reporting.read", "reporting.cost.view", "reporting.export", "platform.internal"}
)
ROLE_LOCK_KEY = "reporting_app_role_fixture"


def _admin_dsn(url: str) -> str:
    return url.rsplit("/", 1)[0] + "/postgres"


async def _create_roles(
    admin_conn: Any,
    app_role: str,
    password: str | None,
    *,
    create_platform_app: bool,
    create_platform_auth: bool = False,
) -> None:
    """Create platform_app (if absent) and the unique app login role before migration runs.

    ``platform_auth`` is only created when ``TEST_PLATFORM_AUTH_BOOTSTRAP`` opts in (or already
    exists on the cluster): migration tests create temp DBs concurrently and the historical 0030
    ``ALTER ROLE platform_auth BYPASSRLS`` can raise ``tuple concurrently updated`` when a
    cluster-shared role exists during parallel migration runs. When the role exists (full
    production-like bootstrap, or opt-in), the test still asserts the amended-0044 revoke.
    """
    await admin_conn.execute("SELECT pg_advisory_lock(hashtext($1))", ROLE_LOCK_KEY)
    with serialized_migrations():
        try:
            if create_platform_app:
                await admin_conn.execute(
                    "DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'platform_app') "
                    "THEN CREATE ROLE platform_app NOLOGIN; END IF; END $$;"
                )
            # Production-like role bootstrap (deployment/provision-db-roles.sh): 0030 grants this role
            # blanket DML on platform tables; amended 0044 must revoke UPDATE/DELETE on append-only ones.
            if create_platform_auth:
                await admin_conn.execute(
                    "DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'platform_auth') "
                    "THEN CREATE ROLE platform_auth NOLOGIN BYPASSRLS; END IF; END $$;"
                )
            await admin_conn.execute(f'DROP ROLE IF EXISTS "{app_role}"')
            ddl = f'CREATE ROLE "{app_role}" LOGIN IN ROLE platform_app'
            if password:
                ddl += " PASSWORD '" + password.replace("'", "''") + "'"
            await admin_conn.execute(ddl)
        finally:
            await admin_conn.execute("SELECT pg_advisory_unlock(hashtext($1))", ROLE_LOCK_KEY)


async def _drop_role(admin_dsn: str, app_role: str) -> None:
    conn = None
    try:
        conn = await asyncpg.connect(admin_dsn)
        await conn.execute(f'DROP ROLE IF EXISTS "{app_role}"')
    except Exception:  # noqa: BLE001 - best-effort cleanup of the per-test login role
        pass
    finally:
        if conn is not None:
            await conn.close()


async def test_app_role_can_refresh_and_feed_revenue_into_profitability() -> None:
    admin_conn: Any = None
    app_engine: Any = None
    db_name: str | None = None
    app_role = f"reporting_app_{uuid.uuid4().hex[:10]}"
    admin_dsn = _admin_dsn(raw_url())
    role_conn: Any = None
    # Opt-in full role bootstrap (set TEST_PLATFORM_AUTH_BOOTSTRAP=1); if the role already exists it
    # is exercised regardless (see _create_roles docstring).
    bootstrap_platform_auth = os.environ.get("TEST_PLATFORM_AUTH_BOOTSTRAP", "").strip().lower() in {
        "1", "true", "yes", "on",
    }
    created_platform_auth = False
    try:
        db_name, temp_url = await create_temp_db("inv_d13_approle")
        raw = make_url(raw_url().rsplit("/", 1)[0] + f"/{db_name}")
        # Create platform_app + the app login role BEFORE the migration so 0001-0044 grants apply.
        role_conn = await asyncpg.connect(admin_dsn)
        try:
            platform_auth_existed = await role_conn.fetchval(
                "SELECT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'platform_auth')"
            )
            created_platform_auth = bootstrap_platform_auth and not platform_auth_existed
            await _create_roles(
                role_conn, app_role, raw.password,
                create_platform_app=not await role_conn.fetchval(
                    "SELECT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'platform_app')"
                ),
                create_platform_auth=created_platform_auth,
            )
        except asyncpg.InsufficientPrivilegeError as exc:
            pytest.skip(f"database role cannot create login roles; app-role proof skipped ({exc})")
        finally:
            await role_conn.close()
            role_conn = None

        up = run_alembic(temp_url, "upgrade", "head")
        assert up.returncode == 0, up.stdout + up.stderr

        admin_conn = await asyncpg.connect(temp_url)
        assert await admin_conn.fetchval("select version_num from public.alembic_version") == "0051_receiving_requirements"
        # The functions are owned by the migration/admin role and executable by the app login.
        assert await admin_conn.fetchval(
            "SELECT has_function_privilege($1, 'reporting.refresh_materialized_views(boolean)', 'EXECUTE')",
            app_role,
        ) is True
        assert await admin_conn.fetchval(
            "SELECT has_function_privilege($1, 'reporting.refresh_profitability_inputs()', 'EXECUTE')",
            app_role,
        ) is True
        assert await admin_conn.fetchval(
            "SELECT has_table_privilege($1, 'reporting.revenue_transaction', 'INSERT')", app_role
        ) is True
        # Review 23 addendum (pre-existing MAJOR): platform_auth (created before migration) keeps
        # SELECT/INSERT on append-only platform tables but loses UPDATE/DELETE (0030 blanket grant
        # revoked by 0044; deploy-app.sh applies the same revoke after its existing-db grant).
        if await admin_conn.fetchval(
            "SELECT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'platform_auth')"
        ):
            for append_only in (
                "audit_event", "outbox_event", "finance_journal_intent", "approval_action", "document_link",
            ):
                qualified = f"platform.{append_only}"
                for privilege in ("SELECT", "INSERT"):
                    assert await admin_conn.fetchval(
                        "SELECT has_table_privilege('platform_auth', $1, $2)", qualified, privilege
                    ) is True, (qualified, privilege)
                for privilege in ("UPDATE", "DELETE"):
                    assert await admin_conn.fetchval(
                        "SELECT has_table_privilege('platform_auth', $1, $2)", qualified, privilege
                    ) is False, (qualified, privilege)

        # Seed COGS (item_cost + cost entries, no line -> location from item_cost) as the admin role.
        core = await seed_core(admin_conn)
        tenant = str(SYSTEM_TENANT_ID)
        item_id, location_id = core["item_id"], core["location_id"]
        item_cost_id = uuid.uuid4()
        await admin_conn.execute(
            "INSERT INTO costing.item_cost "
            "(id, tenant_id, item_id, location_id, costing_method, qty_on_hand, value_base, avg_cost) "
            "VALUES ($1, $2, $3, $4, 'AVERAGE', 4, 40, 10)",
            item_cost_id, SYSTEM_TENANT_ID, item_id, location_id,
        )
        for seq, movement, qty, value in ((1, "IN", 5, 50), (2, "OUT", -1, -10)):
            await admin_conn.execute(
                "INSERT INTO costing.cost_ledger_entry "
                "(id, tenant_id, entry_seq, item_cost_id, movement_type, qty_delta, unit_cost, value_delta, "
                " costing_method, effective_date) "
                "VALUES ($1, $2, $3, $4, $5, $6, 10, $7, 'AVERAGE', DATE '2026-11-05')",
                uuid.uuid4(), SYSTEM_TENANT_ID, seq, item_cost_id, movement, qty, value,
            )
        await admin_conn.execute("REFRESH MATERIALIZED VIEW reporting.v_inventory_profitability_inputs")
        before = await admin_conn.fetchrow(
            "SELECT revenue_base, cogs_base FROM reporting.v_inventory_profitability_inputs "
            "WHERE item_id = $1 AND location_id = $2 AND period_start = DATE '2026-11-01'",
            item_id, location_id,
        )
        assert before is not None and float(before["revenue_base"]) == 0.0 and float(before["cogs_base"]) == 10.0

        app_url = URL.create(
            "postgresql+asyncpg", username=app_role, password=raw.password,
            host=raw.host, port=raw.port, database=db_name,
        )
        app_engine = create_async_engine(app_url)

        # 1. Refresh path + blocker precondition under the app login.
        async with app_engine.connect() as conn:
            tr = await conn.begin()
            await conn.execute(text("SELECT set_config('app.tenant_id', :t, true)"), {"t": tenant})
            async with AsyncSession(
                bind=conn, expire_on_commit=False, join_transaction_mode="create_savepoint"
            ) as session:
                me = (
                    await session.execute(
                        text("SELECT current_user, pg_has_role(current_user, 'platform_app', 'USAGE')")
                    )
                ).one()
                assert me[0] == app_role and me[1] is True
                matview_owner = (
                    await session.execute(
                        text(
                            "SELECT pg_get_userbyid(relowner) FROM pg_class "
                            "WHERE oid = 'reporting.v_inventory_profitability_inputs'::regclass"
                        )
                    )
                ).scalar_one()
                assert matview_owner not in {app_role, "platform_app"}
                # BLOCKER-1 precondition: the app login cannot REFRESH the migration-role matview.
                with pytest.raises(DBAPIError) as denied:
                    async with session.begin_nested():
                        await session.execute(
                            text("REFRESH MATERIALIZED VIEW reporting.v_inventory_profitability_inputs")
                        )
                # PG17: "permission denied for materialized view ..."; PG16: "must be owner of
                # materialized view ..." (both deny the non-owner app login).
                denied_text = str(denied.value).lower()
                assert "permission denied" in denied_text or "must be owner of materialized view" in denied_text
                # Both refresh modes of the job wrapper succeed through the SECURITY DEFINER function.
                for concurrent in (False, True):
                    rows = await refresh_materialized_views(session, concurrent=concurrent)
                    assert {row["view_name"] for row in rows} == APP_MATVIEWS
                    assert all(row["refreshed"] is True for row in rows), (concurrent, rows)
            await tr.rollback()

        # 2. Real HTTP revenue feed under the app login; V-12 reflects revenue immediately.
        async with app_engine.connect() as conn:
            tr = await conn.begin()
            await conn.execute(text("SELECT set_config('app.tenant_id', :t, true)"), {"t": tenant})
            session = AsyncSession(
                bind=conn, expire_on_commit=False, join_transaction_mode="create_savepoint"
            )
            app = FastAPI()
            install_error_handlers(app)
            app.include_router(reporting_router)
            app.include_router(boundary_router.router)

            async def _get_db() -> Any:
                yield session

            principal = Principal(
                identity_id=str(uuid.uuid4()), app_user_id=None, tenant_id=tenant, token_version=0,
                scopes=APP_SCOPES,
            )
            app.dependency_overrides[get_db] = _get_db
            app.dependency_overrides[get_current_principal] = lambda: principal
            try:
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://test"
                ) as client:
                    fed = await client.put(
                        FEED_PATH,
                        json={"rows": [{
                            "transaction_number": "APP-ROLE-1",
                            "line_number": 1,
                            "transaction_date": "2026-11-10",
                            "item_id": str(item_id),
                            "location_id": str(location_id),
                            "quantity_sold": "3",
                            "sales_price": "15",
                            "total_revenue": "45",
                            "currency_code": "USD",
                            "external_ref": "APP-EXT",
                        }]},
                        headers={"Idempotency-Key": uuid.uuid4().hex},
                    )
                    assert fed.status_code == 200, fed.text
                    body = fed.json()
                    assert body["row_count"] == 1
                    assert Decimal(body["total_revenue"]) == Decimal("45")
                    assert body["currencies"] == ["USD"]

                    profit = await client.get("/api/v1/reports/profitability")
                    assert profit.status_code == 200, profit.text
                    rows = [
                        row for row in profit.json()["items"]
                        if row["item_id"] == str(item_id) and row["location_id"] == str(location_id)
                    ]
                    assert len(rows) == 1, profit.json()["items"]
                    assert rows[0]["revenue_base"] == "45.000000000000"
                    assert Decimal(rows[0]["cogs_base"]) == Decimal("10")
                    assert Decimal(rows[0]["gross_margin"]) == Decimal("35")
                    assert rows[0]["period_start"] == "2026-11-01"

                    detail = await client.get("/api/v1/reports/revenue-detail")
                    assert detail.status_code == 200, detail.text
                    assert [row["transaction_number"] for row in detail.json()["items"]] == ["APP-ROLE-1"]
                # Commit the API session (releases its savepoint into the outer transaction) so the
                # app-role feed + refreshed V-12 are persisted when the outer transaction commits.
                await session.commit()
            finally:
                await session.close()
                await tr.commit()

        # Persisted as the admin role too: row + refreshed V-12.
        persisted = await admin_conn.fetchrow(
            "SELECT revenue_base, cogs_base, gross_margin FROM reporting.v_inventory_profitability_inputs "
            "WHERE item_id = $1 AND location_id = $2 AND period_start = DATE '2026-11-01'",
            item_id, location_id,
        )
        assert float(persisted["revenue_base"]) == 45.0
        assert float(persisted["cogs_base"]) == 10.0
        assert float(persisted["gross_margin"]) == 35.0
        assert await admin_conn.fetchval(
            "SELECT count(*) FROM reporting.revenue_transaction WHERE transaction_number = 'APP-ROLE-1'"
        ) == 1
    finally:
        if app_engine is not None:
            await app_engine.dispose()
        if admin_conn is not None:
            await admin_conn.close()
        if db_name is not None:
            await drop_temp_db(db_name)
        await _drop_role(admin_dsn, app_role)
        if created_platform_auth:
            await _drop_role(admin_dsn, "platform_auth")
