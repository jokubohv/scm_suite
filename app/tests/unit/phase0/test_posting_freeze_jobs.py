"""Phase 0 posting freeze: job-entry guards and worker failure semantics (no database).

The four posting job handlers must raise ``PostingFrozenError`` at the top (before any service/DB
work), and the worker must surface that as a failed job (``JobExecutionError``), not as a
``skipped``/``succeeded`` envelope. A tiny no-op session supplies only the worker envelope's
tenant/lock calls; the handler guard raises before any real query is issued.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any, cast

import pytest

from app.core.config import get_settings
from app.core.jobs.handlers import (
    costing_cogs_true_up_job,
    costing_landedcost_allocate_job,
    costing_standards_revalue_job,
    ledger_import_process_job,
)
from app.core.jobs.types import JobContext
from app.core.posting_freeze import JOB_SCOPES, POSTING_SCOPES, PostingFrozenError
from app.worker import JobExecutionError, JobWorker

HANDLERS = {
    "ledger.import.process": ledger_import_process_job,
    "costing.standards.revalue": costing_standards_revalue_job,
    "costing.cogs.true_up": costing_cogs_true_up_job,
    "costing.landedcost.allocate": costing_landedcost_allocate_job,
}

TENANT = "00000000-0000-0000-0000-0000000000aa"

assert set(HANDLERS) == set(JOB_SCOPES)
assert set(JOB_SCOPES.values()) <= set(POSTING_SCOPES)


@pytest.fixture(autouse=True, scope="module")
def _clear_settings_cache_after_module():
    """Monkeypatch restores env per test; drop any frozen Settings left cached after the module."""
    yield
    get_settings.cache_clear()


def _ctx(job_name: str) -> JobContext:
    # The guard runs before the session is used; None is intentional and keeps this test DB-free.
    return JobContext(session=cast(Any, None), job_name=job_name, tenant_id=TENANT)


class _NoopSession:
    """Just enough AsyncSession surface for the worker envelope (tenant set + advisory lock)."""

    async def execute(self, *args: Any, **kwargs: Any) -> None:
        return None

    async def scalar(self, *args: Any, **kwargs: Any) -> bool:
        return True


@asynccontextmanager
async def _noop_session_factory():
    yield _NoopSession()


@pytest.mark.parametrize("job_name", sorted(JOB_SCOPES))
async def test_handler_guard_raises_for_frozen_scope_without_db_work(
    monkeypatch: pytest.MonkeyPatch, job_name: str
) -> None:
    monkeypatch.setenv("POSTING_FREEZE", JOB_SCOPES[job_name])
    get_settings.cache_clear()
    with pytest.raises(PostingFrozenError) as excinfo:
        await HANDLERS[job_name](_ctx(job_name))
    error = excinfo.value
    assert error.scope == JOB_SCOPES[job_name]
    assert error.code == "POSTING_FROZEN"
    assert error.http_status == 409
    assert job_name in str(error)
    assert "posting is frozen" in str(error)


@pytest.mark.parametrize("job_name", sorted(JOB_SCOPES))
async def test_worker_marks_frozen_job_failed_not_skipped_or_succeeded(
    monkeypatch: pytest.MonkeyPatch, job_name: str
) -> None:
    monkeypatch.setenv("POSTING_FREEZE", JOB_SCOPES[job_name])
    get_settings.cache_clear()
    worker = JobWorker(session_factory=_noop_session_factory, default_max_attempts=1)
    with pytest.raises(JobExecutionError) as excinfo:
        await worker.run_job(job_name, tenant_id=TENANT, use_definition=False)
    failure = excinfo.value
    assert failure.job_name == job_name
    assert failure.attempts == 1
    assert isinstance(failure.cause, PostingFrozenError)
    assert failure.cause.scope == JOB_SCOPES[job_name]
    assert "posting is frozen" in str(failure)


async def test_worker_retries_then_fails_frozen_job(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("POSTING_FREEZE", "imports.post")
    get_settings.cache_clear()
    worker = JobWorker(session_factory=_noop_session_factory, default_max_attempts=2)
    with pytest.raises(JobExecutionError) as excinfo:
        await worker.run_job("ledger.import.process", tenant_id=TENANT, use_definition=False)
    assert excinfo.value.attempts == 2
    assert isinstance(excinfo.value.cause, PostingFrozenError)


async def test_handler_is_not_frozen_when_setting_is_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("POSTING_FREEZE", raising=False)
    get_settings.cache_clear()
    # With no freeze, the guard passes and the handler proceeds until it hits the intentionally
    # absent session; the failure must NOT be the freeze error.
    with pytest.raises(Exception) as excinfo:
        await ledger_import_process_job(_ctx("ledger.import.process"))
    assert not isinstance(excinfo.value, PostingFrozenError)
