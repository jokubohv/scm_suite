"""Transactional outbox writer + relay primitives (FS-00 platform.events).

Events are inserted in the caller's transaction; the relay publishes them to Redis Streams and marks
``published_at``. Payloads are JSON-serialisable dicts validated against the event schema registry by
the emitting module's contract tests (not at runtime hot path).

Relay design (FO1, migration 0046): ``platform.outbox_event`` stays append-only for every direct
write. The relay runs as the non-owner, RLS-constrained application login, so it claims work and
records delivery progress through ``SECURITY DEFINER`` database functions owned by the migration
role (``platform.claim_outbox_batch`` / ``platform.mark_outbox_published`` /
``platform.mark_outbox_failed``). Those functions pin ``search_path``, accept only event ids /
bounded error text, and are the only path allowed to update the three delivery-progress columns
(``published_at``, ``attempts``, ``last_error``); the outbox-specific append-only trigger rejects
every other UPDATE and every DELETE (see migration ``0046_outbox_relay``).

Delivery is **at-least-once**: the Redis ``XADD`` happens before the progress mark commits, so a
crash between the two re-publishes the event on the next batch (consumers must deduplicate on
``event_id``). At-most-once is deliberately not attempted because acknowledging before publishing
could lose events. ``RELATED: design/ARCHITECTURE.md`` D-06.
"""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from redis import exceptions as redis_exceptions
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.models import platform as models

log = logging.getLogger("outbox.relay")

STREAM_KEY = "inventory.events"
DEFAULT_BATCH_SIZE = 100
MAX_BATCH_SIZE = 1000
#: After this many failed delivery attempts a poison event is skipped by the claim function (it is
#: never marked published, its ``last_error`` stays visible and ``/internal/deps`` reports it as
#: ``outbox.failed``). Keep in sync with the default of ``platform.claim_outbox_batch``.
MAX_DELIVERY_ATTEMPTS = 5
ERROR_MAX_CHARS = 1000

#: Failures that mean "the Redis transport is unavailable", not "this event is bad". A batch-level
#: transient failure rolls the transaction back without burning per-event attempts, backs off, and
#: retries later. Any other exception while publishing one event is treated as an event-level
#: (poison) failure so one bad event can never block the rest of the backlog.
TRANSIENT_REDIS_ERRORS: tuple[type[BaseException], ...] = (
    redis_exceptions.ConnectionError,
    redis_exceptions.TimeoutError,
    redis_exceptions.BusyLoadingError,
    redis_exceptions.TryAgainError,
    redis_exceptions.ClusterDownError,
    redis_exceptions.MasterDownError,
    redis_exceptions.MaxConnectionsError,
    redis_exceptions.ReadOnlyError,
    ConnectionError,
    TimeoutError,
    OSError,
)

_CLAIM_SQL = text(
    """
    SELECT id,
           tenant_id,
           event_id,
           aggregate_type,
           aggregate_id,
           aggregate_version,
           event_type,
           event_version,
           payload,
           occurred_at,
           correlation_id,
           causation_id,
           published_at,
           attempts,
           last_error
      FROM platform.claim_outbox_batch(
          CAST(:limit AS integer),
          CAST(:max_attempts AS integer)
      )
    """
)
_MARK_PUBLISHED_SQL = text("SELECT platform.mark_outbox_published(CAST(:id AS uuid), CAST(:occurred_at AS timestamptz))")
_MARK_FAILED_SQL = text(
    "SELECT platform.mark_outbox_failed("
    "CAST(:id AS uuid), CAST(:occurred_at AS timestamptz), CAST(:error AS text))"
)


class OutboxTransientError(RuntimeError):
    """Raised when a batch cannot be published because the Redis transport is unavailable.

    The caller must roll back the transaction (no progress marks are committed) and retry the batch
    after a backoff; per-event ``attempts`` are intentionally not incremented for outages.
    """


@dataclass(frozen=True, slots=True)
class RelayBatchResult:
    """Counts for one relay batch (``relay_once`` returns only ``published`` for compatibility)."""

    claimed: int = 0
    published: int = 0
    failed: int = 0
    poisoned: int = 0


def utc_now() -> datetime:
    return datetime.now(UTC)


def event_envelope(
    *,
    event_type: str,
    tenant_id: str,
    aggregate_type: str,
    aggregate_id: str,
    payload: Mapping[str, Any],
    event_version: str = "1.0.0",
    aggregate_version: int = 1,
    correlation_id: str | None = None,
    causation_id: str | None = None,
) -> dict[str, Any]:
    event_id = str(uuid.uuid4())
    occurred_at = utc_now()
    return {
        "id": str(uuid.uuid4()),
        "tenant_id": tenant_id,
        "event_id": event_id,
        "aggregate_type": aggregate_type,
        "aggregate_id": aggregate_id,
        "aggregate_version": aggregate_version,
        "event_type": event_type,
        "event_version": event_version,
        "payload": {
            "event_id": event_id,
            "event_type": event_type,
            "event_version": event_version,
            "tenant_id": tenant_id,
            "occurred_at": occurred_at.isoformat(),
            "aggregate": {"type": aggregate_type, "id": aggregate_id, "version": aggregate_version},
            "data": dict(payload),
        },
        "occurred_at": occurred_at,
        "correlation_id": correlation_id,
        "causation_id": causation_id,
        "published_at": None,
        "attempts": 0,
        "last_error": None,
    }


async def emit(session: AsyncSession, **kwargs: Any) -> dict[str, Any]:
    """Insert one outbox event in the current transaction (does not commit)."""
    row = event_envelope(**kwargs)
    table = models.metadata.tables["platform.outbox_event"]
    stmt = table.insert().values(**row)
    await session.execute(stmt)
    return row


def serialize_payload(payload: Any) -> str:
    """Render the outbox row's JSONB ``payload`` as a JSON string for the stream entry."""
    if isinstance(payload, str):
        return payload
    if isinstance(payload, bytes | bytearray):
        return bytes(payload).decode("utf-8")
    if payload is None:
        return "{}"
    return json.dumps(payload, separators=(",", ":"), default=str)


def _truncate_error(exc: BaseException) -> str:
    message = f"{type(exc).__name__}: {exc}"
    return message[:ERROR_MAX_CHARS]


async def relay_batch(
    session: AsyncSession,
    redis: Any,
    *,
    batch_size: int = DEFAULT_BATCH_SIZE,
    stream_key: str = STREAM_KEY,
    max_attempts: int = MAX_DELIVERY_ATTEMPTS,
) -> RelayBatchResult:
    """Publish one claimed outbox batch to Redis Streams and record delivery progress.

    The caller owns the transaction and must commit after this returns (and roll back when
    :class:`OutboxTransientError` or any other exception escapes). Claimed rows are locked with
    ``FOR UPDATE SKIP LOCKED`` by ``platform.claim_outbox_batch`` until that commit/rollback, so
    concurrent relay processes claim disjoint batches and never double-publish a row within a
    successful transaction. A crash between ``XADD`` and commit re-publishes on retry
    (at-least-once; consumers deduplicate on ``event_id``).

    Per-event failures are recorded through ``platform.mark_outbox_failed`` (``attempts + 1`` and a
    bounded ``last_error``; ``published_at`` stays NULL) and the loop continues with the next event.
    Once ``attempts`` reaches ``max_attempts`` the claim function skips that event (poison) so it
    never blocks the backlog. Redis transport failures raise :class:`OutboxTransientError` before
    any row is marked, so an outage does not burn attempts.
    """
    limit = max(1, min(int(batch_size), MAX_BATCH_SIZE))
    attempts_cap = max(1, int(max_attempts))
    rows = list(
        (await session.execute(_CLAIM_SQL, {"limit": limit, "max_attempts": attempts_cap})).mappings()
    )
    published = failed = poisoned = 0
    for mapping in rows:
        event_id = mapping["event_id"]
        occurred_at = mapping["occurred_at"]
        attempts_before = int(mapping["attempts"] or 0)
        try:
            payload = serialize_payload(mapping["payload"])
            await redis.xadd(
                stream_key,
                {
                    "event_id": str(event_id),
                    "event_type": str(mapping["event_type"]),
                    "payload": payload,
                },
            )
        except TRANSIENT_REDIS_ERRORS as exc:
            raise OutboxTransientError(
                f"redis unavailable while publishing event {event_id}: {type(exc).__name__}"
            ) from exc
        except Exception as exc:  # noqa: BLE001 - a single bad event must not block the batch
            error_text = _truncate_error(exc)
            attempts_after = attempts_before + 1
            await session.execute(
                _MARK_FAILED_SQL,
                {"id": mapping["id"], "occurred_at": occurred_at, "error": error_text},
            )
            failed += 1
            is_poisoned = attempts_after >= attempts_cap
            if is_poisoned:
                poisoned += 1
            log.warning(
                "outbox.relay.event_failed event_id=%s attempts=%d max_attempts=%d poisoned=%s error=%s",
                event_id,
                attempts_after,
                attempts_cap,
                is_poisoned,
                error_text[:200].replace("\n", " "),
            )
            continue
        marked = await session.scalar(
            _MARK_PUBLISHED_SQL, {"id": mapping["id"], "occurred_at": occurred_at}
        )
        if marked:
            published += 1
        else:
            # Defensive: the claim locked an unpublished row, so this should not happen unless the
            # row was concurrently marked outside the claim (impossible for app roles) or the
            # function/trigger rejected the mark. Treat as a failed (not published) event.
            failed += 1
            log.warning(
                "outbox.relay.mark_not_applied event_id=%s attempts=%d",
                event_id,
                attempts_before + 1,
            )
    result = RelayBatchResult(claimed=len(rows), published=published, failed=failed, poisoned=poisoned)
    if result.claimed:
        log.debug(
            "outbox.relay.batch claimed=%d published=%d failed=%d poisoned=%d",
            result.claimed,
            result.published,
            result.failed,
            result.poisoned,
        )
    return result


async def relay_once(
    session: AsyncSession,
    redis: Any,
    *,
    batch_size: int = DEFAULT_BATCH_SIZE,
    stream_key: str = STREAM_KEY,
    max_attempts: int = MAX_DELIVERY_ATTEMPTS,
) -> int:
    """Publish a batch of unpublished outbox rows to a Redis stream; returns published count.

    Compatibility wrapper over :func:`relay_batch`; the caller owns the transaction (commit after a
    normal return, roll back on any exception, including :class:`OutboxTransientError`).
    """
    result = await relay_batch(
        session,
        redis,
        batch_size=batch_size,
        stream_key=stream_key,
        max_attempts=max_attempts,
    )
    return result.published
