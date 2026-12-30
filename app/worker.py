"""Job worker execution engine: resolve seeded job names from ``app.core.jobs`` and execute them.

The worker owns the execution envelope that feature-set services do not: one tenant-scoped DB
transaction per attempt, ``app.tenant_id`` for RLS, an advisory lock for singleton jobs, per-job
timeout from ``platform.job_definition``, and the standard result envelope.

Scheduled dispatch of ``platform.job_run`` rows (and cron scheduling of job definitions) is owned by
the external scheduler process in :mod:`app.workers.scheduler`; this module exposes both the
multi-attempt :meth:`JobWorker.run_job` (manual/RQ/CLI path) and the single-attempt
:meth:`JobWorker.run_attempt` the scheduler composes with its own run-row lifecycle.

Usage::

    python -m app.worker --list
    python -m app.worker --job reporting.refresh_views --tenant <uuid> --payload '{"concurrent": false}'
    python -m app.workers.scheduler --once
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import time
from collections.abc import Callable, Mapping
from typing import Any

from sqlalchemy import text

from app.core.jobs import (
    JobContext,
    JobKind,
    JobSpec,
    UnknownJobError,
    coverage_summary,
    get_spec,
    list_jobs,
)
from app.core.jobs.types import JobHandler
from app.db.session import session_scope

__all__ = [
    "JobExecutionError",
    "JobSingletonBusy",
    "JobWorker",
    "UnknownJobError",
    "main",
]

log = logging.getLogger("app.worker")

SessionFactory = Callable[[], Any]
DEFAULT_TIMEOUT_SECONDS = 300.0
DEFAULT_MAX_ATTEMPTS = 3
SYSTEM_TENANT_ID = "00000000-0000-0000-0000-000000000000"


class JobExecutionError(RuntimeError):
    """Raised after all worker attempts for a job fail."""

    code = "JOB_EXECUTION_FAILED"

    def __init__(self, job_name: str, attempts: int, cause: Exception) -> None:
        super().__init__(f"job {job_name!r} failed after {attempts} attempt(s): {cause}")
        self.job_name = job_name
        self.attempts = attempts
        self.cause = cause


class JobSingletonBusy(RuntimeError):
    """Raised by :meth:`JobWorker.run_attempt` when another run holds the singleton job lock.

    ``run_job`` maps this to its historical ``status="skipped"`` / ``reason="singleton_lock_held"``
    envelope; the scheduler instead requeues the ``platform.job_run`` for a later tick.
    """

    code = "JOB_SINGLETON_BUSY"

    def __init__(self, job_name: str) -> None:
        super().__init__(f"job {job_name!r} is already running (singleton lock held)")
        self.job_name = job_name


class _LockNotAcquired(RuntimeError):
    pass


def _jsonable(value: Any) -> Any:
    from app.core.jobs.handlers import _jsonable as _convert

    return _convert(value)


def _is_domain_disabled(exc: Exception) -> bool:
    code = str(getattr(exc, "code", "") or "")
    if code == "DOMAIN_DISABLED" or code.endswith("_DISABLED"):
        return True
    return type(exc).__name__.endswith("Disabled")


class JobWorker:
    """Resolve and execute seeded jobs with tenant scoping, singleton locks and timeouts."""

    def __init__(
        self,
        session_factory: Callable[[], Any] | None = None,
        *,
        default_timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        default_max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    ) -> None:
        self._session_factory = session_factory
        self.default_timeout_seconds = default_timeout_seconds
        self.default_max_attempts = default_max_attempts

    # -- public API ---------------------------------------------------------------------
    @staticmethod
    def list_jobs(*, implemented_only: bool = False) -> list[dict[str, Any]]:
        return list_jobs(implemented_only=implemented_only)

    @staticmethod
    def resolve(job_name: str) -> JobSpec:
        """Resolve a seeded job spec; raises ``UnknownJobError`` for unknown names."""
        return get_spec(job_name)

    async def run_attempt(
        self,
        job_name: str,
        *,
        tenant_id: str,
        payload: Mapping[str, Any] | None = None,
        actor_id: str | None = None,
        run_key: str = "",
        attempt: int = 1,
        timeout: float | None = None,
        singleton: bool | None = None,
        use_definition: bool = True,
    ) -> dict[str, Any]:
        """Execute exactly one attempt of a job and return the standard envelope.

        No retry loop runs here: failures (other than domain-disabled skips) propagate to the
        caller, and a held singleton lock raises :class:`JobSingletonBusy`. Documented no-ops
        return a ``status="noop"`` envelope without opening a transaction. When ``timeout`` or
        ``singleton`` is omitted they are loaded from the tenant's ``platform.job_definition`` row
        (SYSTEM definition fallback) or the worker defaults.
        """
        spec = get_spec(job_name)
        started = time.perf_counter()
        payload = dict(payload or {})
        run_key = run_key or f"{job_name}:{tenant_id}:{int(time.time() * 1000)}"
        if spec.kind is JobKind.NOOP:
            return self._envelope(
                spec,
                started,
                tenant_id=tenant_id,
                status="noop",
                attempts=0,
                result={"reason": spec.noop_reason, "feature_set": spec.feature_set},
            )
        if timeout is None or singleton is None:
            definition = await self._load_definition(job_name, tenant_id=tenant_id) if use_definition else None
            if timeout is None:
                timeout = (
                    float(definition.get("timeout_seconds") or self.default_timeout_seconds)
                    if definition
                    else self.default_timeout_seconds
                )
            if singleton is None:
                singleton = bool(definition.get("singleton", True)) if definition else True
        assert spec.handler is not None
        try:
            result = await self._execute_attempt(
                spec,
                spec.handler,
                tenant_id=tenant_id,
                payload=payload,
                actor_id=actor_id,
                run_key=run_key,
                attempt=attempt,
                timeout=float(timeout),
                singleton=bool(singleton),
            )
        except _LockNotAcquired as exc:
            raise JobSingletonBusy(spec.name) from exc
        except Exception as exc:  # noqa: BLE001 - classify domain-disabled skips; propagate the rest
            if _is_domain_disabled(exc):
                return self._envelope(
                    spec,
                    started,
                    tenant_id=tenant_id,
                    status="skipped",
                    attempts=attempt,
                    result={"reason": "domain_disabled", "error": str(exc)},
                )
            raise
        mapped = _jsonable(result)
        inner_status = mapped.get("status") if isinstance(mapped, dict) else None
        status = "skipped" if inner_status == "skipped" else "succeeded"
        return self._envelope(spec, started, tenant_id=tenant_id, status=status, attempts=attempt, result=mapped)

    async def run_job(
        self,
        job_name: str,
        *,
        tenant_id: str,
        payload: Mapping[str, Any] | None = None,
        actor_id: str | None = None,
        run_key: str | None = None,
        use_definition: bool = True,
    ) -> dict[str, Any]:
        """Execute one job (with the worker's own retry loop) and return the standard envelope.

        Unknown names raise :class:`UnknownJobError`; documented no-ops return ``status="noop"`` without
        opening a transaction; deploy-dark domain-disabled handlers return ``status="skipped"``; a held
        singleton lock returns ``status="skipped"`` with ``result.reason="singleton_lock_held"``.
        """
        spec = get_spec(job_name)
        started = time.perf_counter()
        payload = dict(payload or {})
        run_key = run_key or f"{job_name}:{tenant_id}:{int(time.time() * 1000)}"
        if spec.kind is JobKind.NOOP:
            return self._envelope(
                spec,
                started,
                tenant_id=tenant_id,
                status="noop",
                attempts=0,
                result={"reason": spec.noop_reason, "feature_set": spec.feature_set},
            )
        definition = await self._load_definition(job_name, tenant_id=tenant_id) if use_definition else None
        timeout = (
            float(definition.get("timeout_seconds") or self.default_timeout_seconds)
            if definition
            else self.default_timeout_seconds
        )
        max_attempts = (
            int(definition.get("max_attempts") or self.default_max_attempts)
            if definition
            else self.default_max_attempts
        )
        singleton = bool(definition.get("singleton", True)) if definition else True
        assert spec.handler is not None
        last_error: Exception | None = None
        for attempt in range(1, max(1, max_attempts) + 1):
            try:
                return await self.run_attempt(
                    job_name,
                    tenant_id=tenant_id,
                    payload=payload,
                    actor_id=actor_id,
                    run_key=run_key,
                    attempt=attempt,
                    timeout=timeout,
                    singleton=singleton,
                    use_definition=False,
                )
            except JobSingletonBusy:
                return self._envelope(
                    spec,
                    started,
                    tenant_id=tenant_id,
                    status="skipped",
                    attempts=attempt,
                    result={"reason": "singleton_lock_held"},
                )
            except Exception as exc:  # noqa: BLE001 - classify + retry
                if _is_domain_disabled(exc):
                    return self._envelope(
                        spec,
                        started,
                        tenant_id=tenant_id,
                        status="skipped",
                        attempts=attempt,
                        result={"reason": "domain_disabled", "error": str(exc)},
                    )
                last_error = exc
                log.warning("job.attempt_failed", extra={"job": job_name, "attempt": attempt, "error": str(exc)})
                if attempt < max_attempts:
                    await asyncio.sleep(min(0.05 * attempt, 0.5))
                continue
        assert last_error is not None
        raise JobExecutionError(job_name, max_attempts, last_error) from last_error

    # -- internals ----------------------------------------------------------------------
    def _factory(self) -> Any:
        if self._session_factory is not None:
            return self._session_factory()
        return session_scope()

    async def _load_definition(self, job_name: str, tenant_id: str | None = None) -> dict[str, Any] | None:
        """Load timeout/attempt/singleton settings for a job.

        When ``tenant_id`` is given the tenant's own cloned definition wins and the SYSTEM definition
        is the fallback; the tenant context is set for RLS. Without ``tenant_id`` the historical
        lookup (lowest tenant id, i.e. SYSTEM) is kept for direct callers/tests.
        """
        async with self._factory() as session:
            if tenant_id is not None:
                await session.execute(
                    text("SELECT set_config('app.tenant_id', :tenant, true)"), {"tenant": str(tenant_id)}
                )
                row = (
                    (
                        await session.execute(
                            text(
                                "SELECT name, queue, cron_expr, timeout_seconds, max_attempts, singleton, is_enabled "
                                "FROM platform.job_definition WHERE name = :name "
                                "AND tenant_id IN (CAST(:tid AS uuid), CAST(:system AS uuid)) "
                                "ORDER BY (tenant_id = CAST(:tid AS uuid)) DESC LIMIT 1"
                            ),
                            {"name": job_name, "tid": str(tenant_id), "system": SYSTEM_TENANT_ID},
                        )
                    )
                    .mappings()
                    .first()
                )
            else:
                row = (
                    (
                        await session.execute(
                            text(
                                "SELECT name, queue, cron_expr, timeout_seconds, max_attempts, singleton, is_enabled "
                                "FROM platform.job_definition WHERE name = :name ORDER BY tenant_id LIMIT 1"
                            ),
                            {"name": job_name},
                        )
                    )
                    .mappings()
                    .first()
                )
            return dict(row) if row else None

    async def _execute_attempt(
        self,
        spec: JobSpec,
        handler: JobHandler,
        *,
        tenant_id: str,
        payload: Mapping[str, Any],
        actor_id: str | None,
        run_key: str,
        attempt: int,
        timeout: float,
        singleton: bool,
    ) -> dict[str, Any]:
        lock_key = f"job:{spec.name}"
        async with self._factory() as session:
            try:
                await session.execute(
                    text("SELECT set_config('app.tenant_id', :tenant, true)"), {"tenant": str(tenant_id)}
                )
                if actor_id:
                    await session.execute(
                        text("SELECT set_config('app.actor_id', :actor, true)"), {"actor": str(actor_id)}
                    )
                if singleton:
                    # Transaction-scoped advisory lock: serializes singleton jobs across manual
                    # workers, RQ and scheduler instances, and is always released on
                    # commit/rollback/cancel (no leaked session locks on pooled connections).
                    acquired = await session.scalar(
                        text("SELECT pg_try_advisory_xact_lock(hashtext(:key))"), {"key": lock_key}
                    )
                    if not acquired:
                        raise _LockNotAcquired(lock_key)
                ctx = JobContext(
                    session=session,
                    job_name=spec.name,
                    tenant_id=str(tenant_id),
                    payload=payload,
                    run_key=run_key,
                    actor_id=actor_id,
                    attempt=attempt,
                )
                result = await asyncio.wait_for(handler(ctx), timeout=timeout)
                # Own the transaction boundary: commit only a fully successful attempt, roll back
                # on any error/timeout/cancellation. This keeps injected session factories
                # (scheduler/lease tests, owner-DSN maintenance worker) durable without relying on
                # a wrapping session_scope(); with session_scope() the extra commit is a no-op.
                await session.commit()
                return result
            except BaseException:
                try:
                    await session.rollback()
                except Exception:  # noqa: BLE001 - teardown best effort
                    pass
                raise

    def _envelope(
        self,
        spec: JobSpec,
        started: float,
        *,
        tenant_id: str,
        status: str,
        attempts: int,
        result: Any,
    ) -> dict[str, Any]:
        return {
            "job": spec.name,
            "status": status,
            "tenant_id": str(tenant_id),
            "kind": spec.kind.value,
            "feature_set": spec.feature_set,
            "attempts": attempts,
            "duration_ms": round((time.perf_counter() - started) * 1000, 3),
            "result": result,
        }


# --------------------------------------------------------------------------- CLI -------------------
def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run or list seeded platform jobs via the central registry")
    parser.add_argument("--list", action="store_true", help="list registered jobs and coverage")
    parser.add_argument("--job", help="seeded job name to execute")
    parser.add_argument("--tenant", help="tenant UUID (required with --job)")
    parser.add_argument("--payload", default="{}", help="JSON payload object")
    parser.add_argument("--actor", default=None, help="optional actor UUID")
    parser.add_argument("--no-definition", action="store_true", help="ignore platform.job_definition timeouts/retries")
    args = parser.parse_args(argv)
    from app.core.logging import configure_logging

    configure_logging("INFO")
    if args.list:
        print(json.dumps({"jobs": JobWorker.list_jobs(), "coverage": coverage_summary()}, default=str))
        return 0
    if not args.job or not args.tenant:
        parser.error("--job and --tenant are required unless --list is used")
    try:
        payload = json.loads(args.payload)
        if not isinstance(payload, dict):
            raise ValueError("payload must be a JSON object")
    except ValueError as exc:
        parser.error(f"invalid --payload: {exc}")
    worker = JobWorker()
    try:
        envelope = asyncio.run(
            worker.run_job(
                args.job,
                tenant_id=args.tenant,
                payload=payload,
                actor_id=args.actor,
                use_definition=not args.no_definition,
            )
        )
    except UnknownJobError as exc:
        print(json.dumps({"job": args.job, "status": "unknown_job", "error": str(exc)}))
        return 2
    except JobExecutionError as exc:
        print(json.dumps({"job": args.job, "status": "failed", "error": str(exc), "attempts": exc.attempts}))
        return 1
    print(json.dumps(envelope, indent=2, default=str))
    return 0 if envelope.get("status") in {"succeeded", "skipped", "noop"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
