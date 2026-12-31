"""Shared disposable-Postgres helpers for the FO1 outbox-relay tests.

Builds a production-like database: a non-superuser LOGIN role (``outbox_app_<hex>``) that is a member
of ``platform_app`` / ``platform_auth`` / ``finance_adapter`` — like ``inventory_app`` in
``deployment/provision-db-roles.sh`` — created **before** the migration chain runs, so grants and
RLS apply exactly as in production. The migration role/owner is the cluster admin used by
``TEST_DATABASE_URL`` (the table owner; never the app login). Everything lives in a throwaway
database + throwaway role that are removed afterwards.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlparse, urlunparse

import asyncpg

from app.tests.utils.migration_lock import serialized_migrations
from app.tests.utils.phase2_fixtures import create_temp_db, drop_temp_db, raw_url, run_alembic

ROLE_LOCK_KEY = "outbox_fo1_role_fixture"


def admin_dsn() -> str:
    return raw_url().rsplit("/", 1)[0] + "/postgres"


def app_dsn_for(url: str, app_role: str, password: str) -> str:
    parsed = urlparse(url)
    netloc = f"{app_role}:{password}@{parsed.hostname}:{parsed.port}"
    return urlunparse(parsed._replace(netloc=netloc))


@asynccontextmanager
async def prod_like_database(prefix: str, *, target: str = "head") -> AsyncIterator[ProdDatabase]:
    """Create prod-like roles + a fresh DB migrated to ``target``; clean both up afterwards."""
    app_role = f"outbox_app_{uuid.uuid4().hex[:10]}"
    password = f"pw{uuid.uuid4().hex[:16]}"
    role_conn = await asyncpg.connect(admin_dsn())
    with serialized_migrations():
        try:
            await role_conn.execute("SELECT pg_advisory_lock(hashtext($1))", ROLE_LOCK_KEY)
            for role in ("platform_app", "platform_auth", "finance_adapter"):
                await role_conn.execute(
                    f"DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{role}') "
                    f"THEN CREATE ROLE {role} NOLOGIN; END IF; END $$;"
                )
            # Production bootstrap marks the auth service role BYPASSRLS (0030 does the same).
            await role_conn.execute("ALTER ROLE platform_auth BYPASSRLS")
            await role_conn.execute(f'DROP ROLE IF EXISTS "{app_role}"')
            await role_conn.execute(
                f'CREATE ROLE "{app_role}" LOGIN PASSWORD \'{password}\' '
                "IN ROLE platform_app, platform_auth, finance_adapter"
            )
        finally:
            try:
                await role_conn.execute("SELECT pg_advisory_unlock(hashtext($1))", ROLE_LOCK_KEY)
            finally:
                await role_conn.close()

    db_name: str | None = None
    try:
        db_name, temp_url = await create_temp_db(prefix)
        upgrade = await asyncio.to_thread(upgrade_with_retry, temp_url, target)
        if upgrade.returncode != 0:
            raise AssertionError(
                f"alembic upgrade {target} failed:\n{upgrade.stdout[-3000:]}\n{upgrade.stderr[-6000:]}"
            )
        created = ProdDatabase(
            db_name=db_name,
            admin_dsn=temp_url,
            app_dsn=app_dsn_for(temp_url, app_role, password),
            app_async_dsn="postgresql+asyncpg://" + app_dsn_for(temp_url, app_role, password)[len("postgresql://"):],
            app_role=app_role,
            password=password,
        )
        yield created
    finally:
        if db_name is not None:
            await drop_temp_db(db_name)
        drop_conn = None
        try:
            drop_conn = await asyncpg.connect(admin_dsn())
            await drop_conn.execute(f'DROP ROLE IF EXISTS "{app_role}"')
        except Exception:  # noqa: BLE001 - best-effort cleanup of the per-test login role
            pass
        finally:
            if drop_conn is not None:
                await drop_conn.close()


@dataclass(frozen=True, slots=True)
class ProdDatabase:
    db_name: str
    admin_dsn: str
    app_dsn: str
    app_async_dsn: str
    app_role: str
    password: str


def upgrade_with_retry(url: str, target: str, *, attempts: int = 4) -> Any:
    """Run ``alembic upgrade <target>``; retry transient cluster-role races in parallel test runs."""
    result = None
    for attempt in range(attempts):
        result = run_alembic(url, "upgrade", target)
        if result.returncode == 0:
            return result
        output = result.stdout + result.stderr
        if "tuple concurrently updated" not in output and "deadlock detected" not in output:
            return result
        time.sleep(0.5 * (attempt + 1))
    return result


async def seed_tenant(conn: Any, tenant_id: uuid.UUID, *, code: str | None = None) -> None:
    await conn.execute(
        "INSERT INTO platform.tenant (id, tenant_id, code, name, base_currency_code, timezone, status, "
        " negative_inventory_policy, rounding_mode, retention_ledger_years, settings, version, created_at, updated_at) "
        "VALUES ($1, $1, $2, $3, 'USD', 'UTC', 'ACTIVE', 'ALLOW', 'PER_MOVEMENT', 7, '{}'::jsonb, 1, now(), now())",
        tenant_id,
        code or f"FO1-{tenant_id.hex[:10].upper()}",
        f"FO1 tenant {tenant_id.hex[:8]}",
    )


async def insert_outbox(
    conn: Any,
    *,
    tenant_id: uuid.UUID,
    occurred_at: datetime | None = None,
    attempts: int = 0,
    published_at: datetime | None = None,
    payload: dict[str, Any] | None = None,
    event_type: str = "order.demand.changed",
    event_id: uuid.UUID | None = None,
    row_id: uuid.UUID | None = None,
) -> dict[str, Any]:
    """Insert one partition-routed outbox row as the owner; returns identifiers used by tests."""
    row_id = row_id or uuid.uuid4()
    event_id = event_id or uuid.uuid4()
    occurred_at = occurred_at or datetime.now(UTC)
    payload_text = json.dumps(
        payload if payload is not None else {"event_id": str(event_id), "data": {"qty": 1}}
    )
    await conn.execute(
        "INSERT INTO platform.outbox_event "
        " (id, tenant_id, event_id, aggregate_type, aggregate_id, aggregate_version, event_type, "
        "  event_version, payload, occurred_at, attempts, published_at, last_error) "
        "VALUES ($1, $2, $3, 'order_demand', $4, 1, $5, '1.0.0', $6::jsonb, $7, $8, $9, NULL)",
        row_id,
        tenant_id,
        event_id,
        uuid.uuid4(),
        event_type,
        payload_text,
        occurred_at,
        attempts,
        published_at,
    )
    return {"id": row_id, "event_id": event_id, "occurred_at": occurred_at, "tenant_id": tenant_id}


async def insert_job_definition(
    conn: Any, tenant_id: uuid.UUID, *, name: str = "fo1.test.job", definition_id: uuid.UUID | None = None
) -> uuid.UUID:
    definition_id = definition_id or uuid.uuid4()
    await conn.execute(
        "INSERT INTO platform.job_definition "
        " (id, tenant_id, name, queue, handler, timeout_seconds, max_attempts, singleton, is_enabled, version) "
        "VALUES ($1, $2, $3, 'default', 'tests.noop', 60, 3, true, true, 1)",
        definition_id,
        tenant_id,
        name,
    )
    return definition_id


async def insert_job_run(
    conn: Any,
    *,
    tenant_id: uuid.UUID,
    definition_id: uuid.UUID,
    status: str,
    created_at: datetime | None = None,
    started_at: datetime | None = None,
    finished_at: datetime | None = None,
    run_key: str | None = None,
) -> uuid.UUID:
    run_id = uuid.uuid4()
    created_at = created_at or datetime.now(UTC)
    await conn.execute(
        "INSERT INTO platform.job_run "
        " (id, tenant_id, job_definition_id, run_key, status, attempt, started_at, finished_at, "
        "  created_at, updated_at, version) "
        "VALUES ($1, $2, $3, $4, $5, 1, $6, $7, $8, $8, 1)",
        run_id,
        tenant_id,
        definition_id,
        run_key or f"fo1-{run_id.hex}",
        status,
        started_at,
        finished_at,
        created_at,
    )
    return run_id
