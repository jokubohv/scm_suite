"""External job scheduler / dispatcher for ``platform.job_run``.

Consumes queued runs (created by ``POST /api/v1/admin/jobs/{name}/run``) and recurring cron windows
from enabled ``platform.job_definition`` rows, executes registered handlers through
:class:`app.worker.JobWorker`, and maintains the full run lifecycle.

Design (see ``verification/evidence/E2E/prod/SWARM-20261230/scheduler/DESIGN.md``):

* **Control plane** uses ``SCHEDULER_DATABASE_URL`` (compose sets it to the owner/migration DSN) so
  it can enumerate tenants and all job rows despite RLS and can run partition-maintenance DDL. If
  unset and the configured login is RLS-constrained, control transactions switch with
  ``SET LOCAL ROLE platform_auth``; startup fails fast if neither is possible.
* **Handler execution** uses the normal ``DATABASE_URL`` session (app role + RLS, ``app.tenant_id``
  set per run). The three partition-maintenance handlers run on the control (owner) connection
  because their contract requires table ownership + schema CREATE.
* Claims are atomic (``FOR UPDATE OF r SKIP LOCKED`` → RUNNING) and every finalize/requeue is
  conditional on ``status='RUNNING'`` so an operator cancellation is never overwritten.
* A per-run session advisory lock (``job_run:<id>``) is held on a lease session from before handler
  start through finalization; stale-RUNNING recovery only reclaims runs whose lease is free.
* The dispatcher owns retries (single-attempt ``JobWorker.run_attempt``): failure/timeout requeues
  the same row with ``attempt+1`` while ``attempt < max_attempts``, otherwise marks FAILED.
* Cron expressions are evaluated in UTC with a bounded lookback and per-fire ``run_key`` buckets
  (``cron:<name>:<UTC fire ts>``) inserted ``ON CONFLICT DO NOTHING``.

Usage::

    python -m app.workers.scheduler            # long-running loop (SIGTERM/SIGINT aware)
    python -m app.workers.scheduler --once     # one tick (ops smoke / tests); exit 1 on FAILED/errors
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import signal
import sys
import time
import uuid
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any

from sqlalchemy import text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import (
    AsyncConnection,
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.core.config import get_settings
from app.core.jobs import JOB_SPECS, JobKind, UnknownJobError
from app.core.logging import configure_logging
from app.core.models import platform as p
from app.worker import JobSingletonBusy, JobWorker
from app.workers.cron import CronError, CronExpr, cron_run_key, parse_cron

__all__ = [
    "ClaimedRun",
    "ELEVATED_JOBS",
    "Scheduler",
    "SchedulerConfig",
    "SYSTEM_TENANT_ID",
    "main",
]

log = logging.getLogger("app.scheduler")

SYSTEM_TENANT_ID = uuid.UUID("00000000-0000-0000-0000-000000000000")

#: Handlers whose own contract requires the DB role that owns the partitioned parents + schema
#: CREATE (``_assert_partition_maintenance_privileges`` in ``app/core/jobs/handlers.py``). Only these
#: execute on the control/owner connection; everything else runs under the app role + RLS.
ELEVATED_JOBS: frozenset[str] = frozenset(
    {
        "platform.partition.maintenance",
        "ledger.partition.maintenance",
        "replenishment.partition.maintenance",
    }
)

_ERROR_MAX_CHARS = 2000


def _env_float(name: str, default: float, *, minimum: float = 0.0) -> float:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw)
    except ValueError:
        log.warning("scheduler.invalid_env", extra={"name": name, "value": raw, "default": default})
        return default
    if value < minimum:
        log.warning("scheduler.invalid_env", extra={"name": name, "value": raw, "minimum": minimum})
        return minimum
    return value


def _env_int(name: str, default: int, *, minimum: int = 1) -> int:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw)
    except ValueError:
        log.warning("scheduler.invalid_env", extra={"name": name, "value": raw, "default": default})
        return default
    if value < minimum:
        log.warning("scheduler.invalid_env", extra={"name": name, "value": raw, "minimum": minimum})
        return minimum
    return value


@dataclass(frozen=True, slots=True)
class SchedulerConfig:
    """Runtime knobs (env-driven; see DESIGN.md §8)."""

    poll_interval_seconds: float = 1.0
    concurrency: int = 4
    cron_lookback_seconds: float = 60.0
    stale_min_age_seconds: float = 15.0
    max_queued_age_seconds: float = 86400.0
    cancel_poll_seconds: float = 0.25
    shutdown_grace_seconds: float = 20.0
    tenant_allowlist: tuple[str, ...] = ()
    heartbeat_file: str = "/tmp/scm-scheduler.heartbeat"
    heartbeat_max_age_seconds: float = 45.0

    @classmethod
    def from_env(cls) -> SchedulerConfig:
        allow = os.environ.get("SCHEDULER_TENANT_ALLOWLIST", "")
        tenants = tuple(part.strip() for part in allow.replace(";", ",").split(",") if part.strip())
        return cls(
            poll_interval_seconds=_env_float("SCHEDULER_POLL_INTERVAL_SECONDS", 1.0, minimum=0.05),
            concurrency=_env_int("SCHEDULER_CONCURRENCY", 4, minimum=1),
            cron_lookback_seconds=_env_float("SCHEDULER_CRON_LOOKBACK_SECONDS", 60.0, minimum=0.0),
            stale_min_age_seconds=_env_float("SCHEDULER_STALE_MIN_AGE_SECONDS", 15.0, minimum=0.0),
            max_queued_age_seconds=_env_float("SCHEDULER_MAX_QUEUED_AGE_SECONDS", 86400.0, minimum=0.0),
            cancel_poll_seconds=_env_float("SCHEDULER_CANCEL_POLL_SECONDS", 0.25, minimum=0.01),
            shutdown_grace_seconds=_env_float("SCHEDULER_SHUTDOWN_GRACE_SECONDS", 20.0, minimum=0.0),
            tenant_allowlist=tenants,
            heartbeat_file=os.environ.get("SCHEDULER_HEARTBEAT_FILE", "/tmp/scm-scheduler.heartbeat"),
        )


@dataclass(slots=True)
class ClaimedRun:
    """One ``platform.job_run`` claimed as RUNNING, with its definition settings."""

    id: uuid.UUID
    tenant_id: uuid.UUID
    job_name: str
    run_key: str
    attempt: int
    timeout_seconds: float
    max_attempts: int
    singleton: bool
    payload: dict[str, Any] = field(default_factory=dict)
    correlation_id: uuid.UUID | None = None


def _as_utc(moment: datetime | None) -> datetime:
    if moment is None:
        return datetime.now(UTC)
    if moment.tzinfo is None:
        return moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC)


def _truncate_error(message: str) -> str:
    text_value = " ".join(str(message).split())
    if len(text_value) > _ERROR_MAX_CHARS:
        return text_value[: _ERROR_MAX_CHARS - 3] + "..."
    return text_value


def _payload_from_cursor(cursor: Any) -> dict[str, Any]:
    if isinstance(cursor, Mapping):
        params = cursor.get("params")
        if isinstance(params, Mapping):
            return {str(k): v for k, v in params.items()}
    return {}


def _allowlist_clause(column: str, allowlist: tuple[str, ...], params: dict[str, Any]) -> str:
    """SQL fragment ``AND <column> IN (CAST(:allow_i AS uuid), ...)`` for staged rollout."""
    if not allowlist:
        return ""
    placeholders: list[str] = []
    for index, value in enumerate(allowlist):
        key = f"allow_{index}"
        placeholders.append(f"CAST(:{key} AS uuid)")
        params[key] = value
    return f" AND {column} IN ({', '.join(placeholders)})"


class Scheduler:
    """External dispatcher + cron scheduler for ``platform.job_run`` (see module docstring)."""

    def __init__(
        self,
        *,
        config: SchedulerConfig | None = None,
        control_factory: Callable[[], Any] | None = None,
        handler_worker: JobWorker | None = None,
        elevated_worker: JobWorker | None = None,
        clock: Callable[[], datetime] | None = None,
        control_mode: str | None = None,
    ) -> None:
        self.config = config or SchedulerConfig.from_env()
        self._clock = clock or (lambda: datetime.now(UTC))
        self._injected_control_factory = control_factory
        self._handler_worker_injected = handler_worker is not None
        self._handler_worker = handler_worker or JobWorker()
        self._elevated_worker = elevated_worker
        self._control_mode = control_mode  # "privileged" | "role_switch" | None (detect)
        self._control_engine: AsyncEngine | None = None
        self._control_factory: Callable[[], Any] | None = control_factory
        self._cron_cache: dict[str, CronExpr | None] = {}
        self._warned_cron: set[str] = set()
        self._warned_unknown_jobs: set[str] = set()
        self._active_tasks: dict[uuid.UUID, asyncio.Task[Any]] = {}
        self._active_runs: dict[uuid.UUID, ClaimedRun] = {}
        self._stop = asyncio.Event()
        self._signal_handlers_installed = False

    # -- construction / lifecycle -------------------------------------------------------
    @classmethod
    def from_env(cls) -> Scheduler:
        return cls(config=SchedulerConfig.from_env())

    def _now(self, now: datetime | None = None) -> datetime:
        return _as_utc(now if now is not None else self._clock())

    def _get_control_factory(self) -> Callable[[], Any]:
        if self._control_factory is not None:
            return self._control_factory
        url = (
            os.environ.get("SCHEDULER_DATABASE_URL")
            or os.environ.get("DATABASE_URL")
            or get_settings().database_url
        )
        concurrency = max(1, int(self.config.concurrency))
        self._control_engine = create_async_engine(
            url,
            pool_pre_ping=True,
            pool_size=max(5, concurrency + 4),
            max_overflow=max(5, concurrency + 2),
        )
        self._control_factory = async_sessionmaker(self._control_engine, expire_on_commit=False)
        return self._control_factory

    async def aclose(self) -> None:
        if self._control_engine is not None:
            try:
                await self._control_engine.dispose()
            finally:
                self._control_engine = None
                if self._injected_control_factory is None:
                    self._control_factory = None

    def request_stop(self) -> None:
        self._stop.set()

    def _install_signal_handlers(self) -> None:
        if self._signal_handlers_installed:
            return
        try:
            loop = asyncio.get_running_loop()
            for sig in (signal.SIGINT, signal.SIGTERM):
                try:
                    loop.add_signal_handler(sig, self._stop.set)
                except (NotImplementedError, RuntimeError):  # pragma: no cover - platform fallback
                    pass
            self._signal_handlers_installed = True
        except RuntimeError:  # pragma: no cover - no running loop
            pass

    # -- control sessions / role mode ---------------------------------------------------
    @asynccontextmanager
    async def _raw_control_session(self) -> AsyncIterator[AsyncSession]:
        factory = self._get_control_factory()
        async with factory() as session:
            try:
                yield session
            finally:
                try:
                    await session.rollback()
                except Exception:  # noqa: BLE001 - teardown best effort
                    pass

    async def _detect_control_mode(self, session: AsyncSession) -> str:
        row = (
            (
                await session.execute(
                    text(
                        """
                        SELECT r.rolsuper AS is_super,
                               r.rolbypassrls AS is_bypass,
                               pg_has_role(current_user, c.relowner, 'USAGE') AS owns_tenant,
                               EXISTS (
                                   SELECT 1 FROM pg_roles p
                                    WHERE p.rolname = 'platform_auth'
                                      AND pg_has_role(current_user, p.oid, 'MEMBER')
                                      AND has_table_privilege(p.oid, 'platform.tenant', 'SELECT')
                                      AND has_table_privilege(p.oid, 'platform.job_definition', 'SELECT')
                                      AND has_table_privilege(p.oid, 'platform.job_run', 'UPDATE')
                               ) AS can_switch
                          FROM pg_roles r, pg_class c
                         WHERE r.rolname = current_user AND c.oid = 'platform.tenant'::regclass
                        """
                    )
                )
            )
            .mappings()
            .first()
        )
        if row is None:  # pragma: no cover - very unusual catalog state
            raise RuntimeError("scheduler: could not inspect current DB role")
        if bool(row["is_super"]) or bool(row["is_bypass"]) or bool(row["owns_tenant"]):
            return "privileged"
        if bool(row["can_switch"]):
            return "role_switch"
        raise RuntimeError(
            "scheduler: the configured control DB connection is RLS-constrained and cannot "
            "enumerate tenants or update platform.job_run (not superuser/BYPASSRLS/owner and not a "
            "member of platform_auth with SELECT on platform.tenant + UPDATE on platform.job_run). "
            "Set SCHEDULER_DATABASE_URL to the owner/migration DSN (compose does this automatically "
            "from MIGRATIONS_DATABASE_URL)."
        )

    async def _ensure_mode(self) -> str:
        if self._control_mode is None:
            async with self._raw_control_session() as session:
                self._control_mode = await self._detect_control_mode(session)
            log.info("scheduler.control_mode", extra={"mode": self._control_mode})
        elif self._control_mode not in {"privileged", "role_switch"}:
            raise ValueError(f"invalid control_mode {self._control_mode!r}")
        return self._control_mode

    @asynccontextmanager
    async def _control_session(self) -> AsyncIterator[AsyncSession]:
        """Short control transaction; transaction-local role switch in fallback mode."""
        mode = await self._ensure_mode()
        factory = self._get_control_factory()
        async with factory() as session:
            try:
                if mode == "role_switch":
                    await session.execute(text("SET LOCAL ROLE platform_auth"))
                yield session
            finally:
                try:
                    await session.rollback()
                except Exception:  # noqa: BLE001 - teardown best effort
                    pass

    def _get_elevated_worker(self) -> JobWorker:
        if self._elevated_worker is not None:
            return self._elevated_worker
        if self._handler_worker_injected:
            # Injected test worker is assumed to cover elevated jobs as well.
            return self._handler_worker
        self._elevated_worker = JobWorker(session_factory=self._get_control_factory())
        return self._elevated_worker

    def _worker_for(self, run: ClaimedRun) -> JobWorker:
        if run.job_name in ELEVATED_JOBS:
            return self._get_elevated_worker()
        return self._handler_worker

    # -- startup / heartbeat ------------------------------------------------------------
    async def startup_check(self) -> dict[str, Any]:
        """Validate control-role visibility and log a startup summary; raises on fatal misconfig."""
        mode = await self._ensure_mode()
        async with self._control_session() as session:
            tenants = await self._active_tenant_ids(session)
            enabled_cron = await session.scalar(
                text(
                    "SELECT count(*) FROM platform.job_definition "
                    "WHERE is_enabled = true AND cron_expr IS NOT NULL AND btrim(cron_expr) <> '' "
                    "AND tenant_id = ANY(CAST(:tenants AS uuid[]))"
                ),
                {"tenants": [str(t) for t in tenants]},
            )
            count_params: dict[str, Any] = {}
            scope = _allowlist_clause("tenant_id", self.config.tenant_allowlist, count_params)
            queued = await session.scalar(
                text(f"SELECT count(*) FROM platform.job_run WHERE status = 'QUEUED'{scope}"), count_params
            )
            running = await session.scalar(
                text(f"SELECT count(*) FROM platform.job_run WHERE status = 'RUNNING'{scope}"), count_params
            )
        summary = {
            "control_mode": mode,
            "active_tenants": len(tenants),
            "enabled_cron_definitions": int(enabled_cron or 0),
            "queued_runs": int(queued or 0),
            "running_runs": int(running or 0),
            "concurrency": self.config.concurrency,
            "poll_interval_seconds": self.config.poll_interval_seconds,
        }
        log.info("scheduler.startup_check", extra=summary)
        if mode == "role_switch":
            log.warning(
                "scheduler.maintenance_jobs_degraded",
                extra={
                    "reason": "control connection uses SET LOCAL ROLE platform_auth (not owner); "
                    "partition-maintenance jobs require owner DDL privileges. Set "
                    "SCHEDULER_DATABASE_URL to the owner/migration DSN to enable them."
                },
            )
        return summary

    def _write_heartbeat(self) -> None:
        path = self.config.heartbeat_file
        if not path:
            return
        try:
            directory = os.path.dirname(path)
            if directory:
                os.makedirs(directory, exist_ok=True)
            tmp = f"{path}.tmp"
            with open(tmp, "w", encoding="utf-8") as handle:
                handle.write(f"{time.time():.3f}\n")
            os.replace(tmp, path)
        except OSError:
            log.warning("scheduler.heartbeat_write_failed", extra={"path": path})

    # -- tenant lookup ------------------------------------------------------------------
    async def _active_tenant_ids(self, session: AsyncSession) -> list[uuid.UUID]:
        rows = (
            (
                await session.execute(
                    text(
                        "SELECT id FROM platform.tenant "
                        "WHERE status = 'ACTIVE' AND id <> CAST(:system AS uuid) ORDER BY id"
                    ),
                    {"system": str(SYSTEM_TENANT_ID)},
                )
            )
            .scalars()
            .all()
        )
        ids = [row if isinstance(row, uuid.UUID) else uuid.UUID(str(row)) for row in rows]
        allow = self.config.tenant_allowlist
        if allow:
            allowed = {str(value) for value in allow}
            ids = [tid for tid in ids if str(tid) in allowed]
        return ids

    # -- cron scheduling -----------------------------------------------------------------
    def _parse_cron_cached(self, expr: str, job_name: str) -> CronExpr | None:
        if expr in self._cron_cache:
            return self._cron_cache[expr]
        try:
            parsed = parse_cron(expr)
        except CronError as exc:
            log.warning(
                "scheduler.cron_invalid",
                extra={"job": job_name, "cron_expr": expr, "error": str(exc)},
            )
            self._cron_cache[expr] = None
            return None
        self._cron_cache[expr] = parsed
        return parsed

    async def schedule_due_runs(self, now: datetime | None = None) -> list[dict[str, Any]]:
        """Enqueue one QUEUED run per due cron fire in the bounded lookback window."""
        current = self._now(now)
        lookback = max(0.0, float(self.config.cron_lookback_seconds))
        if lookback <= 0.0:
            return []
        window_start = current - timedelta(seconds=lookback)
        enqueued: list[dict[str, Any]] = []
        async with self._control_session() as session:
            tenant_ids = await self._active_tenant_ids(session)
            if not tenant_ids:
                return []
            rows = (
                (
                    await session.execute(
                        text(
                            "SELECT id, tenant_id, name, cron_expr FROM platform.job_definition "
                            "WHERE tenant_id = ANY(CAST(:tenants AS uuid[])) AND is_enabled = true "
                            "AND cron_expr IS NOT NULL AND btrim(cron_expr) <> '' "
                            "ORDER BY tenant_id, name"
                        ),
                        {"tenants": [str(t) for t in tenant_ids]},
                    )
                )
                .mappings()
                .all()
            )
            for row in rows:
                job_name = str(row["name"])
                spec = JOB_SPECS.get(job_name)
                if spec is None:
                    if job_name not in self._warned_unknown_jobs:
                        self._warned_unknown_jobs.add(job_name)
                        log.warning("scheduler.cron_unknown_job", extra={"job": job_name})
                    continue
                if spec.kind is JobKind.NOOP:
                    # Documented no-ops (dedicated relay/RQ/global jobs) are intentionally not
                    # scheduled; a manual run still finalizes SUCCEEDED with status="noop".
                    continue
                expr_text = str(row["cron_expr"]).strip()
                parsed = self._parse_cron_cached(expr_text, job_name)
                if parsed is None:
                    continue
                fires = parsed.fires_in_window(window_start, current)
                for fired_at in fires:
                    run_key = cron_run_key(job_name, fired_at)
                    run_id = uuid.uuid4()
                    statement = (
                        pg_insert(p.job_run)
                        .values(
                            id=run_id,
                            tenant_id=row["tenant_id"],
                            job_definition_id=row["id"],
                            run_key=run_key,
                            status="QUEUED",
                            attempt=1,
                            started_at=None,
                            finished_at=None,
                            cursor=None,
                            result_summary=None,
                            error=None,
                            correlation_id=uuid.uuid4(),
                            created_at=current,
                            updated_at=current,
                            version=1,
                        )
                        .on_conflict_do_nothing(index_elements=["tenant_id", "run_key"])
                    )
                    result = await session.execute(statement)
                    if int(getattr(result, "rowcount", 0) or 0) > 0:
                        enqueued.append(
                            {
                                "run_id": str(run_id),
                                "tenant_id": str(row["tenant_id"]),
                                "job": job_name,
                                "run_key": run_key,
                                "fired_at": fired_at.isoformat(),
                            }
                        )
            await session.commit()
        if enqueued:
            log.info("scheduler.cron_enqueued", extra={"count": len(enqueued), "at": current.isoformat()})
        return enqueued

    # -- backlog expiry ------------------------------------------------------------------
    async def expire_old_queued(self, now: datetime | None = None) -> list[dict[str, Any]]:
        """Cancel QUEUED runs older than ``max_queued_age_seconds`` (0 disables the policy)."""
        current = self._now(now)
        max_age = float(self.config.max_queued_age_seconds)
        if max_age <= 0.0:
            return []
        cutoff = current - timedelta(seconds=max_age)
        reason = f"scheduler: queued run expired (queued longer than {int(max_age)}s)"
        expired: list[dict[str, Any]] = []
        expire_params: dict[str, Any] = {
            "now": current,
            "cutoff": cutoff,
            "summary": json.dumps({"cancel_reason": reason}),
        }
        scope = _allowlist_clause("tenant_id", self.config.tenant_allowlist, expire_params)
        async with self._control_session() as session:
            rows = (
                (
                    await session.execute(
                        text(
                            "UPDATE platform.job_run "
                            "SET status = 'CANCELLED', finished_at = :now, updated_at = :now, "
                            "    result_summary = CAST(:summary AS jsonb), version = version + 1 "
                            f"WHERE status = 'QUEUED' AND created_at < :cutoff{scope} "
                            "RETURNING id, tenant_id, run_key"
                        ),
                        expire_params,
                    )
                )
                .mappings()
                .all()
            )
            await session.commit()
        for row in rows:
            expired.append(
                {"run_id": str(row["id"]), "tenant_id": str(row["tenant_id"]), "run_key": row["run_key"]}
            )
        if expired:
            log.warning("scheduler.runs_expired", extra={"count": len(expired), "reason": reason})
        return expired

    # -- stale RUNNING recovery ----------------------------------------------------------
    async def recover_stale_runs(self, now: datetime | None = None) -> list[dict[str, Any]]:
        """Requeue/fail RUNNING runs whose lease is free and whose age exceeds the minimum."""
        current = self._now(now)
        min_age = max(0.0, float(self.config.stale_min_age_seconds))
        cutoff = current - timedelta(seconds=min_age)
        recovered: list[dict[str, Any]] = []
        recover_params: dict[str, Any] = {"cutoff": cutoff}
        scope = _allowlist_clause("r.tenant_id", self.config.tenant_allowlist, recover_params)
        async with self._control_session() as session:
            candidates = (
                (
                    await session.execute(
                        text(
                            "SELECT r.id, r.tenant_id, r.run_key, r.attempt, r.started_at, r.updated_at, "
                            "       d.name AS job_name, d.max_attempts "
                            "  FROM platform.job_run r "
                            "  JOIN platform.job_definition d "
                            "    ON d.tenant_id = r.tenant_id AND d.id = r.job_definition_id "
                            " WHERE r.status = 'RUNNING' "
                            "   AND COALESCE(r.started_at, r.updated_at) <= :cutoff"
                            f"{scope} "
                            " ORDER BY r.started_at NULLS FIRST, r.id"
                        ),
                        recover_params,
                    )
                )
                .mappings()
                .all()
            )
            for row in candidates:
                run_id = row["id"]
                lease_key = f"job_run:{run_id}"
                # Probe the execution lease with a *transaction-scoped* advisory lock: acquired means
                # no live dispatcher holds the session lease. It is held through the conditional
                # UPDATE + commit and released automatically by PostgreSQL, so it can never be
                # stranded on a pooled connection (a session-level lock on a pooled session may be
                # unlocked on a different connection). Concurrent recoverers cannot both act.
                acquired = await session.scalar(
                    text("SELECT pg_try_advisory_xact_lock(hashtext(:key))"), {"key": lease_key}
                )
                if not acquired:
                    # End this read transaction so other candidates probe in a fresh transaction.
                    await session.rollback()
                    continue
                try:
                    # Each candidate commits its own UPDATE; in fallback (role_switch) mode a commit
                    # resets the transaction-local SET LOCAL ROLE, so re-apply it per candidate.
                    if self._control_mode == "role_switch":
                        await session.execute(text("SET LOCAL ROLE platform_auth"))
                    attempt = int(row["attempt"])
                    max_attempts = max(1, int(row["max_attempts"]))
                    error = _truncate_error(
                        f"stale_running: run was RUNNING for longer than {int(min_age)}s "
                        f"without an active lease (attempt {attempt})"
                    )
                    if attempt < max_attempts:
                        result = await session.execute(
                            text(
                                "UPDATE platform.job_run "
                                "SET status = 'QUEUED', attempt = attempt + 1, updated_at = :now, "
                                "    error = :err, version = version + 1 "
                                "WHERE id = :id AND status = 'RUNNING' AND attempt = :attempt"
                            ),
                            {"now": current, "err": error, "id": run_id, "attempt": attempt},
                        )
                        if int(getattr(result, "rowcount", 0) or 0) > 0:
                            recovered.append(
                                {
                                    "run_id": str(run_id),
                                    "tenant_id": str(row["tenant_id"]),
                                    "job": str(row["job_name"]),
                                    "outcome": "requeued",
                                    "attempt": attempt + 1,
                                }
                            )
                            log.warning(
                                "scheduler.run_stale_recovered",
                                extra={
                                    "run_id": str(run_id),
                                    "job": str(row["job_name"]),
                                    "tenant_id": str(row["tenant_id"]),
                                    "attempt": attempt + 1,
                                    "outcome": "requeued",
                                },
                            )
                    else:
                        summary = json.dumps({"status": "failed", "attempts": attempt, "error": error})
                        result = await session.execute(
                            text(
                                "UPDATE platform.job_run "
                                "SET status = 'FAILED', finished_at = :now, updated_at = :now, "
                                "    error = :err, result_summary = CAST(:summary AS jsonb), "
                                "    version = version + 1 "
                                "WHERE id = :id AND status = 'RUNNING' AND attempt = :attempt"
                            ),
                            {
                                "now": current,
                                "err": error,
                                "summary": summary,
                                "id": run_id,
                                "attempt": attempt,
                            },
                        )
                        if int(getattr(result, "rowcount", 0) or 0) > 0:
                            recovered.append(
                                {
                                    "run_id": str(run_id),
                                    "tenant_id": str(row["tenant_id"]),
                                    "job": str(row["job_name"]),
                                    "outcome": "failed",
                                    "attempt": attempt,
                                }
                            )
                            log.error(
                                "scheduler.run_stale_recovered",
                                extra={
                                    "run_id": str(run_id),
                                    "job": str(row["job_name"]),
                                    "tenant_id": str(row["tenant_id"]),
                                    "attempt": attempt,
                                    "outcome": "failed",
                                },
                            )
                    await session.commit()  # releases the transaction-scoped probe lock
                except Exception:  # noqa: BLE001 - one bad candidate must not stop recovery
                    await session.rollback()  # also releases the probe lock
                    log.exception("scheduler.stale_recovery_failed", extra={"run_id": str(run_id)})
        return recovered

    # -- claiming -----------------------------------------------------------------------
    async def claim_runs(self, now: datetime | None = None, limit: int | None = None) -> list[ClaimedRun]:
        """Atomically claim up to ``limit`` QUEUED runs as RUNNING (SKIP LOCKED)."""
        current = self._now(now)
        claim_limit = max(1, int(limit if limit is not None else self.config.concurrency))
        params: dict[str, Any] = {"limit": claim_limit}
        tenant_filter = _allowlist_clause("r.tenant_id", self.config.tenant_allowlist, params)
        claim_sql = text(
            "SELECT r.id, r.tenant_id, r.job_definition_id, r.run_key, r.attempt, r.cursor, "
            "       r.correlation_id, d.name AS job_name, d.timeout_seconds, d.max_attempts, "
            "       d.singleton, d.queue "
            "  FROM platform.job_run r "
            "  JOIN platform.job_definition d "
            "    ON d.tenant_id = r.tenant_id AND d.id = r.job_definition_id "
            " WHERE r.status = 'QUEUED' "
            f"{tenant_filter} "
            " ORDER BY r.created_at, r.id "
            " FOR UPDATE OF r SKIP LOCKED "
            " LIMIT :limit"
        )
        claimed: list[ClaimedRun] = []
        async with self._control_session() as session:
            rows = (await session.execute(claim_sql, params)).mappings().all()
            for row in rows:
                result = await session.execute(
                    text(
                        "UPDATE platform.job_run "
                        "SET status = 'RUNNING', started_at = :now, finished_at = NULL, "
                        "    updated_at = :now, version = version + 1 "
                        "WHERE id = :id AND status = 'QUEUED'"
                    ),
                    {"now": current, "id": row["id"]},
                )
                if int(getattr(result, "rowcount", 0) or 0) == 0:
                    continue
                claimed.append(
                    ClaimedRun(
                        id=row["id"] if isinstance(row["id"], uuid.UUID) else uuid.UUID(str(row["id"])),
                        tenant_id=(
                            row["tenant_id"]
                            if isinstance(row["tenant_id"], uuid.UUID)
                            else uuid.UUID(str(row["tenant_id"]))
                        ),
                        job_name=str(row["job_name"]),
                        run_key=str(row["run_key"]),
                        attempt=int(row["attempt"]),
                        timeout_seconds=float(row["timeout_seconds"] or 300.0),
                        max_attempts=max(1, int(row["max_attempts"] or 3)),
                        singleton=bool(row["singleton"]),
                        payload=_payload_from_cursor(row["cursor"]),
                        correlation_id=row["correlation_id"],
                    )
                )
            await session.commit()
        if claimed:
            log.info(
                "scheduler.claimed",
                extra={
                    "count": len(claimed),
                    "runs": [
                        {"run_id": str(run.id), "job": run.job_name, "tenant_id": str(run.tenant_id),
                         "attempt": run.attempt}
                        for run in claimed
                    ],
                },
            )
        return claimed

    # -- run execution ------------------------------------------------------------------
    async def _read_run_status(self, run: ClaimedRun) -> str | None:
        try:
            async with self._control_session() as session:
                value = await session.scalar(
                    text(
                        "SELECT status FROM platform.job_run "
                        "WHERE id = CAST(:id AS uuid) AND tenant_id = CAST(:tid AS uuid)"
                    ),
                    {"id": str(run.id), "tid": str(run.tenant_id)},
                )
                return str(value) if value is not None else None
        except Exception:  # noqa: BLE001 - cancellation polling is best effort
            log.warning("scheduler.status_poll_failed", extra={"run_id": str(run.id)})
            return None

    async def _defer_busy(self, run: ClaimedRun, now: datetime | None = None) -> None:
        current = self._now(now)
        try:
            async with self._control_session() as session:
                await session.execute(
                    text(
                        "UPDATE platform.job_run SET status = 'QUEUED', updated_at = :now, "
                        "       version = version + 1 "
                        "WHERE id = CAST(:id AS uuid) AND tenant_id = CAST(:tid AS uuid) "
                        "  AND status = 'RUNNING'"
                    ),
                    {"now": current, "id": str(run.id), "tid": str(run.tenant_id)},
                )
                await session.commit()
        except Exception:  # noqa: BLE001 - lease conflicted; stale recovery will retry it
            log.exception("scheduler.defer_busy_failed", extra={"run_id": str(run.id)})
        log.info(
            "scheduler.run_deferred_busy",
            extra={"run_id": str(run.id), "job": run.job_name, "tenant_id": str(run.tenant_id)},
        )

    async def _attempt(self, worker: JobWorker, run: ClaimedRun) -> dict[str, Any]:
        return await worker.run_attempt(
            run.job_name,
            tenant_id=str(run.tenant_id),
            payload=run.payload,
            run_key=run.run_key,
            attempt=run.attempt,
            timeout=run.timeout_seconds,
            singleton=run.singleton,
        )

    async def _run_with_cancel_watch(self, run: ClaimedRun) -> dict[str, Any]:
        worker = self._worker_for(run)
        task: asyncio.Task[dict[str, Any]] = asyncio.create_task(self._attempt(worker, run))
        try:
            while True:
                status = await self._read_run_status(run)
                if status == "CANCELLED":
                    if not task.done():
                        task.cancel()
                    try:
                        await task
                    except BaseException:  # noqa: BLE001 - operator cancelled; discard any outcome
                        pass
                    log.info(
                        "scheduler.run_cancelled",
                        extra={"run_id": str(run.id), "job": run.job_name, "tenant_id": str(run.tenant_id)},
                    )
                    return {"kind": "cancelled"}
                if task.done():
                    break
                await asyncio.wait({task}, timeout=max(0.01, float(self.config.cancel_poll_seconds)))
        except asyncio.CancelledError:
            # Dispatcher shutdown/cancel: stop the handler task too so its transaction rolls back
            # and its advisory locks are released before we propagate.
            if not task.done():
                task.cancel()
            try:
                await task
            except BaseException:  # noqa: BLE001
                pass
            raise
        try:
            envelope = task.result()
        except JobSingletonBusy:
            return {"kind": "singleton_busy"}
        except UnknownJobError as exc:
            return {"kind": "failed", "error": _truncate_error(f"unknown_job: {exc}")}
        except TimeoutError as exc:
            return {
                "kind": "failed",
                "error": _truncate_error(
                    f"timeout after {run.timeout_seconds}s (TimeoutError: {exc or 'handler exceeded timeout'})"
                ),
            }
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - any handler failure follows the retry path
            failure: dict[str, Any] = {
                "kind": "failed",
                "error": _truncate_error(f"{type(exc).__name__}: {exc}"),
            }
            # Preserve small structured failure details (e.g. ReportingError.details.failed_views) in
            # result_summary so operators can see which view/step failed, not just the message.
            details = getattr(exc, "details", None)
            if isinstance(details, Mapping) and details:
                try:
                    encoded = json.dumps(details, default=str)
                except (TypeError, ValueError):
                    encoded = ""
                if encoded and len(encoded) <= 4000:
                    failure["details"] = dict(details)
            return failure
        env_status = str(envelope.get("status") or "succeeded")
        outcome_kind = env_status if env_status in {"succeeded", "skipped", "noop"} else "succeeded"
        return {"kind": "success", "envelope": envelope, "envelope_status": outcome_kind}

    async def _finalize(
        self, lease: AsyncConnection, run: ClaimedRun, outcome: dict[str, Any], now: datetime | None = None
    ) -> dict[str, Any]:
        current = self._now(now)
        kind = outcome["kind"]
        base: dict[str, Any] = {
            "run_id": str(run.id),
            "job": run.job_name,
            "tenant_id": str(run.tenant_id),
            "attempt": run.attempt,
            "started_attempt": run.attempt,
        }
        if kind == "cancelled":
            # cancel_job_run already recorded CANCELLED + finished_at + cancel_reason.
            return {**base, "outcome": "cancelled"}
        if self._control_mode == "role_switch":
            await lease.execute(text("SET LOCAL ROLE platform_auth"))
        if kind == "success":
            envelope = outcome["envelope"]
            result_summary = {
                "status": envelope.get("status"),
                "attempts": envelope.get("attempts"),
                "duration_ms": envelope.get("duration_ms"),
                "result": envelope.get("result"),
            }
            result = await lease.execute(
                text(
                    "UPDATE platform.job_run "
                    "SET status = 'SUCCEEDED', finished_at = :now, updated_at = :now, error = NULL, "
                    "    result_summary = CAST(:summary AS jsonb), version = version + 1 "
                    "WHERE id = CAST(:id AS uuid) AND tenant_id = CAST(:tid AS uuid) "
                    "  AND status = 'RUNNING'"
                ),
                {
                    "now": current,
                    "summary": json.dumps(result_summary, default=str),
                    "id": str(run.id),
                    "tid": str(run.tenant_id),
                },
            )
            await lease.commit()
            if int(getattr(result, "rowcount", 0) or 0) == 0:
                log.warning(
                    "scheduler.finalize_skipped_not_running",
                    extra={"run_id": str(run.id), "target": "SUCCEEDED"},
                )
                return {**base, "outcome": "cancelled", "note": "row no longer RUNNING"}
            env_status = str(outcome.get("envelope_status") or "succeeded")
            log.info(
                "scheduler.run_succeeded",
                extra={
                    "run_id": str(run.id),
                    "job": run.job_name,
                    "tenant_id": str(run.tenant_id),
                    "attempt": run.attempt,
                    "envelope_status": env_status,
                    "duration_ms": envelope.get("duration_ms"),
                },
            )
            return {**base, "outcome": env_status, "status": "SUCCEEDED"}
        if kind == "singleton_busy":
            # Keep the same attempt and error; next tick re-claims once the singleton lock frees.
            result = await lease.execute(
                text(
                    "UPDATE platform.job_run SET status = 'QUEUED', updated_at = :now, "
                    "       version = version + 1 "
                    "WHERE id = CAST(:id AS uuid) AND tenant_id = CAST(:tid AS uuid) "
                    "  AND status = 'RUNNING'"
                ),
                {"now": current, "id": str(run.id), "tid": str(run.tenant_id)},
            )
            await lease.commit()
            if int(getattr(result, "rowcount", 0) or 0) == 0:
                return {**base, "outcome": "cancelled", "note": "row no longer RUNNING"}
            log.info(
                "scheduler.run_deferred_singleton",
                extra={"run_id": str(run.id), "job": run.job_name, "tenant_id": str(run.tenant_id)},
            )
            return {**base, "outcome": "deferred", "status": "QUEUED"}
        if kind == "failed":
            error = _truncate_error(str(outcome.get("error") or "job failed"))
            if run.attempt < run.max_attempts:
                result = await lease.execute(
                    text(
                        "UPDATE platform.job_run "
                        "SET status = 'QUEUED', attempt = attempt + 1, updated_at = :now, error = :err, "
                        "    version = version + 1 "
                        "WHERE id = CAST(:id AS uuid) AND tenant_id = CAST(:tid AS uuid) "
                        "  AND status = 'RUNNING' AND attempt = :attempt"
                    ),
                    {
                        "now": current,
                        "err": error,
                        "id": str(run.id),
                        "tid": str(run.tenant_id),
                        "attempt": run.attempt,
                    },
                )
                await lease.commit()
                if int(getattr(result, "rowcount", 0) or 0) == 0:
                    return {**base, "outcome": "cancelled", "note": "row no longer RUNNING"}
                log.warning(
                    "scheduler.run_retry",
                    extra={
                        "run_id": str(run.id),
                        "job": run.job_name,
                        "tenant_id": str(run.tenant_id),
                        "attempt": run.attempt,
                        "next_attempt": run.attempt + 1,
                        "error": error,
                    },
                )
                return {**base, "outcome": "retried", "status": "QUEUED", "error": error,
                        "next_attempt": run.attempt + 1}
            summary_body: dict[str, Any] = {
                "status": "failed",
                "attempts": run.attempt,
                "error": error,
            }
            details = outcome.get("details")
            if isinstance(details, Mapping) and details:
                summary_body["details"] = dict(details)
                failed_views = details.get("failed_views")
                if isinstance(failed_views, list):
                    summary_body["failed_views"] = failed_views
            summary = json.dumps(summary_body, default=str)
            result = await lease.execute(
                text(
                    "UPDATE platform.job_run "
                    "SET status = 'FAILED', finished_at = :now, updated_at = :now, error = :err, "
                    "    result_summary = CAST(:summary AS jsonb), version = version + 1 "
                    "WHERE id = CAST(:id AS uuid) AND tenant_id = CAST(:tid AS uuid) "
                    "  AND status = 'RUNNING' AND attempt = :attempt"
                ),
                {
                    "now": current,
                    "err": error,
                    "summary": summary,
                    "id": str(run.id),
                    "tid": str(run.tenant_id),
                    "attempt": run.attempt,
                },
            )
            await lease.commit()
            if int(getattr(result, "rowcount", 0) or 0) == 0:
                return {**base, "outcome": "cancelled", "note": "row no longer RUNNING"}
            log.error(
                "scheduler.run_failed",
                extra={
                    "run_id": str(run.id),
                    "job": run.job_name,
                    "tenant_id": str(run.tenant_id),
                    "attempt": run.attempt,
                    "error": error,
                },
            )
            return {**base, "outcome": "failed", "status": "FAILED", "error": error}
        raise ValueError(f"unknown run outcome kind {kind!r}")  # pragma: no cover

    def _resolve_control_engine(self) -> AsyncEngine | None:
        """Return the AsyncEngine behind the control factory, when inspectable.

        A *connection* (not an ORM session) must hold the per-run advisory lease: SQLAlchemy
        sessions release their pooled connection at every commit, so a session-level advisory lock
        taken on a session could otherwise stay on a pooled connection while a later unlock runs on
        a different one. ``AsyncEngine.connect()`` pins one connection until the lease ends.
        """
        if self._control_engine is not None:
            return self._control_engine
        kw = getattr(self._control_factory, "kw", None)
        if isinstance(kw, dict):
            bind = kw.get("bind")
            if isinstance(bind, AsyncEngine):
                return bind
        return None

    @asynccontextmanager
    async def _lease_connection(self) -> AsyncIterator[AsyncConnection]:
        engine = self._resolve_control_engine()
        if engine is not None:
            async with engine.connect() as connection:
                yield connection
            return
        # Fallback for custom factories with no inspectable engine: pin the session's connection
        # for the whole lease lifetime so lock/unlock happen on the same physical connection.
        factory = self._get_control_factory()
        session = factory()
        try:
            connection = await session.connection()
            yield connection
        finally:
            try:
                await session.rollback()
            except Exception:  # noqa: BLE001 - teardown best effort
                pass
            try:
                await session.close()
            except Exception:  # noqa: BLE001
                pass

    async def execute_run(self, run: ClaimedRun) -> dict[str, Any]:
        """Execute one claimed run under a per-run lease and finalize its row."""
        await self._ensure_mode()
        lease_key = f"job_run:{run.id}"
        async with self._lease_connection() as lease:
            acquired = (
                await lease.execute(
                    text("SELECT pg_try_advisory_lock(hashtext(:key))"), {"key": lease_key}
                )
            ).scalar()
            await lease.commit()
            if not acquired:
                await self._defer_busy(run)
                return {
                    "run_id": str(run.id),
                    "job": run.job_name,
                    "tenant_id": str(run.tenant_id),
                    "attempt": run.attempt,
                    "outcome": "busy",
                }
            try:
                outcome = await self._run_with_cancel_watch(run)
                return await self._finalize(lease, run, outcome)
            finally:
                try:
                    await lease.rollback()
                    await lease.execute(
                        text("SELECT pg_advisory_unlock(hashtext(:key))"), {"key": lease_key}
                    )
                    await lease.commit()
                except Exception:  # noqa: BLE001 - connection teardown releases session locks
                    log.warning("scheduler.lease_release_failed", extra={"run_id": str(run.id)})

    async def _requeue_interrupted(self, run: ClaimedRun) -> None:
        """Return an interruption-cancelled run to QUEUED without consuming an attempt."""
        current = self._now()
        try:
            async with self._control_session() as session:
                result = await session.execute(
                    text(
                        "UPDATE platform.job_run SET status = 'QUEUED', updated_at = :now, "
                        "       version = version + 1 "
                        "WHERE id = CAST(:id AS uuid) AND tenant_id = CAST(:tid AS uuid) "
                        "  AND status = 'RUNNING' AND attempt = :attempt"
                    ),
                    {
                        "now": current,
                        "id": str(run.id),
                        "tid": str(run.tenant_id),
                        "attempt": run.attempt,
                    },
                )
                await session.commit()
                if int(getattr(result, "rowcount", 0) or 0) > 0:
                    log.info(
                        "scheduler.run_interrupted_requeued",
                        extra={
                            "run_id": str(run.id),
                            "job": run.job_name,
                            "tenant_id": str(run.tenant_id),
                            "attempt": run.attempt,
                        },
                    )
        except Exception:  # noqa: BLE001 - stale recovery will reclaim if this fails
            log.exception("scheduler.requeue_interrupted_failed", extra={"run_id": str(run.id)})

    # -- ticks --------------------------------------------------------------------------
    async def run_once(self, now: datetime | None = None) -> dict[str, Any]:
        """One deterministic tick: schedule → expire → recover → claim → execute claimed runs."""
        current = self._now(now)
        summary: dict[str, Any] = {
            "now": current.isoformat(),
            "cron_enqueued": 0,
            "expired": 0,
            "stale_recovered": 0,
            "claimed": 0,
            "outcomes": {},
            "errors": 0,
            "results": [],
        }
        for name, fn in (
            ("schedule_due_runs", self.schedule_due_runs),
            ("expire_old_queued", self.expire_old_queued),
            ("recover_stale_runs", self.recover_stale_runs),
        ):
            try:
                value = await fn(current)
            except Exception as exc:  # noqa: BLE001 - report per-phase failures
                summary["errors"] += 1
                log.exception("scheduler.%s_failed", name)
                summary["results"].append({"phase": name, "error": _truncate_error(str(exc))})
                continue
            key = {"schedule_due_runs": "cron_enqueued", "expire_old_queued": "expired",
                   "recover_stale_runs": "stale_recovered"}[name]
            summary[key] = len(value)
        try:
            claimed = await self.claim_runs(current, limit=self.config.concurrency)
        except Exception as exc:  # noqa: BLE001
            summary["errors"] += 1
            log.exception("scheduler.claim_runs_failed")
            summary["results"].append({"phase": "claim_runs", "error": _truncate_error(str(exc))})
            return summary
        summary["claimed"] = len(claimed)
        if claimed:
            gathered = await asyncio.gather(
                *(self.execute_run(run) for run in claimed), return_exceptions=True
            )
            outcomes: dict[str, int] = {}
            for item in gathered:
                if isinstance(item, BaseException):
                    summary["errors"] += 1
                    log.error("scheduler.run_execution_crashed", extra={"error": _truncate_error(str(item))})
                    summary["results"].append({"outcome": "error", "error": _truncate_error(str(item))})
                    outcomes["error"] = outcomes.get("error", 0) + 1
                    continue
                kind = str(item.get("outcome") or "unknown")
                outcomes[kind] = outcomes.get(kind, 0) + 1
                summary["results"].append(item)
            summary["outcomes"] = outcomes
        return summary

    def _on_task_done(self, run: ClaimedRun, task: asyncio.Task[Any]) -> None:
        self._active_tasks.pop(run.id, None)
        self._active_runs.pop(run.id, None)
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            log.error(
                "scheduler.run_task_crashed",
                extra={"run_id": str(run.id), "job": run.job_name, "error": _truncate_error(str(exc))},
            )

    async def _loop_tick(self) -> bool:
        current = self._now()
        ok = True
        for name, fn in (
            ("schedule_due_runs", self.schedule_due_runs),
            ("expire_old_queued", self.expire_old_queued),
            ("recover_stale_runs", self.recover_stale_runs),
        ):
            try:
                await fn(current)
            except Exception:  # noqa: BLE001 - keep the scheduler alive; heartbeat records the failure
                ok = False
                log.exception("scheduler.%s_failed", name)
        free = max(0, int(self.config.concurrency) - len(self._active_tasks))
        if free > 0 and not self._stop.is_set():
            try:
                claimed = await self.claim_runs(current, limit=free)
            except Exception:  # noqa: BLE001
                ok = False
                log.exception("scheduler.claim_runs_failed")
                claimed = []
            for run in claimed:
                task = asyncio.create_task(self.execute_run(run), name=f"job_run:{run.id}")
                self._active_tasks[run.id] = task
                self._active_runs[run.id] = run
                task.add_done_callback(partial(self._on_task_done, run))
        return ok

    async def run_forever(self) -> None:
        """Poll loop until SIGINT/SIGTERM (or :meth:`request_stop`), then drain gracefully."""
        self._install_signal_handlers()
        await self.startup_check()
        self._write_heartbeat()
        log.info(
            "scheduler.started",
            extra={
                "concurrency": self.config.concurrency,
                "poll_interval_seconds": self.config.poll_interval_seconds,
                "cron_lookback_seconds": self.config.cron_lookback_seconds,
            },
        )
        try:
            while not self._stop.is_set():
                healthy = await self._loop_tick()
                if healthy:
                    self._write_heartbeat()
                try:
                    await asyncio.wait_for(
                        self._stop.wait(), timeout=max(0.05, float(self.config.poll_interval_seconds))
                    )
                except TimeoutError:
                    pass
        finally:
            await self.shutdown()
            await self.aclose()
            log.info("scheduler.stopped")

    async def shutdown(self) -> None:
        """Graceful stop: wait for in-flight runs, cancel the rest, requeue interrupted runs."""
        self._stop.set()
        active_tasks = dict(self._active_tasks)
        # Snapshot the claimed-run metadata before cancelling: done callbacks pop _active_runs when
        # the tasks finish, so the requeue loop must not depend on that mapping afterwards.
        active_runs: dict[uuid.UUID, ClaimedRun] = {
            run_id: self._active_runs[run_id] for run_id in active_tasks if run_id in self._active_runs
        }
        if not active_tasks:
            return
        grace = max(0.0, float(self.config.shutdown_grace_seconds))
        log.info("scheduler.draining", extra={"active": len(active_tasks), "grace_seconds": grace})
        if grace > 0.0:
            try:
                await asyncio.wait(list(active_tasks.values()), timeout=grace)
            except Exception:  # noqa: BLE001
                log.exception("scheduler.drain_wait_failed")
        pending_ids = [run_id for run_id, task in active_tasks.items() if not task.done()]
        for run_id in pending_ids:
            active_tasks[run_id].cancel()
        if pending_ids:
            await asyncio.gather(
                *(active_tasks[run_id] for run_id in pending_ids), return_exceptions=True
            )
        # Return interrupted runs to QUEUED without consuming an attempt (conditional on RUNNING,
        # so an operator CANCELLED row or an already-finalized run is never resurrected).
        for run_id in pending_ids:
            run = active_runs.get(run_id)
            if run is not None:
                await self._requeue_interrupted(run)
        # Allow done callbacks to clear remaining state.
        await asyncio.sleep(0)


# --------------------------------------------------------------------------- CLI -------------------
def _parse_now(value: str | None) -> datetime | None:
    if value is None:
        return None
    text_value = value.strip()
    if text_value.endswith("Z"):
        text_value = text_value[:-1] + "+00:00"
    parsed = datetime.fromisoformat(text_value)
    return _as_utc(parsed)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m app.workers.scheduler",
        description="External dispatcher/cron scheduler for platform.job_run",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="run a single tick (schedule/expire/recover, claim up to concurrency and wait); "
        "exits 1 if any claimed run ended FAILED or a phase errored",
    )
    parser.add_argument("--now", default=None, help="ISO-8601 UTC clock override for --once (ops/tests)")
    args = parser.parse_args(argv)
    configure_logging(get_settings().log_level)
    scheduler = Scheduler.from_env()

    async def _run() -> int:
        if args.once:
            try:
                summary = await scheduler.run_once(_parse_now(args.now))
            finally:
                await scheduler.aclose()
            print(json.dumps(summary, indent=2, default=str))
            failed = int(summary.get("outcomes", {}).get("failed", 0))
            return 1 if failed > 0 or int(summary.get("errors", 0) or 0) > 0 else 0
        await scheduler.run_forever()
        return 0

    try:
        return asyncio.run(_run())
    except KeyboardInterrupt:
        return 0
    except RuntimeError as exc:
        log.error("scheduler.fatal", extra={"error": str(exc)})
        print(f"scheduler: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
