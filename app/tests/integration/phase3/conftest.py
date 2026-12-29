"""Fixtures for Phase 3 gate-runner integration tests (disposable Postgres only).

A single throwaway database is created, migrated to head, and dropped per test module. Each test
seeds its own tenant fixture, so tests stay isolated through the runner's ``--tenant`` filter while
sharing the (relatively slow) migration step.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator

import asyncpg
import pytest

from app.tests.integration.phase3._helpers import (
    create_temp_db,
    drop_temp_db,
    resolve_test_dsn,
    run_alembic,
)


@pytest.fixture(scope="module")
def phase3_db() -> Iterator[str]:
    base_dsn = resolve_test_dsn()
    if not base_dsn:
        pytest.skip(
            "no disposable Postgres DSN (set PHASE3_CHECKS_TEST_DSN or TEST_DATABASE_URL); "
            "Phase 3 runner integration tests skipped"
        )
    try:
        db_name, temp_dsn = asyncio.run(create_temp_db(base_dsn))
    except Exception as exc:  # pragma: no cover - environmental skip path
        pytest.skip(f"cannot create disposable Postgres database: {exc}")
    try:
        upgraded = run_alembic(temp_dsn, "upgrade", "head")
        assert upgraded.returncode == 0, upgraded.stdout + upgraded.stderr
        yield temp_dsn
    finally:
        try:
            asyncio.run(drop_temp_db(base_dsn, db_name))
        except Exception:  # pragma: no cover - defensive cleanup
            pass


@pytest.fixture()
async def pg_conn(phase3_db: str) -> AsyncIterator[asyncpg.Connection]:
    conn = await asyncpg.connect(phase3_db)
    try:
        yield conn
    finally:
        await conn.close()
