"""Live-DB integration tests for the FO1 outbox relay fix (migration 0046).

Every test runs against a disposable database plus a production-like role layout: the non-superuser
``outbox_app_<hex>`` LOGIN (member of ``platform_app`` / ``platform_auth`` / ``finance_adapter``,
non-BYPASSRLS, created BEFORE migrations) publishes/claims/marks through the SECURITY DEFINER
functions; RLS and the outbox-specific append-only trigger are active the whole time.

Covers:
* events from multiple tenants are claimed/published as the app login (real RLS + trigger), marked
  published exactly once, and drain to ``/internal/deps`` depth 0; payload is valid JSON;
* poison events increment attempts/last_error, never get marked published, do not block healthy
  events, and are skipped by the claim after ``max_attempts`` (surfaced as ``outbox.failed``);
* Redis transport errors raise a transient batch failure, roll back without burning attempts and
  publish once Redis recovers;
* the relay loop writes the heartbeat only on healthy ticks (DB claim + Redis publish + commit),
  does not write it while failing, backs off with jitter and stops gracefully;
* the real ``python -m app.core.outbox_relay`` entrypoint publishes to a real Redis Stream with the
  app login, writes the heartbeat file and exits 0 on SIGTERM.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import subprocess
import sys
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import asyncpg
import pytest
import redis.exceptions
from redis.asyncio import from_url as redis_from_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.core import outbox_relay
from app.core.outbox import STREAM_KEY, OutboxTransientError, RelayBatchResult, relay_batch
from app.core.outbox_relay import RelayConfig, heartbeat_is_fresh
from app.tests.utils.outbox_relay_fixtures import (
    ProdDatabase,
    insert_outbox,
    prod_like_database,
)

pytestmark = pytest.mark.integration

REPO_ROOT = Path(__file__).resolve().parents[4]


async def _open_db(db: ProdDatabase) -> tuple[Any, Any, async_sessionmaker[Any]]:
    admin = await asyncpg.connect(db.admin_dsn)
    engine = create_async_engine(db.app_async_dsn, poolclass=NullPool)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    return admin, engine, factory


async def _run_batch(
    factory: async_sessionmaker[Any],
    redis: Any,
    *,
    max_attempts: int = 5,
    batch_size: int = 100,
    stream_key: str = STREAM_KEY,
) -> RelayBatchResult:
    """One relay transaction: claim/publish/mark then commit (rollback on any exception)."""
    async with factory() as session:
        try:
            result = await relay_batch(
                session,
                redis,
                batch_size=batch_size,
                stream_key=stream_key,
                max_attempts=max_attempts,
            )
            await session.commit()
            return result
        except Exception:
            await session.rollback()
            raise


class _FakeRedis:
    """Async Redis double: records XADD entries and can fail selected events or the transport."""

    def __init__(self, *, fail_ids: set[str] | None = None, errors: list[BaseException] | None = None) -> None:
        self.fail_ids = set(fail_ids or set())
        self.errors = list(errors or [])
        self.entries: list[tuple[str, dict[str, str]]] = []

    async def xadd(self, stream_key: str, fields: dict[str, str]) -> str:
        if self.errors:
            raise self.errors.pop(0)
        if fields["event_id"] in self.fail_ids:
            raise RuntimeError("poison event: cannot publish")
        self.entries.append((stream_key, fields))
        return f"{time.time_ns()}-0"


async def _real_redis_or_skip() -> Any:
    url = os.environ.get("REDIS_URL") or "redis://localhost:56379/1"
    client = redis_from_url(url, decode_responses=True)
    try:
        await client.ping()
    except Exception as exc:  # noqa: BLE001 - environment without Redis skips integration assertions
        await client.aclose()
        pytest.skip(f"Redis unavailable; real-stream relay assertions skipped ({type(exc).__name__})")
    return client


@pytest.fixture()
async def relay_db() -> Any:
    try:
        async with prod_like_database("inv_relay_fo1") as db:
            yield db
    except asyncpg.InsufficientPrivilegeError as exc:  # pragma: no cover - privilege-limited CI
        pytest.skip(f"database role cannot create login roles; prod-like relay test skipped ({exc})")


async def test_relay_publishes_across_tenants_as_app_login_and_drains(relay_db: ProdDatabase) -> None:
    admin, engine, factory = await _open_db(relay_db)
    try:
        tenant_a, tenant_b = uuid.uuid4(), uuid.uuid4()
        now = datetime.now(UTC)
        row_a = await insert_outbox(
            admin, tenant_id=tenant_a, occurred_at=now - timedelta(seconds=30), event_type="order.demand.changed"
        )
        row_b = await insert_outbox(
            admin, tenant_id=tenant_b, occurred_at=now - timedelta(seconds=20), event_type="inventory.adjusted"
        )
        # RLS is active for the app login: without a tenant GUC it sees no non-system tenant rows.
        app = await asyncpg.connect(relay_db.app_dsn)
        try:
            assert await app.fetchval("SELECT count(*) FROM platform.outbox_event") == 0
        finally:
            await app.close()

        fake = _FakeRedis()
        result = await _run_batch(factory, fake, stream_key="inventory.events.test")
        assert result == RelayBatchResult(claimed=2, published=2, failed=0, poisoned=0)
        assert [(stream, fields["event_id"]) for stream, fields in fake.entries] == [
            ("inventory.events.test", str(row_a["event_id"])),
            ("inventory.events.test", str(row_b["event_id"])),
        ]
        for _, fields in fake.entries:
            assert set(fields) == {"event_id", "event_type", "payload"}
            decoded = json.loads(fields["payload"])
            assert decoded["event_id"] == fields["event_id"]

        stored = await admin.fetch(
            "SELECT tenant_id, event_id, published_at, attempts, last_error, payload "
            "FROM platform.outbox_event ORDER BY occurred_at"
        )
        assert [row["event_id"] for row in stored] == [row_a["event_id"], row_b["event_id"]]
        for row in stored:
            assert row["published_at"] is not None
            assert row["attempts"] == 1
            assert row["last_error"] is None
            assert json.loads(row["payload"])["event_id"] == str(row["event_id"])

        # Counts drain: nothing unpublished remains and the global deps aggregate reflects it.
        assert await admin.fetchval(
            "SELECT count(*) FROM platform.outbox_event WHERE published_at IS NULL"
        ) == 0
        deps = await admin.fetchrow("SELECT * FROM platform.deps_metrics(5)")
        assert deps["outbox_depth"] == 0
        assert deps["outbox_oldest_age_s"] is None
        assert deps["outbox_failed"] == 0

        # Re-running the relay claims nothing (no double publish for already-marked rows).
        result2 = await _run_batch(factory, fake, stream_key="inventory.events.test")
        assert result2 == RelayBatchResult()
        assert len(fake.entries) == 2
    finally:
        await admin.close()
        await engine.dispose()


async def test_relay_publishes_to_real_redis_stream(relay_db: ProdDatabase) -> None:
    redis = await _real_redis_or_skip()
    admin, engine, factory = await _open_db(relay_db)
    stream_key = f"{STREAM_KEY}.test.{uuid.uuid4().hex[:12]}"
    try:
        tenant = uuid.uuid4()
        now = datetime.now(UTC)
        first = await insert_outbox(admin, tenant_id=tenant, occurred_at=now - timedelta(seconds=10))
        second = await insert_outbox(admin, tenant_id=tenant, occurred_at=now - timedelta(seconds=5))
        result = await _run_batch(factory, redis, stream_key=stream_key)
        assert result == RelayBatchResult(claimed=2, published=2, failed=0, poisoned=0)
        entries = await redis.xrange(stream_key)
        assert [fields["event_id"] for _, fields in entries] == [
            str(first["event_id"]),
            str(second["event_id"]),
        ]
        for _, fields in entries:
            assert set(fields) == {"event_id", "event_type", "payload"}
            decoded = json.loads(fields["payload"])
            assert decoded["event_id"] == fields["event_id"]
            assert fields["event_type"] == "order.demand.changed"
        assert await admin.fetchval(
            "SELECT count(*) FROM platform.outbox_event WHERE published_at IS NOT NULL"
        ) == 2
    finally:
        await redis.delete(stream_key)
        await redis.aclose()
        await admin.close()
        await engine.dispose()


async def test_poison_event_does_not_block_and_is_skipped_after_max_attempts(relay_db: ProdDatabase) -> None:
    admin, engine, factory = await _open_db(relay_db)
    try:
        tenant = uuid.uuid4()
        now = datetime.now(UTC)
        poison = await insert_outbox(
            admin, tenant_id=tenant, occurred_at=now - timedelta(seconds=90), event_type="quality.hold"
        )
        healthy1 = await insert_outbox(
            admin, tenant_id=tenant, occurred_at=now - timedelta(seconds=80), event_type="inventory.adjusted"
        )
        healthy2 = await insert_outbox(
            admin, tenant_id=tenant, occurred_at=now - timedelta(seconds=70), event_type="procurement.received"
        )
        fake = _FakeRedis(fail_ids={str(poison["event_id"])})

        # Batch 1: poison fails (attempt 1/2) but the two healthy events publish in the same batch.
        first = await _run_batch(factory, fake, max_attempts=2)
        assert first == RelayBatchResult(claimed=3, published=2, failed=1, poisoned=0)
        assert [fields["event_id"] for _, fields in fake.entries] == [
            str(healthy1["event_id"]),
            str(healthy2["event_id"]),
        ]
        stored = await admin.fetchrow(
            "SELECT published_at, attempts, last_error FROM platform.outbox_event WHERE id = $1", poison["id"]
        )
        assert stored["published_at"] is None
        assert stored["attempts"] == 1
        assert "poison event" in stored["last_error"]
        assert await admin.fetchval(
            "SELECT count(*) FROM platform.outbox_event WHERE published_at IS NOT NULL"
        ) == 2

        # Batch 2: a fresh healthy event still publishes; poison hits max_attempts -> poisoned.
        healthy3 = await insert_outbox(
            admin, tenant_id=tenant, occurred_at=now - timedelta(seconds=10), event_type="wms.shipped"
        )
        second = await _run_batch(factory, fake, max_attempts=2)
        assert second == RelayBatchResult(claimed=2, published=1, failed=1, poisoned=1)
        assert [fields["event_id"] for _, fields in fake.entries][-1] == str(healthy3["event_id"])
        stored = await admin.fetchrow(
            "SELECT published_at, attempts, last_error FROM platform.outbox_event WHERE id = $1", poison["id"]
        )
        assert stored["published_at"] is None
        assert stored["attempts"] == 2
        assert stored["last_error"] is not None

        # Batch 3: the poison row is excluded from the claim (attempts >= max) so it never blocks
        # the queue; the healthy rows are all published and the poison row is still visible as failed.
        third = await _run_batch(factory, fake, max_attempts=2)
        assert third == RelayBatchResult()
        assert len(fake.entries) == 3
        deps = await admin.fetchrow("SELECT * FROM platform.deps_metrics(2)")
        assert deps["outbox_depth"] == 1
        assert deps["outbox_failed"] == 1
        assert await admin.fetchval(
            "SELECT count(*) FROM platform.outbox_event WHERE published_at IS NOT NULL"
        ) == 3
    finally:
        await admin.close()
        await engine.dispose()


async def test_transient_redis_outage_rolls_back_without_burning_attempts(relay_db: ProdDatabase) -> None:
    admin, engine, factory = await _open_db(relay_db)
    try:
        tenant = uuid.uuid4()
        row = await insert_outbox(admin, tenant_id=tenant)
        fake = _FakeRedis(errors=[redis.exceptions.ConnectionError("redis down")])
        with pytest.raises(OutboxTransientError):
            await _run_batch(factory, fake, max_attempts=3)
        # No progress was committed: outage did not consume the event's attempts or record errors.
        stored = await admin.fetchrow(
            "SELECT published_at, attempts, last_error FROM platform.outbox_event WHERE id = $1", row["id"]
        )
        assert stored["published_at"] is None
        assert stored["attempts"] == 0
        assert stored["last_error"] is None
        assert fake.entries == []

        # Redis recovers: next attempt publishes and marks the event once.
        recovered = await _run_batch(factory, fake, max_attempts=3)
        assert recovered == RelayBatchResult(claimed=1, published=1, failed=0, poisoned=0)
        assert [fields["event_id"] for _, fields in fake.entries] == [str(row["event_id"])]
        stored = await admin.fetchrow(
            "SELECT published_at, attempts, last_error FROM platform.outbox_event WHERE id = $1", row["id"]
        )
        assert stored["published_at"] is not None and stored["attempts"] == 1 and stored["last_error"] is None
    finally:
        await admin.close()
        await engine.dispose()


async def test_loop_heartbeat_only_on_healthy_ticks_and_backoff(
    relay_db: ProdDatabase, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    admin, engine, factory = await _open_db(relay_db)
    caplog.set_level(logging.INFO, logger="outbox.relay")
    try:
        heartbeat = tmp_path / "scm-outbox-relay.heartbeat"
        row = await insert_outbox(admin, tenant_id=uuid.uuid4())
        # --- failing loop: Redis unavailable -> no heartbeat, bounded backoff (no hot loop)
        failing_redis = _FakeRedis(errors=[redis.exceptions.ConnectionError("down")] * 50)
        failing_stop = asyncio.Event()
        failing_config = RelayConfig(
            poll_interval_seconds=0.05,
            batch_size=10,
            max_attempts=3,
            stream_key="test.stream",
            heartbeat_file=str(heartbeat),
            backoff_initial_seconds=0.05,
            backoff_max_seconds=0.1,
        )
        failing_task = asyncio.create_task(
            outbox_relay.run(
                config=failing_config,
                stop=failing_stop,
                session_factory=factory,
                redis=failing_redis,
            )
        )
        try:
            await asyncio.sleep(0.3)
            assert heartbeat.exists() is False, "heartbeat must not refresh while DB/Redis fails"
            calls = 50 - len(failing_redis.errors)
            assert 1 <= calls <= 12, f"backoff should bound retries in 0.3s (got {calls} attempts)"
            assert sum("outbox.relay.batch_failed" in r.getMessage() for r in caplog.records) >= 1
        finally:
            failing_stop.set()
            await asyncio.wait_for(failing_task, timeout=5)
        assert heartbeat_is_fresh(str(heartbeat)) is False
        # The outage rolled back each batch: attempts/last_error were not burned.
        stored = await admin.fetchrow(
            "SELECT published_at, attempts, last_error FROM platform.outbox_event WHERE id = $1", row["id"]
        )
        assert stored["published_at"] is None and stored["attempts"] == 0 and stored["last_error"] is None

        # --- recovering loop: fails twice then publishes; heartbeat refreshes on the healthy tick
        caplog.clear()
        flaky_redis = _FakeRedis(
            errors=[redis.exceptions.ConnectionError("down"), redis.exceptions.TimeoutError("slow")]
        )
        stop = asyncio.Event()
        config = RelayConfig(
            poll_interval_seconds=0.05,
            batch_size=10,
            max_attempts=3,
            stream_key="test.stream",
            heartbeat_file=str(heartbeat),
            backoff_initial_seconds=0.02,
            backoff_max_seconds=0.05,
        )
        task = asyncio.create_task(
            outbox_relay.run(config=config, stop=stop, session_factory=factory, redis=flaky_redis)
        )
        try:
            deadline = time.monotonic() + 8.0
            while time.monotonic() < deadline:
                published = await admin.fetchval(
                    "SELECT published_at IS NOT NULL FROM platform.outbox_event WHERE id = $1", row["id"]
                )
                if published and heartbeat.exists():
                    break
                await asyncio.sleep(0.05)
            assert await admin.fetchval(
                "SELECT published_at IS NOT NULL FROM platform.outbox_event WHERE id = $1", row["id"]
            ) is True
            assert heartbeat.exists() is True
            assert [fields["event_id"] for _, fields in flaky_redis.entries] == [str(row["event_id"])]
            assert sum("outbox.relay.batch_failed" in r.getMessage() for r in caplog.records) == 2
            assert any("outbox.relay.batch_published" in r.getMessage() for r in caplog.records)
        finally:
            stop.set()
            await asyncio.wait_for(task, timeout=5)
        assert heartbeat_is_fresh(str(heartbeat), max_age_seconds=45.0) is True
    finally:
        await admin.close()
        await engine.dispose()


async def test_module_entrypoint_publishes_real_redis_and_sigterm_exits_zero(
    relay_db: ProdDatabase, tmp_path: Path
) -> None:
    redis = await _real_redis_or_skip()
    admin = await asyncpg.connect(relay_db.admin_dsn)
    stream_key = f"{STREAM_KEY}.entry.{uuid.uuid4().hex[:12]}"
    heartbeat = tmp_path / "scm-outbox-relay.heartbeat"
    proc: subprocess.Popen[str] | None = None
    try:
        row = await insert_outbox(admin, tenant_id=uuid.uuid4())
        env = dict(os.environ)
        env.update(
            {
                "DATABASE_URL": relay_db.app_async_dsn,
                "ENV": "test",
                "LOG_LEVEL": "INFO",
                "OUTBOX_HEARTBEAT_FILE": str(heartbeat),
                "OUTBOX_STREAM_KEY": stream_key,
                "OUTBOX_POLL_INTERVAL_SECONDS": "0.05",
                "OUTBOX_BACKOFF_INITIAL_SECONDS": "0.05",
                "OUTBOX_BACKOFF_MAX_SECONDS": "0.2",
            }
        )
        proc = subprocess.Popen(
            [sys.executable, "-m", "app.core.outbox_relay"],
            cwd=str(REPO_ROOT),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        deadline = time.monotonic() + 20.0
        ready = False
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                break
            published = await admin.fetchval(
                "SELECT published_at IS NOT NULL FROM platform.outbox_event WHERE id = $1", row["id"]
            )
            if published and heartbeat.exists() and await redis.xlen(stream_key) >= 1:
                ready = True
                break
            await asyncio.sleep(0.1)
        if not ready:
            proc.terminate()
            output, _ = proc.communicate(timeout=10)
            raise AssertionError(f"outbox-relay entrypoint did not publish/refresh heartbeat:\n{output[-4000:]}")
        assert heartbeat_is_fresh(str(heartbeat)) is True
        entries = await redis.xrange(stream_key)
        assert [fields["event_id"] for _, fields in entries] == [str(row["event_id"])]
        assert json.loads(entries[0][1]["payload"])["event_id"] == str(row["event_id"])

        proc.send_signal(signal.SIGTERM)
        output, _ = proc.communicate(timeout=15)
        assert proc.returncode == 0, output[-4000:]
        assert "outbox.relay.started" in output
        assert "outbox.relay.batch_published" in output
        assert "outbox.relay.stopped" in output
        assert await admin.fetchval(
            "SELECT attempts FROM platform.outbox_event WHERE id = $1", row["id"]
        ) == 1
    finally:
        if proc is not None and proc.poll() is None:
            proc.kill()
            proc.communicate(timeout=5)
        await redis.delete(stream_key)
        await redis.aclose()
        await admin.close()
