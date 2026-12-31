"""Disposable-Postgres helpers for the P4-3b provenance-gate integration tests.

Creates a throwaway database on the server named by ``PROVENANCE_TEST_DSN`` / ``TEST_DATABASE_URL`` /
``DATABASE_URL``, migrates it to the repo head, and runs ``tools/provenance_checks.py`` as a
separate process. Never point these tests at production: the database is created and dropped by the
test module.
"""

from __future__ import annotations

import os
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from app.tests.utils.migration_lock import serialized_migrations

ROOT = Path(__file__).resolve().parents[4]
TOOL = ROOT / "tools" / "provenance_checks.py"
DSN_ENV_NAMES = ("PROVENANCE_TEST_DSN", "TEST_DATABASE_URL", "DATABASE_URL")


def normalise_dsn(raw: str) -> str:
    dsn = (raw or "").strip()
    for prefix in (
        "postgresql+asyncpg://",
        "postgresql+psycopg://",
        "postgresql+psycopg2://",
        "postgres+asyncpg://",
    ):
        if dsn.startswith(prefix):
            return "postgresql://" + dsn[len(prefix) :]
    if dsn.startswith("postgres://"):
        return "postgresql://" + dsn[len("postgres://") :]
    return dsn


def resolve_test_dsn() -> str | None:
    for name in DSN_ENV_NAMES:
        value = os.environ.get(name)
        if value and value.strip():
            return normalise_dsn(value)
    return None


def with_database(dsn: str, database: str) -> str:
    parts = urlsplit(normalise_dsn(dsn))
    return urlunsplit((parts.scheme, parts.netloc, f"/{database}", parts.query, parts.fragment))


async def create_temp_db(base_dsn: str, prefix: str = "inv_p4_prov_gate") -> tuple[str, str]:
    import asyncpg
    import pytest

    db_name = f"{prefix}_{uuid.uuid4().hex[:12]}"
    temp_dsn = with_database(base_dsn, db_name)
    try:
        admin = await asyncpg.connect(with_database(base_dsn, "postgres"))
    except (OSError, asyncpg.PostgresError) as exc:
        pytest.skip(f"Postgres unavailable; provenance gate DB tests skipped ({exc})")
    try:
        await admin.execute(f'CREATE DATABASE "{db_name}"')
    except asyncpg.PostgresError as exc:
        pytest.skip(f"Postgres role cannot CREATE DATABASE; provenance gate DB tests skipped ({exc})")
    finally:
        await admin.close()
    return db_name, temp_dsn


async def drop_temp_db(base_dsn: str, db_name: str) -> None:
    import asyncpg

    try:
        admin = await asyncpg.connect(with_database(base_dsn, "postgres"))
    except (OSError, asyncpg.PostgresError):
        return
    try:
        await admin.execute(f'DROP DATABASE IF EXISTS "{db_name}" WITH (FORCE)')
    finally:
        await admin.close()


def run_alembic(dsn: str, *args: str) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["ALEMBIC_DATABASE_URL"] = dsn
    env.pop("DATABASE_URL", None)
    with serialized_migrations():
        return subprocess.run(
            [sys.executable, "-m", "alembic", "-c", "alembic.ini", *args],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=300,
        )


def run_provenance_tool(dsn: str, *args: str, timeout: int = 180) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(TOOL), "--dsn", dsn, *args],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


async def fetch_scalar(conn: Any, sql: str, *args: Any) -> Any:
    return await conn.fetchval(sql, *args)
