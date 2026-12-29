"""Unit tests for FS-05 item-level cost-object advisory locking (review 19 observation).

Pure helper tests (no database): deterministic sorted lock keys, de-duplication, UUID normalisation,
unique namespace and per-key transaction-scoped advisory-lock SQL in acquisition order.
"""

from __future__ import annotations

import uuid
from typing import Any

from app.modules.costing.locks import (
    ADVISORY_XACT_LOCK_SQL,
    COST_OBJECT_LOCK_NAMESPACE,
    acquire_cost_object_item_locks,
    cost_object_item_lock_key,
    cost_object_item_lock_keys,
)


class _RecordingSession:
    """Minimal AsyncSession stand-in recording executed statements in order."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def execute(self, statement: Any, params: dict[str, Any] | None = None) -> None:
        self.calls.append((str(statement), dict(params or {})))


def test_item_lock_keys_are_namespaced_deduplicated_and_sorted() -> None:
    tenant = uuid.UUID("11111111-1111-7111-8111-111111111111")
    item_a = uuid.UUID("aaaaaaaa-aaaa-7aaa-8aaa-aaaaaaaaaaaa")
    item_b = uuid.UUID("bbbbbbbb-bbbb-7bbb-8bbb-bbbbbbbbbbbb")

    keys = cost_object_item_lock_keys(tenant, [item_b, item_a, item_b, str(item_b).upper()])

    assert keys == [f"cost-object:{tenant}:{item_a}", f"cost-object:{tenant}:{item_b}"]
    assert all(key.startswith(f"{COST_OBJECT_LOCK_NAMESPACE}:") for key in keys)
    # Namespace is unique: it cannot collide with the ledger sequence / idempotency / version keys.
    assert all(not key.startswith(("ledger_seq:", "idem:", "cost-version-activate:")) for key in keys)
    for key in keys:
        assert tenant.hex in key.replace("-", "")


def test_item_lock_key_normalizes_uuid_spelling_and_tenant() -> None:
    tenant = uuid.UUID("22222222-2222-7222-8222-222222222222")
    item = uuid.UUID("cccccccc-cccc-7ccc-8ccc-cccccccccccc")

    assert cost_object_item_lock_key(tenant, item) == cost_object_item_lock_key(str(tenant).upper(), str(item).upper())
    assert cost_object_item_lock_keys(str(tenant), [str(item)]) == [f"cost-object:{tenant}:{item}"]


def test_acquire_locks_in_sorted_key_order() -> None:
    tenant = uuid.UUID("33333333-3333-7333-8333-333333333333")
    item_a = uuid.UUID("aaaaaaaa-0000-7000-8000-00000000000a")
    item_b = uuid.UUID("bbbbbbbb-0000-7000-8000-00000000000b")
    item_c = uuid.UUID("cccccccc-0000-7000-8000-00000000000c")
    session = _RecordingSession()

    import asyncio

    acquired = asyncio.run(
        acquire_cost_object_item_locks(session, tenant, [item_c, item_a, item_b, item_a])
    )

    expected = [
        f"cost-object:{tenant}:{item_a}",
        f"cost-object:{tenant}:{item_b}",
        f"cost-object:{tenant}:{item_c}",
    ]
    assert acquired == expected
    assert [params["key"] for _sql, params in session.calls] == expected
    assert [sql for sql, _params in session.calls] == [ADVISORY_XACT_LOCK_SQL] * 3
    assert "pg_advisory_xact_lock" in ADVISORY_XACT_LOCK_SQL
    assert "hashtextextended(:key, 0)" in ADVISORY_XACT_LOCK_SQL


def test_acquire_locks_accepts_generator_and_empty_set() -> None:
    import asyncio

    tenant = uuid.UUID("44444444-4444-7444-8444-444444444444")
    item = uuid.UUID("dddddddd-dddd-7ddd-8ddd-dddddddddddd")
    session = _RecordingSession()

    acquired = asyncio.run(acquire_cost_object_item_locks(session, tenant, (value for value in [item])))

    assert acquired == [f"cost-object:{tenant}:{item}"]
    assert len(session.calls) == 1

    empty_session = _RecordingSession()
    assert asyncio.run(acquire_cost_object_item_locks(empty_session, tenant, [])) == []
    assert empty_session.calls == []
