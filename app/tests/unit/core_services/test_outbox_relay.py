"""Unit tests for the outbox relay primitives (FO1): backoff/jitter, heartbeat, serialization, batch logic.

The SQL claim/mark path and the production-like role/RLS/trigger combination are exercised by
``app/tests/migrations/test_0046_outbox_relay.py`` and
``app/tests/integration/platform_boundary/test_outbox_relay_fo1.py``; these tests use an in-memory
fake session/Redis so poison vs. transport failure classification, attempt accounting, backoff
bounds and heartbeat freshness are deterministic and run without Postgres/Redis.
"""

from __future__ import annotations

import json
import os
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import redis.exceptions

from app.core import outbox, outbox_relay
from app.core.outbox import OutboxTransientError, RelayBatchResult, relay_batch, serialize_payload
from app.core.outbox_relay import (
    RelayConfig,
    compute_backoff,
    heartbeat_is_fresh,
    write_heartbeat,
)


class _MappingsResult:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = rows

    def mappings(self) -> _MappingsResult:
        return self

    def __iter__(self):
        return iter(self._rows)

    def __len__(self) -> int:
        return len(self._rows)


class _FakeSession:
    """Minimal AsyncSession double for ``relay_batch``: records SQL and returns claimed rows."""

    def __init__(self, rows: list[dict[str, Any]], *, mark_published: bool = True) -> None:
        self.rows = rows
        self.mark_published = mark_published
        self.claim_params: dict[str, Any] | None = None
        self.marked_published: list[dict[str, Any]] = []
        self.marked_failed: list[dict[str, Any]] = []
        self._claim_consumed = False

    async def execute(self, stmt: Any, params: dict[str, Any] | None = None) -> Any:
        sql = str(stmt)
        if "claim_outbox_batch" in sql:
            self.claim_params = dict(params or {})
            return _MappingsResult(self.rows)
        if "mark_outbox_failed" in sql:
            self.marked_failed.append(dict(params or {}))
            return _MappingsResult([])
        raise AssertionError(f"unexpected execute: {sql}")

    async def scalar(self, stmt: Any, params: dict[str, Any] | None = None) -> Any:
        sql = str(stmt)
        if "mark_outbox_published" in sql:
            self.marked_published.append(dict(params or {}))
            return self.mark_published
        raise AssertionError(f"unexpected scalar: {sql}")


class _FakeRedis:
    def __init__(self, *, fail_ids: set[str] | None = None, error: BaseException | None = None) -> None:
        self.fail_ids = set(fail_ids or set())
        self.error = error
        self.entries: list[tuple[str, dict[str, str]]] = []
        self.calls = 0

    async def xadd(self, stream_key: str, fields: dict[str, str]) -> str:
        self.calls += 1
        if self.error is not None:
            raise self.error
        if fields["event_id"] in self.fail_ids:
            raise RuntimeError("poison event: unprocessable payload")
        self.entries.append((stream_key, fields))
        return f"{time.time_ns()}-0"


def _row(
    *,
    event_id: uuid.UUID | None = None,
    occurred_at: datetime | None = None,
    attempts: int = 0,
    payload: Any = None,
    event_type: str = "order.demand.changed",
) -> dict[str, Any]:
    now = datetime.now(UTC)
    return {
        "id": uuid.uuid4(),
        "tenant_id": uuid.uuid4(),
        "event_id": event_id or uuid.uuid4(),
        "aggregate_type": "order_demand",
        "aggregate_id": uuid.uuid4(),
        "aggregate_version": 1,
        "event_type": event_type,
        "event_version": "1.0.0",
        "payload": {"event_id": str(event_id), "data": {"qty": 1}} if payload is None else payload,
        "occurred_at": occurred_at or now,
        "correlation_id": None,
        "causation_id": None,
        "published_at": None,
        "attempts": attempts,
        "last_error": None,
    }


# --------------------------------------------------------------------------- payload/backoff/heartbeat
def test_serialize_payload_is_valid_json_for_dict_and_passthrough_for_str() -> None:
    payload = {"event_id": "e1", "data": {"qty": 2, "at": datetime(2026, 1, 1, tzinfo=UTC)}}
    encoded = serialize_payload(payload)
    assert isinstance(encoded, str)
    decoded = json.loads(encoded)
    assert decoded["event_id"] == "e1"
    assert decoded["data"]["qty"] == 2
    assert decoded["data"]["at"].startswith("2026-01-01")
    assert serialize_payload('{"already":"json"}') == '{"already":"json"}'
    assert serialize_payload(b'{"bytes":1}') == '{"bytes":1}'
    assert serialize_payload(None) == "{}"


@pytest.mark.parametrize(
    ("attempt_index", "low", "high"),
    [(0, 0.25, 0.5), (1, 0.5, 1.0), (2, 1.0, 2.0), (5, 8.0, 16.0), (50, 15.0, 30.0)],
)
def test_compute_backoff_is_bounded_exponential_with_jitter(
    attempt_index: int, low: float, high: float
) -> None:
    assert compute_backoff(attempt_index, base=0.5, cap=30.0, rng=lambda: 0.0) == pytest.approx(low)
    assert compute_backoff(attempt_index, base=0.5, cap=30.0, rng=lambda: 1.0) == pytest.approx(high)
    mid = compute_backoff(attempt_index, base=0.5, cap=30.0, rng=lambda: 0.5)
    assert low <= mid <= high
    assert mid <= 30.0


def test_compute_backoff_edge_cases() -> None:
    assert compute_backoff(0, base=0.0, cap=30.0) == 0.0
    assert compute_backoff(0, base=0.5, cap=0.0) == 0.0
    # negative / huge attempt indexes are clamped, never raising or exceeding the cap
    assert compute_backoff(-5, base=0.5, cap=1.0, rng=lambda: 1.0) == pytest.approx(0.5)
    assert compute_backoff(10_000, base=0.5, cap=2.0, rng=lambda: 1.0) == pytest.approx(2.0)
    # rng is clamped to [0, 1]
    assert 0.25 <= compute_backoff(0, base=0.5, cap=30.0, rng=lambda: 5.0) <= 0.5
    assert 0.25 <= compute_backoff(0, base=0.5, cap=30.0, rng=lambda: -5.0) <= 0.5


def test_heartbeat_file_write_freshness_and_staleness(tmp_path: Any) -> None:
    path = tmp_path / "nested" / "scm-outbox-relay.heartbeat"
    assert heartbeat_is_fresh(str(path)) is False  # missing file -> unhealthy
    assert write_heartbeat(str(path)) is True
    assert path.exists()
    assert heartbeat_is_fresh(str(path), max_age_seconds=45.0) is True
    assert float(path.read_text(encoding="utf-8").strip()) == pytest.approx(time.time(), abs=5.0)
    # stale mtime fails the healthcheck threshold (no reliance on process liveness)
    stale = time.time() - 120.0
    os.utime(path, (stale, stale))
    assert heartbeat_is_fresh(str(path), max_age_seconds=45.0) is False
    assert heartbeat_is_fresh(str(path), max_age_seconds=300.0) is True
    # empty path disables the heartbeat; unwritable path returns False instead of raising
    assert write_heartbeat("") is False
    assert heartbeat_is_fresh("") is False
    blocker = tmp_path / "blocker"
    blocker.write_text("x", encoding="utf-8")
    assert write_heartbeat(str(blocker / "heartbeat")) is False


def test_relay_config_defaults_and_env_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in (
        "OUTBOX_POLL_INTERVAL_SECONDS",
        "OUTBOX_BATCH_SIZE",
        "OUTBOX_MAX_ATTEMPTS",
        "OUTBOX_STREAM_KEY",
        "OUTBOX_HEARTBEAT_FILE",
        "OUTBOX_BACKOFF_INITIAL_SECONDS",
        "OUTBOX_BACKOFF_MAX_SECONDS",
    ):
        monkeypatch.delenv(key, raising=False)
    defaults = RelayConfig.from_env()
    assert defaults.poll_interval_seconds == 0.5
    assert defaults.batch_size == 100
    assert defaults.max_attempts == 5
    assert defaults.stream_key == "inventory.events"
    assert defaults.heartbeat_file == "/tmp/scm-outbox-relay.heartbeat"
    monkeypatch.setenv("OUTBOX_POLL_INTERVAL_SECONDS", "0.05")
    monkeypatch.setenv("OUTBOX_BATCH_SIZE", "7")
    monkeypatch.setenv("OUTBOX_MAX_ATTEMPTS", "2")
    monkeypatch.setenv("OUTBOX_STREAM_KEY", "inventory.events.test")
    monkeypatch.setenv("OUTBOX_HEARTBEAT_FILE", "/tmp/custom.heartbeat")
    monkeypatch.setenv("OUTBOX_BACKOFF_INITIAL_SECONDS", "0.25")
    monkeypatch.setenv("OUTBOX_BACKOFF_MAX_SECONDS", "3")
    custom = RelayConfig.from_env()
    assert custom.poll_interval_seconds == pytest.approx(0.05)
    assert custom.batch_size == 7
    assert custom.max_attempts == 2
    assert custom.stream_key == "inventory.events.test"
    assert custom.heartbeat_file == "/tmp/custom.heartbeat"
    assert custom.backoff_initial_seconds == pytest.approx(0.25)
    assert custom.backoff_max_seconds == pytest.approx(3.0)
    # invalid values fall back to defaults; minimums are clamped
    monkeypatch.setenv("OUTBOX_POLL_INTERVAL_SECONDS", "nope")
    monkeypatch.setenv("OUTBOX_BATCH_SIZE", "0")
    monkeypatch.setenv("OUTBOX_MAX_ATTEMPTS", "-3")
    fallback = RelayConfig.from_env()
    assert fallback.poll_interval_seconds == 0.5
    assert fallback.batch_size == 1
    assert fallback.max_attempts == 1


# --------------------------------------------------------------------------- relay_batch logic
async def test_relay_batch_publishes_and_marks_each_event() -> None:
    rows = [_row(), _row()]
    session = _FakeSession(rows)
    redis = _FakeRedis()
    result = await relay_batch(session, redis, batch_size=25, stream_key="test.stream", max_attempts=3)
    assert result == RelayBatchResult(claimed=2, published=2, failed=0, poisoned=0)
    assert session.claim_params == {"limit": 25, "max_attempts": 3}
    assert len(redis.entries) == 2
    assert all(stream == "test.stream" for stream, _ in redis.entries)
    for (_, fields), row in zip(redis.entries, rows, strict=True):
        assert fields["event_id"] == str(row["event_id"])
        assert fields["event_type"] == row["event_type"]
        assert json.loads(fields["payload"]) == row["payload"]
    assert [m["id"] for m in session.marked_published] == [row["id"] for row in rows]
    assert [m["occurred_at"] for m in session.marked_published] == [row["occurred_at"] for row in rows]
    assert session.marked_failed == []


async def test_relay_batch_clamps_batch_size_and_max_attempts() -> None:
    session = _FakeSession([])
    result = await relay_batch(session, _FakeRedis(), batch_size=99_999, max_attempts=0)
    assert result == RelayBatchResult()
    assert session.claim_params == {"limit": outbox.MAX_BATCH_SIZE, "max_attempts": 1}


async def test_relay_batch_poison_event_is_recorded_and_does_not_block_others() -> None:
    poison = _row(attempts=1)
    healthy = _row(attempts=0)
    session = _FakeSession([poison, healthy])
    redis = _FakeRedis(fail_ids={str(poison["event_id"])})
    result = await relay_batch(session, redis, max_attempts=3)
    assert result == RelayBatchResult(claimed=2, published=1, failed=1, poisoned=0)
    assert [fields["event_id"] for _, fields in redis.entries] == [str(healthy["event_id"])]
    assert len(session.marked_failed) == 1
    failed = session.marked_failed[0]
    assert failed["id"] == poison["id"]
    assert failed["occurred_at"] == poison["occurred_at"]
    assert "RuntimeError: poison event" in failed["error"]
    # only the healthy event is marked published; the poison event is not
    assert [m["id"] for m in session.marked_published] == [healthy["id"]]
    # when the failed attempt reaches max_attempts the event is reported as poisoned
    session2 = _FakeSession([_row(attempts=2)])
    row = session2.rows[0]
    result2 = await relay_batch(session2, _FakeRedis(fail_ids={str(row["event_id"])}), max_attempts=3)
    assert result2 == RelayBatchResult(claimed=1, published=0, failed=1, poisoned=1)


async def test_relay_batch_transient_redis_error_aborts_batch_without_attempt_marks() -> None:
    rows = [_row(), _row()]
    session = _FakeSession(rows)
    fake_redis = _FakeRedis(error=redis.exceptions.ConnectionError("redis down"))
    with pytest.raises(OutboxTransientError, match="redis unavailable"):
        await relay_batch(session, fake_redis, max_attempts=3)
    # no progress was recorded: the caller rolls back and retries after backoff
    assert session.marked_failed == []
    assert session.marked_published == []
    assert fake_redis.entries == []


async def test_relay_batch_transport_like_errors_are_transient() -> None:
    for exc in (
        redis.exceptions.TimeoutError("timeout"),
        redis.exceptions.BusyLoadingError("loading"),
        redis.exceptions.ReadOnlyError("replica"),
        ConnectionResetError("reset"),
        TimeoutError("socket timeout"),
    ):
        session = _FakeSession([_row()])
        with pytest.raises(OutboxTransientError):
            await relay_batch(session, _FakeRedis(error=exc))
        assert session.marked_failed == []
        assert session.marked_published == []


async def test_relay_batch_skips_mark_failure_defensively() -> None:
    rows = [_row()]
    session = _FakeSession(rows, mark_published=False)
    result = await relay_batch(session, _FakeRedis())
    assert result == RelayBatchResult(claimed=1, published=0, failed=1, poisoned=0)


async def test_relay_once_compat_wrapper_returns_published_count() -> None:
    session = _FakeSession([_row(), _row()])
    redis = _FakeRedis()
    published = await outbox.relay_once(session, redis, batch_size=10, stream_key="s", max_attempts=4)
    assert published == 2
    assert session.claim_params == {"limit": 10, "max_attempts": 4}
    assert len(redis.entries) == 2


def test_relay_module_exposes_production_constants() -> None:
    # Sanity: defaults and module entrypoint wiring used by docker-compose.prod.yml.
    assert outbox_relay.HEARTBEAT_FILE == "/tmp/scm-outbox-relay.heartbeat"
    assert outbox_relay.HEARTBEAT_MAX_AGE_SECONDS == 45.0
    assert callable(outbox_relay.main)


def test_compose_outbox_relay_healthcheck_uses_heartbeat_mtime_not_cmdline() -> None:
    repo_root = Path(__file__).resolve().parents[4]
    compose = (repo_root / "docker-compose.prod.yml").read_text(encoding="utf-8")
    block = compose.split("  outbox-relay:\n", 1)[1].split("\n  scheduler:\n", 1)[0]
    healthcheck = block.split("    healthcheck:\n", 1)[1]
    assert "OUTBOX_HEARTBEAT_FILE" in healthcheck
    assert "/tmp/scm-outbox-relay.heartbeat" in healthcheck
    assert "getmtime" in healthcheck and "< 45" in healthcheck
    assert "cmdline" not in healthcheck  # no cmdline-only liveness check
    assert "start_period: 45s" in healthcheck
    # The relay service waits for Redis and drains gracefully on shutdown.
    assert "stop_grace_period: 20s" in block
    assert "condition: service_healthy" in block
    docs = (repo_root / "deployment" / "VPS-DEPLOYMENT.md").read_text(encoding="utf-8")
    assert "OUTBOX_HEARTBEAT_FILE" in docs
    assert "/tmp/scm-outbox-relay.heartbeat" in docs
