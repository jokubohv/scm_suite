"""Outbox relay worker: claims ``platform.outbox_event`` batches and publishes to Redis Streams.

Production defect FO1 (SWARM-20261230): the relay previously ran ``SELECT ... FOR UPDATE`` +
``UPDATE`` directly as the non-owner RLS app login, which the append-only hardening forbids. It now
claims/marks through the ``SECURITY DEFINER`` functions added in migration ``0046_outbox_relay``
(see :mod:`app.core.outbox`), so the outbox table remains append-only for every direct write.

Operational behaviour:

* **Healthy tick** = claim + publish + progress marks + commit succeeded (idle ticks with no rows
  count as healthy). After each healthy tick the relay atomically refreshes a heartbeat file
  (default ``/tmp/scm-outbox-relay.heartbeat``, override ``OUTBOX_HEARTBEAT_FILE``) whose mtime the
  compose healthcheck reads; the heartbeat is *not* refreshed while DB/Redis failures persist, so a
  stalled relay turns ``unhealthy`` instead of falsely reporting healthy (the old healthcheck only
  grepped ``/proc/*/cmdline``).
* **Batch failures** (DB error, Redis outage) are logged with traceback and retried with bounded
  exponential backoff + jitter (``OUTBOX_BACKOFF_INITIAL_SECONDS`` .. ``OUTBOX_BACKOFF_MAX_SECONDS``)
  so an outage does not flood logs at 2/s. Redis transport failures do not burn per-event attempts.
* **Poison events** are recorded via ``mark_outbox_failed`` (attempts/last_error) and skipped after
  ``OUTBOX_MAX_ATTEMPTS`` (default 5) by the claim function; they never block healthy events and are
  surfaced in ``/internal/deps`` as ``outbox.failed``.
* **Graceful shutdown**: SIGINT/SIGTERM set the stop event; the in-flight batch is committed and the
  Redis client is closed. Stream delivery is at-least-once (see :mod:`app.core.outbox`).
"""

from __future__ import annotations

import asyncio
import logging
import os
import random
import signal
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from redis.asyncio import from_url as redis_from_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import get_settings
from app.core.logging import configure_logging
from app.core.outbox import (
    DEFAULT_BATCH_SIZE,
    MAX_DELIVERY_ATTEMPTS,
    STREAM_KEY,
    OutboxTransientError,
    RelayBatchResult,
    relay_batch,
)
from app.db.session import get_engine

log = logging.getLogger("outbox.relay")

POLL_INTERVAL_SECONDS = 0.5
BACKOFF_INITIAL_SECONDS = 0.5
BACKOFF_MAX_SECONDS = 30.0
HEARTBEAT_FILE = "/tmp/scm-outbox-relay.heartbeat"
HEARTBEAT_MAX_AGE_SECONDS = 45.0


def _env_float(name: str, default: float, *, minimum: float) -> float:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw)
    except ValueError:
        log.warning("outbox.relay.invalid_env name=%s value=%r using_default=%s", name, raw, default)
        return default
    return max(minimum, value)


def _env_int(name: str, default: int, *, minimum: int) -> int:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw)
    except ValueError:
        log.warning("outbox.relay.invalid_env name=%s value=%r using_default=%s", name, raw, default)
        return default
    return max(minimum, value)


@dataclass(frozen=True, slots=True)
class RelayConfig:
    """Runtime knobs (env-driven; no new required production env keys)."""

    poll_interval_seconds: float = POLL_INTERVAL_SECONDS
    batch_size: int = DEFAULT_BATCH_SIZE
    max_attempts: int = MAX_DELIVERY_ATTEMPTS
    stream_key: str = STREAM_KEY
    heartbeat_file: str = HEARTBEAT_FILE
    backoff_initial_seconds: float = BACKOFF_INITIAL_SECONDS
    backoff_max_seconds: float = BACKOFF_MAX_SECONDS

    @classmethod
    def from_env(cls) -> RelayConfig:
        return cls(
            poll_interval_seconds=_env_float("OUTBOX_POLL_INTERVAL_SECONDS", POLL_INTERVAL_SECONDS, minimum=0.05),
            batch_size=_env_int("OUTBOX_BATCH_SIZE", DEFAULT_BATCH_SIZE, minimum=1),
            max_attempts=_env_int("OUTBOX_MAX_ATTEMPTS", MAX_DELIVERY_ATTEMPTS, minimum=1),
            stream_key=os.environ.get("OUTBOX_STREAM_KEY", STREAM_KEY).strip() or STREAM_KEY,
            heartbeat_file=os.environ.get("OUTBOX_HEARTBEAT_FILE", HEARTBEAT_FILE),
            backoff_initial_seconds=_env_float(
                "OUTBOX_BACKOFF_INITIAL_SECONDS", BACKOFF_INITIAL_SECONDS, minimum=0.0
            ),
            backoff_max_seconds=_env_float("OUTBOX_BACKOFF_MAX_SECONDS", BACKOFF_MAX_SECONDS, minimum=0.0),
        )


def compute_backoff(
    attempt_index: int,
    *,
    base: float = BACKOFF_INITIAL_SECONDS,
    cap: float = BACKOFF_MAX_SECONDS,
    rng: Callable[[], float] = random.random,
) -> float:
    """Bounded exponential backoff with 50%-100% jitter (``attempt_index`` 0 = first failure)."""
    if base <= 0 or cap <= 0:
        return 0.0
    exponent = max(0, min(int(attempt_index), 20))
    ceiling = min(float(cap), float(base) * (2.0**exponent))
    jitter = 0.5 + 0.5 * min(max(float(rng()), 0.0), 1.0)
    return min(float(cap), max(0.0, ceiling * jitter))


def write_heartbeat(path: str | None) -> bool:
    """Atomically refresh the heartbeat file with the current epoch seconds; never raises."""
    if not path:
        return False
    try:
        directory = os.path.dirname(path)
        if directory:
            os.makedirs(directory, exist_ok=True)
        tmp = f"{path}.tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            handle.write(f"{time.time():.3f}\n")
        os.replace(tmp, path)
        return True
    except OSError:
        log.warning("outbox.relay.heartbeat_write_failed path=%s", path)
        return False


def heartbeat_is_fresh(path: str | None, *, max_age_seconds: float = HEARTBEAT_MAX_AGE_SECONDS) -> bool:
    """Return True when the heartbeat file exists and its mtime is within ``max_age_seconds``."""
    if not path:
        return False
    try:
        return (time.time() - os.path.getmtime(path)) < float(max_age_seconds)
    except OSError:
        return False


def _record_success(result: RelayBatchResult, *, duration_ms: int) -> None:
    if result.claimed:
        log.info(
            "outbox.relay.batch_published claimed=%d published=%d failed=%d poisoned=%d duration_ms=%d",
            result.claimed,
            result.published,
            result.failed,
            result.poisoned,
            duration_ms,
        )
    else:
        log.debug("outbox.relay.idle")


async def run(
    *,
    config: RelayConfig | None = None,
    stop: asyncio.Event | None = None,
    session_factory: async_sessionmaker[AsyncSession] | None = None,
    redis: Any | None = None,
) -> None:
    """Run the relay loop until SIGINT/SIGTERM (or ``stop`` is set), then shut down gracefully.

    ``stop``/``session_factory``/``redis`` are optional injection seams for tests; in production
    they default to signal handlers, the app engine/session factory and ``settings.redis_url``.
    """
    config = config or RelayConfig.from_env()
    settings = get_settings()
    owns_redis = redis is None
    if redis is None:
        redis = redis_from_url(settings.redis_url, decode_responses=True)
    if session_factory is None:
        session_factory = async_sessionmaker(get_engine(), expire_on_commit=False)
    if stop is None:
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()

        def _stop(*_: object) -> None:
            stop.set()

        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, _stop)
            except NotImplementedError:  # pragma: no cover - Windows/dev fallback
                signal.signal(sig, _stop)

    log.info(
        "outbox.relay.started poll_interval_s=%.3f batch_size=%d max_attempts=%d heartbeat_file=%s",
        config.poll_interval_seconds,
        config.batch_size,
        config.max_attempts,
        config.heartbeat_file or "-",
    )
    failure_streak = 0
    try:
        while not stop.is_set():
            started = time.monotonic()
            wait_seconds = 0.0
            try:
                async with session_factory() as session:
                    result = await relay_batch(
                        session,
                        redis,
                        batch_size=config.batch_size,
                        stream_key=config.stream_key,
                        max_attempts=config.max_attempts,
                    )
                    await session.commit()
            except Exception as exc:  # noqa: BLE001 - keep the relay alive; log + bounded backoff
                failure_streak += 1
                delay = compute_backoff(
                    failure_streak - 1,
                    base=config.backoff_initial_seconds,
                    cap=config.backoff_max_seconds,
                )
                wait_seconds = delay
                if isinstance(exc, OutboxTransientError):
                    log.exception(
                        "outbox.relay.batch_failed failures=%d backoff_s=%.3f reason=redis_unavailable",
                        failure_streak,
                        delay,
                    )
                else:
                    log.exception(
                        "outbox.relay.batch_failed failures=%d backoff_s=%.3f",
                        failure_streak,
                        delay,
                    )
            else:
                failure_streak = 0
                # Healthy tick: refresh the heartbeat even when idle. The healthcheck only reads
                # mtime, so a persistent failure keeps it stale and turns the container unhealthy.
                write_heartbeat(config.heartbeat_file)
                duration_ms = int((time.monotonic() - started) * 1000)
                _record_success(result, duration_ms=duration_ms)
                # Drain backlogs back-to-back; idle ticks poll at the configured interval.
                wait_seconds = config.poll_interval_seconds if result.published == 0 else 0.0
            if wait_seconds > 0 and not stop.is_set():
                try:
                    await asyncio.wait_for(stop.wait(), timeout=wait_seconds)
                except TimeoutError:
                    pass
    finally:
        if owns_redis:
            try:
                await redis.aclose()
            except Exception:  # noqa: BLE001 - shutdown must not mask the loop outcome
                log.warning("outbox.relay.redis_close_failed", exc_info=True)
        log.info("outbox.relay.stopped")


def main() -> None:
    configure_logging(get_settings().log_level)
    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        sys.exit(0)


if __name__ == "__main__":
    main()
