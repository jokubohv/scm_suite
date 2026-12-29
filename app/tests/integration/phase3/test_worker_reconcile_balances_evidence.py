"""W3 — scheduled-job observation evidence for ``ledger.reconcile_balances``.

Decision (OPEN-DECISIONS W3): scheduled dispatch is external (cron/RQ drives the seeded job names;
``platform.jobs.scheduler`` is a documented no-op). The observed run path is therefore the real
worker entrypoint ``python -m app.worker --job ledger.reconcile_balances --tenant <uuid>`` executing
the seeded handler. This test starts a **fresh disposable database migrated to head**, seeds the
clean Phase 3 tenant fixture, runs the worker CLI against that tenant and asserts the job result is
non-vacuous and clean. Combined with the worker unit test and F3's over-commit case, this closes the
"job executes/observed" gap on a rebuilt database.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from app.tests.integration.phase3._helpers import (
    create_temp_db,
    drop_temp_db,
    resolve_test_dsn,
    run_alembic,
    seed_clean_fixture,
)

REPO_ROOT = Path(__file__).resolve().parents[4]

pytestmark = pytest.mark.integration


async def test_worker_ledger_reconcile_balances_on_rebuilt_tenant() -> None:
    import asyncpg

    base_dsn = resolve_test_dsn()
    assert base_dsn, "PHASE3_CHECKS_TEST_DSN / TEST_DATABASE_URL required"
    db_name, dsn = await create_temp_db(base_dsn, prefix="inv_p3_w3")
    conn = None
    try:
        up = run_alembic(dsn, "upgrade", "head")
        assert up.returncode == 0, up.stdout + up.stderr
        conn = await asyncpg.connect(dsn)
        ids = await seed_clean_fixture(conn)
        tenant = ids["tenant_id"]
        await conn.close()
        conn = None

        env = dict(os.environ)
        env["ENV"] = "test"
        env["DATABASE_URL"] = dsn.replace("postgresql://", "postgresql+asyncpg://", 1)
        env.pop("TEST_DB_PROFILE", None)
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "app.worker",
                "--job",
                "ledger.reconcile_balances",
                "--tenant",
                str(tenant),
                "--payload",
                "{}",
                "--no-definition",
            ],
            cwd=REPO_ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=180,
        )
        assert proc.returncode == 0, proc.stderr[-2000:] + proc.stdout[-2000:]
        envelope: dict[str, Any] = json.loads(proc.stdout)
        assert envelope["job"] == "ledger.reconcile_balances"
        assert envelope["status"] == "succeeded", envelope
        result = envelope["result"]
        # Non-vacuous: the clean fixture has 5 balance rows (ON_HAND/IN_TRANSIT/serial/lot/...).
        assert result["balances"] >= 5, result
        assert result["detail_balance_mismatch"] == 0, result
        assert result["missing_balances"] == 0 and result["mismatched_balances"] == 0, result
        assert result["negative_balances"] == 0, result
        assert result["availability_mismatch"] == 0, result
        # The fixture is a COMPLETE-mode over-commit tenant; the F3 policy-aware metric sees it.
        assert result["over_committed_balances"] >= 1, result
        assert "error" not in result
    finally:
        if conn is not None:
            await conn.close()
        try:
            await drop_temp_db(base_dsn, db_name)
        except Exception:  # pragma: no cover - defensive cleanup
            pass
