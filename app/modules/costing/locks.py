"""Transaction-scoped serialization for FS-05 cost-object mutations.

Review 19 observed that the costing engine docstring refers to a "cost-object advisory lock" while
the live posting path only locked ``inventory_balance`` rows ``FOR UPDATE``. Two postings that reach
the same layered cost object through *different* balance rows (e.g. different inventory status,
ownership or qty class at the same location, or two locations in one group-average group) do not
contend on a balance row. Anything that reads-modifies-writes ``costing.cost_layer`` /
``cost_layer_consumption`` / ``item_cost`` (and the first-receipt ``get_or_create_item_cost`` insert)
must therefore be serialized by a transaction-scoped advisory lock acquired *before* balance-row
locks and valuation.

Lock granularity: **one lock per item** (``cost-object:{tenant_id}:{item_id}``).
A posting cannot reliably know its cost-object key before valuation: the key depends on the item's
current costing method, the location's active costing-group membership, lot/serial grain and the
in-transit policy, and first-receipt creation races ``get_or_create_item_cost`` itself. Locking the
item is a superset of every cost object the item can touch in the transaction (all locations, group
members, lots, serials, statuses, ownerships and qty classes), so it cannot miss an object through a
method/group-membership change and also covers group-average cross-location writes. This is coarser
than per-cost-object locking, but it stays tenant/item-scoped, is simple to audit, and acquires one
deterministic key per item.

Ordering: keys are de-duplicated and acquired in sorted key order, and the caller must invoke this
*before* any ``inventory_balance`` row lock. Multi-item/multi-line postings therefore lock items in
the same order regardless of movement order, matching the sorted balance-row order in
``LedgerService.post``. Locks are PostgreSQL transaction-level advisory locks: released on commit or
rollback of the transaction, never at statement end and *not* released by rollback to a savepoint.

Coverage in the live tree: all cost-layer/item_cost writers are reached through
``LedgerService.post`` — physical valuation via ``costing.value_line`` and value-only documents via
``costing.record_value_document`` (T-19/T-24/T-25/T-26/T-27/T-28). No live path calls
``CostingRepository.persist_value_result`` / ``get_or_create_item_cost`` / ``persist_reversal``
directly (``persist_reversal`` has no live caller). Direct repository/contract writers added in the
future must acquire these locks themselves before mutating cost state.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

#: Namespace for item-level cost-object advisory locks (deliberately distinct from
#: ``ledger_seq:`` / ``idem:`` / ``cost-version-activate:`` keys).
COST_OBJECT_LOCK_NAMESPACE = "cost-object"

#: SQL used for every cost-object lock acquisition (same hashing convention as the ledger locks).
ADVISORY_XACT_LOCK_SQL = "SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"


def cost_object_item_lock_key(tenant_id: uuid.UUID | str, item_id: uuid.UUID | str) -> str:
    """Return the single item-level cost-object lock key for ``(tenant, item)``."""
    tenant = uuid.UUID(str(tenant_id))
    item = uuid.UUID(str(item_id))
    return f"{COST_OBJECT_LOCK_NAMESPACE}:{tenant}:{item}"


def cost_object_item_lock_keys(
    tenant_id: uuid.UUID | str, item_ids: Iterable[uuid.UUID | str]
) -> list[str]:
    """Return de-duplicated cost-object lock keys in deterministic sorted order.

    UUIDs are normalised so the same item always hashes to the same lock key regardless of input
    spelling (``UUID`` vs upper/lower-case string). Sorting the normalised strings makes the
    acquisition order independent of movement/line order.
    """
    tenant = uuid.UUID(str(tenant_id))
    items = {uuid.UUID(str(item_id)) for item_id in item_ids}
    return [f"{COST_OBJECT_LOCK_NAMESPACE}:{tenant}:{item}" for item in sorted(items, key=str)]


async def acquire_cost_object_item_locks(
    session: AsyncSession,
    tenant_id: uuid.UUID | str,
    item_ids: Iterable[uuid.UUID | str],
) -> list[str]:
    """Acquire transaction-scoped advisory locks for all items, in sorted key order.

    Must run inside the posting transaction before balance-row ``FOR UPDATE`` locks and before any
    cost-state read/valuation. Returns the keys acquired (useful for diagnostics/tests).
    PostgreSQL releases transaction-level advisory locks at commit or rollback.
    """
    keys = cost_object_item_lock_keys(tenant_id, item_ids)
    for key in keys:
        await session.execute(text(ADVISORY_XACT_LOCK_SQL), {"key": key})
    return keys


__all__ = [
    "ADVISORY_XACT_LOCK_SQL",
    "COST_OBJECT_LOCK_NAMESPACE",
    "acquire_cost_object_item_locks",
    "cost_object_item_lock_key",
    "cost_object_item_lock_keys",
]
