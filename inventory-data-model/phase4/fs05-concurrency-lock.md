# FS-05 follow-up C — layered cost-object serialization (item-level advisory lock)

**Date:** 2026-12-28 · **Head:** `0043_partition_defaults` (43 revisions; unchanged) · **Migration:** none
**Scope:** review 19 §6.4 additional observation (task-62 / FS-05 follow-up C): no explicit cost-object
serialization on the layered costing write path. Adds a transaction-scoped **item-level** advisory lock
acquired in `LedgerService.post()` before balance-row locks and valuation, covering physical and
value-only postings and first-receipt `item_cost` creation.
**Guardrails:** no commit/push; no production DB; disposable PostgreSQL 17.12
(`inv-fs05-lock-pg`, `127.0.0.1:55503`, removed after runs); `inv-s0-gate` untouched. **No migration,
no contract/OpenAPI change, no head change (`0043_partition_defaults`, 43 revisions), no oracle/baseline/model
change.** No edits to `costing/engine.py`, `costing/repository.py` or `inventory_ledger/costing.py`.

## 1. Observation and what the live path actually did

Review 19 §6.4:

> `engine.py:4` docstring says postings run "under the cost-object advisory lock", but no
> per-cost-object advisory lock exists in the live path (repository only locks cost-version
> activation; `inventory_ledger/service.py:757` locks the balance row `FOR UPDATE`;
> sequence/idempotency locks at `:361`/`:665`). Same-position postings are serialized by the balance
> row; concurrent postings to the same layered cost object through *different* balance rows (e.g.
> different status/ownership/`qty_class`) are not serialized, so layer updates and per-layer
> `max(consumption_seq)+1` could race across transactions.

The **code-level facts are correct**: no `cost-object` lock existed anywhere; the balance row
`FOR UPDATE` (`service.py:768-780`, physical key including status/ownership/qty_class/lot/serial) is
disjoint from the cost-object key (`item + location/group/lot/serial`, ignoring status/ownership/
qty_class); and `engine.py:4` claimed a lock that did not exist under that name.

**However, the live `LedgerService.post()` path already serialized cost-state mutation tenant-wide
before valuation**, through the transaction-scoped ledger-sequence advisory lock:

1. idempotency advisory lock `idem:{tenant}:{key}` (`service.py:666`);
2. reversal / T-08 / source-document validation and fiscal-period resolution (`service.py:675-750`);
3. **[new in this change]** sorted item-level `cost-object:{tenant}:{item}` advisory locks
   (`service.py:752-766`);
4. sorted balance-row `FOR UPDATE` locks on distinct physical positions (`service.py:768-780`);
5. `sequence = await self._next_sequence()` (`service.py:783`), which executes
   `pg_advisory_xact_lock(hashtextextended('ledger_seq:{tenant}', 0))` (`service.py:361-362`) — a
   **transaction-level** lock held until commit/rollback, therefore held through all valuation and
   persistence below;
6. physical valuation `self.costing.value_line(...)` (`service.py:795`) or value-only
   `record_value_document(...)` (`service.py:926`), which read/modify/write `costing.item_cost`,
   `cost_layer`, `cost_layer_consumption` and `cost_ledger_entry`, then ledger/balance/event writes.

So, under the application's default PostgreSQL `READ COMMITTED` isolation, a second `post()` for the
same cost object through a different balance row reached `_next_sequence()`, waited for transaction
A's `ledger_seq` lock, and only then read the cost state (each statement gets a fresh snapshot) and
saw A's committed layers. **We could not reproduce a lost layer update, duplicate `consumption_seq`
or `layer_seq` collision through the live `post()` path before this change.** The gap was a latent
design dependency rather than a currently reachable failure: cost-state correctness depended on an
unrelated tenant-wide sequence lock being transaction-scoped and positioned before valuation, and
the engine docstring's claimed lock did not exist.

Direct evidence (one-off probe, no repo change): with the new item lock temporarily monkeypatched to
a no-op and the FIFO concurrency scenario held open (receipts 10@4 status A + 10@6 status B; A posts
−3 via A; B posts −4 via B), B's ungranted advisory lock in `pg_locks` was:

```text
item_lock_hash   = -114509630414531228        # hashtextextended('cost-object:{tenant}:{item}', 0)
ledger_seq_hash  = 4110779805131901238        # hashtextextended('ledger_seq:{tenant}', 0)
B waiting hashes = [4110779805131901238]      # B waits on ledger_seq, not on an item key
B waits on item lock?   False
B waits on ledger_seq?  True
B wait event = {'state': 'active', 'wait_event_type': 'Lock', 'wait_event': 'advisory'}
```

With the new lock enabled, the committed integration test asserts the opposite: B's waiting hash is
the `cost-object:{tenant}:{item}` hash and **not** the `ledger_seq` hash (see §5).

### Why the change is still made (and what it buys)

* Makes the serialization **explicit at the cost-object domain boundary** instead of relying on the
  ledger-sequence lock's current scope/order; matches the `engine.py` docstring intent.
* Acquires the cost lock **before balance-row locks**, so a posting that will queue behind another
  posting for the same item no longer holds its own balance row while waiting (reducing lock
  footprint/ordering interactions with balance and commitment writers).
* Covers **first-receipt `get_or_create_item_cost` creation** and **group-average cross-location**
  writes under the same explicit lock, independent of the derived cost-object resolution.
* Keeps the existing tenant `ledger_seq` lock, idempotency lock, balance-row ordering and all
  single-session observable behaviour unchanged.

We should not claim a live pre-fix lost-update was fixed: the honest statement is that review 19
identified a missing explicit cost-object lock (and an inaccurate docstring); the live path was
already serialized by `ledger_seq`, and this change adds the explicit, earlier, item-level
cost-object serialization and tests it at the lock-key level.

## 2. Implementation

### Files

* **New `app/modules/costing/locks.py`** — pure SQLAlchemy helper (no costing-table or service imports):
  * `COST_OBJECT_LOCK_NAMESPACE = "cost-object"`;
  * `ADVISORY_XACT_LOCK_SQL = "SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"` (same hashing
    convention as the existing ledger sequence/idempotency locks);
  * `cost_object_item_lock_key(tenant_id, item_id)` → `cost-object:{tenant_uuid}:{item_uuid}`;
  * `cost_object_item_lock_keys(tenant_id, item_ids)` → UUID-normalised, de-duplicated keys sorted by
    string;
  * `acquire_cost_object_item_locks(session, tenant_id, item_ids)` → executes one
    `pg_advisory_xact_lock` per key in sorted order, returns the keys (diagnostics/tests).
* **Modified `app/modules/inventory_ledger/service.py`**
  * module docstring pipeline updated to mention ordered cost-item advisory locks when costing is injected;
  * in `post()`, immediately after fiscal-period resolution and balance-delta computation, **before**
    the balance-row `FOR UPDATE` loop (`service.py:752-766`):

    ```python
    if self.costing is not None:
        from app.modules.costing.locks import acquire_cost_object_item_locks

        await acquire_cost_object_item_locks(
            self.session,
            self.tenant_id,
            (movement["item_id"] for movement in validated["movements"]),
        )
    ```

  * lazy import mirrors the existing optional-costing adapter boundary; the ledger still runs
    without costing (no lock, no cost state);
  * all movements (physical and value-only) contribute their `item_id`; validation already guarantees
    UUIDs. No change to idempotency, reversal, source-document, fiscal, balance-lock, sequence,
    valuation, insert, provenance or event code.
* **New unit tests** `app/tests/unit/costing/test_fs05_cost_locking_units.py` (4 tests).
* **New integration tests** `app/tests/integration/costing/test_fs05_cost_locking.py` (7 tests).
* **This document** `inventory-data-model/phase4/fs05-concurrency-lock.md`.

No edits were made to `costing/engine.py`, `costing/repository.py`, `inventory_ledger/costing.py`,
migrations, contracts, or any lead-owned status/residual/design docs.

### Why item-level granularity (and not the derived cost-object key)

A ledger posting cannot reliably compute the cost-object key before locking without racing creation
or configuration: the key depends on the item's current `costing_method`, the location's active
group membership (group-average canonical object `(item, group)` with `location_id IS NULL`, or a
location-scoped staging object for excluded in-transit), lot/serial grain and the in-transit policy.
The first receipt for an object must also serialise the `get_or_create_item_cost` insert itself.
Acquiring one lock per **item** under the `cost-object:{tenant}:{item}` namespace is a superset of
every cost object the item can touch in that transaction (all locations, group members, lots,
serials, statuses, ownerships, qty classes), so it cannot miss an object through a method or group
membership change, covers group-average member cross-location races, and covers first-receipt
creation. The trade-off is coarser serialization than per-object; see §6.

Key namespace uniqueness: `cost-object:{tenant_uuid}:{item_uuid}` is distinct from
`ledger_seq:{tenant}`, `idem:{tenant}:{key}` and `cost-version-activate:{tenant}`; keys include both
UUIDs so different tenants/items never collide intentionally.

## 3. Lock ordering and deadlock argument

Global acquisition order for any `LedgerService.post()` transaction:

| # | Lock | Where | Scope |
|---|---|---|---|
| 1 | `idem:{tenant}:{key}` advisory xact | `service.py:666` | same idempotency key only |
| 2 | `cost-object:{tenant}:{item}` advisory xact, **sorted** | `locks.py`, called at `service.py:752-766` | all distinct items in the posting's movements |
| 3 | `inventory_balance ... FOR UPDATE`, **sorted by physical position** | `service.py:768-780` (unchanged) | each physical balance row touched |
| 4 | `ledger_seq:{tenant}` advisory xact | `_next_sequence`, `service.py:361-362` via `:783` | tenant-wide |
| 5 | row writes: header/lines/details, costing layers/entries/consumption/`item_cost`, balance/bin/lot upserts, provenance, outbox | `service.py` after valuation | caller transaction |

**Deadlock argument:**

* Every posting acquires all its item locks in sorted key order **before** acquiring any balance-row
  lock; sorted acquisition is independent of movement/line order, so multi-item/multi-line postings
  with overlapping items (in any line order) cannot form an item-lock cycle. Balance-row order is
  unchanged and also sorted.
* No path inside `post()` acquires a balance row before an item lock. The reverse direction cannot
  form a cycle: a transaction holding a balance row does not subsequently wait for an item lock.
  Ledger document/commitment flows (`inventory_ledger/documents.py`) lock their own document/
  commitment/transfer/worksheet rows **before** calling `ledger.post()` and do not acquire item locks
  outside it; `post()` does not lock document/commitment rows. `post_fulfillment` therefore orders
  commitment row → item lock → balance rows consistently with commit/release flows
  (commitment row → balance update, no item lock).
* Cost-version activation acquires `cost-version-activate:{tenant}` (`repository.lock_cost_version_activation`)
  before posting its T-24; `post()` never acquires `cost-version-activate`, so no cycle.
* Multi-post-per-transaction callers: `post_import` runs each import row in its own savepoint and
  calls `post()` per row, so an outer transaction can acquire successive item sets in row order. Two
  concurrent import batches touching overlapping items in opposite row order could deadlock on the
  item locks (PostgreSQL aborts one with a deadlock error). This is the same class of exposure that
  existed for balance-row locks across sequential postings; item-level locking also covers the case
  where the overlapping items sit at different locations. Not changed here (see §6).
* Transaction scope: `pg_advisory_xact_lock` is released on commit or rollback. Rollback to a
  savepoint does **not** release an advisory transaction lock acquired after it (verified directly on
  PostgreSQL 17.12: lock held after `ROLLBACK TO SAVEPOINT`).
* Existing table-lock interactions (e.g. tenant configuration `SHARE/NOWAIT` on mutable valuation
  tables) are orthogonal: this change adds advisory locks only and does not change table-lock
  acquisition.

## 4. Coverage / audit of cost-state writers

Audit (`grep` over `app/modules` excluding tests at head `0043`):

| Writer | Live callers | Covered by item lock? |
|---|---|---|
| `CostingRepository.get_or_create_item_cost` | only `LedgerCostingAdapter._cost_object`, used by `value_line`, `record_value_document`, `assert_line_postable` | **Yes** via `post()`; `assert_line_postable` has no live caller |
| `CostingRepository.persist_value_result` | only `LedgerCostingAdapter.value_line` (`post` physical) and `record_value_document` (`post` value-only) | **Yes** |
| `CostingRepository.persist_reversal` | no live caller (only definition + tests) | n/a currently; bypass if called directly |
| `CostingRepository` `cost_layer` insert/update, `item_cost` update | only inside `persist_value_result` | **Yes** |
| `CostingRepository` `cost_layer_consumption` insert | only inside `persist_value_result` | **Yes** |
| `LedgerCostingAdapter.value_line` | only `LedgerService.post` physical loop (`service.py:795`) | **Yes** |
| `LedgerCostingAdapter.record_value_document` | only `LedgerService.post` value-only branch (`service.py:926`) for T-19/T-24/T-25/T-26/T-27/T-28 | **Yes** |
| `CostingService._revalue_on_standard_activation` T-24 | builds document then `transition_revaluation("post")` → `PostingPort.post` T-24 | **Yes** (through `post()`) |
| `CostingService` revaluation/landed/COGS posting methods | `PostingPort.post_*` value-only | **Yes** |
| `CostingService.process_landed_cost_absorption_variances` | updates `cost_variance` only | no layer/`item_cost` write |
| `CostingService` standard-cost/template/group/CRUD | no `cost_layer`/`item_cost` writes | n/a |
| `LedgerService.reverse` | builds negated movements then calls `post()` | **Yes** |
| `PostingPort` (all typed helpers, manufacturing/counts/procurement/WMS/etc.) | `LedgerService.post()` | **Yes** (T-07/T-08 count/worksheet, T-09 transfers, T-12/T-13, assembly, WIP, consigned, etc.) |

No live path was found that mutates `costing.cost_layer`, `cost_layer_consumption` or `item_cost`
outside `LedgerService.post()`. Reads/reporting (`reporting/views.py`, `costing/service.py` queries,
`counts`, `reporting/summary.py`) are not writers.

**Bypass paths / limitations (honest):**

* Direct new callers of `CostingRepository.persist_value_result`, `persist_reversal`,
  `get_or_create_item_cost` (or the `CostingWriter` alias) would not take the item lock; currently no
  live caller does. Such writers must acquire `acquire_cost_object_item_locks` (or go through
  `LedgerService.post`) before mutating cost state.
* `LedgerService` constructed with `costing=None` takes no item lock and cannot mutate FS-05 cost
  state (unit/ledger-only deployments).
* Concurrent configuration changes (changing `item_inventory.costing_method` or editing group
  membership) are not serialized by this lock; a posting's derived cost object can still reflect
  whichever configuration it reads. Out of scope (configuration change concern).
* Snapshot isolation: the ordering argument assumes the application's default `READ COMMITTED`
  isolation (no `REPEATABLE READ`/`SERIALIZABLE` is configured in `app/`). Under `REPEATABLE READ`,
  an advisory lock orders execution but does not refresh the waiter's snapshot; under `SERIALIZABLE`
  PostgreSQL would abort a conflicting transaction. Not changed here.

## 5. Tests and evidence

### Environment

Disposable container `inv-fs05-lock-pg` (`postgres:17-alpine`, PostgreSQL 17.12) on
`127.0.0.1:55503`; DB `inventory` (`inventory` / `inventory-dev-password`), fresh
`alembic upgrade head` → `0043_partition_defaults`. Integration locking tests use a module-scoped
throwaway DB (`inv_fs05_lock_<hex>`) created on the same server, upgraded to head, and dropped at
module teardown. Container removed after runs. `inv-s0-gate` was never touched.

### Unit tests — `app/tests/unit/costing/test_fs05_cost_locking_units.py` (4 passed)

> Naming note: the task listing named the unit file `test_fs05_cost_locking.py`; both unit and
> integration costing directories lack `__init__.py`, so two same-basename test modules cause pytest
> `import file mismatch` when collected together (including CI's `pytest -q`). The unit file is
> therefore `test_fs05_cost_locking_units.py` (unique basename, matching `test_costing_engine_units.py`);
> the integration file keeps the requested `test_fs05_cost_locking.py`.

1. `test_item_lock_keys_are_namespaced_deduplicated_and_sorted` — key format/namespace, dedup across
   UUID/uppercase-string spelling, sorted order, distinct from `ledger_seq:`/`idem:`/`cost-version-activate:`.
2. `test_item_lock_key_normalizes_uuid_spelling_and_tenant` — UUID normalisation.
3. `test_acquire_locks_in_sorted_key_order` — fake session records execution order; all three distinct
   keys acquired in sorted order with `pg_advisory_xact_lock(hashtextextended(:key, 0))`.
4. `test_acquire_locks_accepts_generator_and_empty_set` — generator (as passed by `post()`) and empty
   item set (no SQL).

### Integration tests — `app/tests/integration/costing/test_fs05_cost_locking.py` (7 passed)

Each concurrency test uses **two separate `AsyncSession`s on separate connections/transactions**
against the same database, plus an observer session reading `pg_locks`/`pg_stat_activity`;
`hashtextextended` hashes are compared with the reconstructed advisory lock key
`(classid::bigint << 32) | objid::bigint`.

1. `test_concurrent_same_item_via_different_status_balance_rows_serialize[FIFO|LIFO]` (2 tests):
   receipts 10@4 (status A) and 10@6 (status B) for the same FIFO/LIFO item, same location (same cost
   object, disjoint balance rows). Transaction A posts −3 via status A and stays open; B posts −4 via
   status B. Asserts:
   * A holds the `cost-object` item lock **and** the `ledger_seq` lock;
   * B is blocked (`wait_event_type=Lock`, `wait_event=advisory`) on the **`cost-object` item hash**,
     and its ungranted hash is **not** `ledger_seq`; B's task is not done;
   * after A commits, B completes and commits;
   * final state: one `item_cost` 13 @ 72 / 58 (FIFO/LIFO), avg `q12(value/13)`; layers FIFO 3@12 +
     10@60 / LIFO 10@40 + 3@18; layer sum == `item_cost`; both outbounds consumed the same layer with
     `consumption_seq` 1 then 2 (qty 3 then 4, values 12/16 or 18/24); two OUT entries −3/−4 at unit
     4 or 6; balance rows status A 7 and status B 6; 4 ledger transactions. This is the lost-update /
     duplicate-sequence guard (a stale read would produce item_cost/layer qty 16 and duplicate seqs).
2. `test_rollback_releases_cost_object_lock_and_reverts_partial_writes`: A posts −2 via status A
   (open); B posts −3 via status B and blocks on the item hash. A **rolls back**; B completes and
   commits. Final state contains only B's posting: 2 receipts + 1 adjustment = 3 ledger transactions;
   item_cost 17 @ 88; layers 7@28 + 10@60; only one consumption row (layer 1, `seq=1`, qty 3); balance
   A stays 10, B becomes 7; no entry/consumption from A. Proves transaction rollback releases the
   advisory lock.
3. `test_value_only_posting_serializes_with_physical_posting`: receipt 10@4; A posts physical −3
   (open); B posts T-24 value-only +10 for the same item and blocks on the item hash. A commits; B
   completes. Serialised order is physical then value-only: item_cost 7 @ 38, avg 5.428571428571;
   single layer 7@38 unit 5.428571428571; consumption row `seq=1` qty 3; entries IN 10/40, OUT
   −3/−12 unit 4, REVALUE 0/+10 with `layer_id NULL`. Had B run before A, the result would be 7@35
   (unit 5), so the assertion proves ordering.
4. `test_concurrent_first_receipts_create_one_cost_object_and_sequential_layers`: no `item_cost`
   row for the FIFO item yet; A posts first receipt 10@4 (open, creates `item_cost`/layer 1); B posts
   first receipt 10@6 and blocks on the item hash. A commits; B completes. Exactly one `item_cost`
   row (20 @ 100), layers 10@40 + 10@60 with `layer_seq` 1 and 2, no consumption rows, both receipts
   present. Covers the first-receipt `get_or_create_item_cost` / `layer_seq` race.
5. `test_multi_item_multi_line_postings_in_opposite_order_do_not_deadlock`: two items A/B, receipts
   10@4 each; two sessions concurrently post T-07 multi-line adjustments in opposite line order
   (`[A−1, B−1]` vs `[B−1, A−1]`), each committing after its own post. Both succeed within the test
   timeout (no deadlock/timeout); each item ends 8 @ 32, one layer 8@32, per-layer `consumption_seq`
   1 and 2, entries IN 10/40 + two OUT −1/−4. (Unit test 3 separately proves sorted key acquisition.)
6. `test_single_session_layered_posting_unchanged`: one committed session posts FIFO receipts 10@4 +
   10@6 and adjustment −15; asserts the unchanged baseline outcome: item_cost 5 @ 30 avg 6; layers
   EXHAUSTED 0/0 + OPEN 5/30; consumption layer 1 `seq=1` qty 10/40 and layer 2 `seq=1` qty 5/30; one
   aggregate OUT entry −15/−70 unit 4.666666666667, `layer_id NULL`; balance 5.

All 7 passed locally: `7 passed in 19.87s` initially; after raising the internal wait/timeout headroom
they were re-run standalone (`7 passed in 10.82s`, temp database dropped) — the targeted 145-passed
combined command above also included this file.

### Baseline / regression suites

All with `TEST_DATABASE_URL=DATABASE_URL=postgresql+asyncpg://inventory:inventory-dev-password@127.0.0.1:55503/inventory`
against fresh head `0043`:

| Suite | Result | Baseline at 0043 (task) |
|---|---|---|
| Our new unit tests (standalone) | **4 passed** | — |
| `app/tests/unit/costing` + `app/tests/unit/inventory_ledger` + `app/tests/integration/costing` | **145 passed in 37.85s** | — |
| `app/tests/integration/inventory_ledger` + `phase4` + `phase3` | **161 passed in 201.27s** | — |
| Full `app/tests/unit` | **1004 passed, 5 skipped in 50.18s** | 989 passed |
| `app/tests/contracts` | **159 passed in 59.89s** | 159 |
| `app/tests/migrations` | **103 passed in 105.43s** | 103 |
| `app/tests/invariants` | **142 passed, 1 skipped in 14.03s** | 138 passed, 1 skipped |
| Full `app/tests/integration` | **688 passed, 1 failed (first run)**; see note below | 653 passed |
| `ruff check app` | **All checks passed** | clean |
| `mypy app` | **Success: no issues in 295 source files** | 294 files |

The unit/invariants/integration totals include concurrent workstream additions already present in the
shared tree (task-61 costing-2: +tests in unit/costing, integration/costing, invariants; phase3/c10
tests). Our change adds exactly **+4 unit tests** and **+7 integration tests** (and +1 source file
`locks.py`, hence 295 mypy files). The first full integration run had **688 passed, 1 failed**:
`platform_config/test_tenant_configuration.py::test_history_blocks_even_zero_or_reversed_balances`
returned the documented `409 CONFIGURATION_BUSY` ("Valuation data is being written" — `SHARE NOWAIT`
table-lock conflict with another xdist worker's costing-table write transaction; the test's retry
wrapper exhausted under concurrent suite load). That file was not touched by this change and the test
**passes in isolation** (`1 passed in 9.18s`); our locking tests run in their own throwaway database,
so they add no shared-database write-lock contention.

**Second full-integration attempt was interrupted by the shared Docker VM running out of disk**
(`asyncpg.exceptions.DiskFullError: could not extend file ... No space left on device` while phase 3
temporary-DB migration fixtures ran; 7 failed / 484 passed / 170 skipped / 31 errors). This was an
environmental capacity failure from concurrent multi-agent suites/temp databases on the Docker VM,
not a product assertion failure: phase3/ledger tests passed in the earlier targeted run, and our own
7 integration tests were re-run standalone after the interruption (`7 passed in 10.82s`) and their
temporary database was dropped. Leftover temp databases on our own container (`inv_p3_gates_*`,
`inv_fs05_lock_*`) were dropped; a clean full-integration re-run is recommended once the Docker VM
has free space (the first run already shows 688/689 passing, with the remaining platform_config
`CONFIGURATION_BUSY` concurrency flake passing in isolation).

### Relevant diagnostics

* Lock A holds/ B waits on: integration test assertions on `pg_locks` (`granted=false` advisory key ==
  `hashtextextended('cost-object:{tenant}:{item}', 0)`, `!= hashtextextended('ledger_seq:{tenant}', 0)`)
  and `pg_stat_activity` (`wait_event_type='Lock'`, `wait_event='advisory'`).
* Lock release on rollback: test 2 (`rollback` → B completes and A's writes absent).
* Lock release on savepoint rollback is **not** relied on anywhere; `post_import` savepoints keep
  transaction-level locks until outer commit/rollback (documented residual §6).

## 6. Residual / limitations

1. **Coarser item-level serialization:** all cost postings for one item (across locations, groups,
   lots, serials, statuses, ownership, qty class) serialize on one key. Justified in §2 because the
   derived cost-object key cannot be resolved safely before locking (method/group/lot/serial/
   in-transit policy + first-receipt creation). In the current tree the tenant-wide `ledger_seq` lock
   already serializes all postings, so no additional throughput reduction is observable today; if
   `ledger_seq` is ever narrowed/per-item, same-item postings across disjoint cost objects will
   serialize at this item lock.
2. **Direct repository bypass:** `CostingRepository.persist_value_result` / `persist_reversal` /
   `get_or_create_item_cost` (and `CostingWriter` alias) have no live callers outside
   `LedgerService.post()`/adapter; any future direct caller must acquire the item lock helper first.
   `persist_reversal` remains unused (pre-existing).
3. **Multi-post outer transactions:** `post_import` calls `post()` once per row in savepoints; two
   concurrent imports touching overlapping items in opposite row order can deadlock on item locks
   (one aborted by PostgreSQL), analogous to the pre-existing balance-row ordering exposure. Not
   changed; `post_import` remains per-row. Advisory xact locks are not released by savepoint rollback.
4. **Configuration concurrency:** item `costing_method` changes and group membership edits are not
   serialized with postings; the lock covers posting-vs-posting races only.
5. **Isolation level:** correctness of wait-then-read assumes default `READ COMMITTED` (the app's
   configuration; no explicit isolation override exists). Under `REPEATABLE READ`, waiting on the
   advisory lock does not refresh the transaction snapshot; under `SERIALIZABLE`, PostgreSQL aborts
   conflicts. Not changed here.
6. **Review 19 wording:** the live path already blocked concurrent same-tenant postings on
   `ledger_seq`; this change does not claim a reproducible pre-fix corruption through `post()`. It
   closes the explicit-lock/documentation gap and makes the serialization independent of the
   ledger-sequence lock's current transaction scope/placement. If the lead wants the residual wording
   to say "closed (explicit lock added; ledger_seq already serialized live postings)" rather than
   "fixed lost update", use the wording below.

### Recommended wording for lead-owned docs / engine docstring

* **`costing/engine.py:4` docstring** (not edited here; owned by task-61/lead): replace/qualify
  "posting transaction under the cost-object advisory lock" with e.g.:

  > Every posting transaction serializes layered cost-object mutations under a transaction-scoped
  > **item-level** advisory lock `cost-object:{tenant}:{item}` (acquired in
  > `LedgerService.post()` before balance-row locks and valuation via `app/modules/costing/locks.py`),
  > in addition to the tenant ledger-sequence lock.

  Minimal alternative: keep the phrase and append "(item-level key `cost-object:{tenant}:{item}`;
  see `app/modules/costing/locks.py`)".

* **`inventory-data-model/phase4/fs05-multilayer-fix.md` §9.4 item 4:** change "owner = costing
  workstream; not fixed here" to "addressed by task-62 / `fs05-concurrency-lock.md`: item-level
  transaction-scoped advisory lock acquired before balance locks; note the live path was already
  serialized by the transaction-scoped `ledger_seq` lock, so this makes serialization explicit and
  earlier; tests cover FIFO/LIFO cross-status concurrency, rollback, value-only, first-receipt and
  multi-item ordering."

* **`PHASE4-STATUS.md` / `RESIDUAL-REGISTER.md` / `RELEASE-READINESS.md`:** remove the "pre-existing
  concurrency serialization confirmation" item from FS-05 release residuals (or mark closed by
  task-62) and reference this doc + the 7 integration / 4 unit tests; no migration or contract
  change. Keep the wider residuals (M1 5e-12 rounding, M2 C-10 negative-position caveat, worksheet
  LIFO/FIFO averaging, NetSuite parity) unchanged.

* **Review 19 §6.4 response:** "Addressed (task-62): `app/modules/costing/locks.py` acquires a sorted
  item-level transaction-scoped advisory lock `cost-object:{tenant}:{item}` in `LedgerService.post()`
  before balance-row locks and valuation, covering physical and value-only postings and first-receipt
  creation. Note the live `post()` path already held the transaction-scoped `ledger_seq` advisory
  lock before valuation, so the review's lost-update race was not reproducible through `post()`; the
  new lock makes cost-object serialization explicit, earlier (before balance rows) and independent
  of the ledger-sequence lock. Evidence: `fs05-concurrency-lock.md` §1/§5."

## 7. Files changed and hygiene

* **New:** `app/modules/costing/locks.py`
* **Modified:** `app/modules/inventory_ledger/service.py` (docstring + item-lock call in `post()`)
* **New:** `app/tests/unit/costing/test_fs05_cost_locking_units.py`
* **New:** `app/tests/integration/costing/test_fs05_cost_locking.py`
* **New:** `inventory-data-model/phase4/fs05-concurrency-lock.md`

No migration, contract, OpenAPI, head, oracle, baseline or model changes. No commit/push; no
production DB. Own container `inv-fs05-lock-pg` removed after runs; temp databases dropped by the
module fixture; `inv-s0-gate` untouched. The unit test filename differs from the task listing only
to avoid pytest's top-level module basename collision (see §5); all other listed paths match.

---

## 7. Independent review 20 outcome (2026-12-28)

[Review 20](../verification/20-fs05-postclosure-fixes-review.md): **0 BLOCKER / 0 MAJOR / 0 MINOR (M1–M2 raised and closed) — ALL FOUR FOLLOW-UPS CLOSED.** Reviewer own probe independently confirmed the honest claim: with the explicit item lock enabled, concurrent postings wait on the `cost-object:{tenant}:{item}` advisory hash; with it monkeypatched to a no-op, the second posting waits on the `ledger_seq` hash instead and the final layer state is identical — i.e. live pre-fix `post()` was already serialized tenant-wide by the transaction-scoped `ledger_seq` lock; the new lock makes cost-object serialization explicit, earlier (before balance-row locks), independent of `ledger_seq` placement, and makes `engine.py`'s docstring intent true. Rollback release, value-only T-24 serialization, concurrent first receipts (one `item_cost`), opposite-order multi-item no deadlock, and baseline behavior verified. Reviewer nuance: brand-new tenant/period concurrent first postings block on the `platform.fiscal_period` unique insert before item locks; no lost update. Lead updated `app/modules/costing/engine.py` docstring to item-level/superset wording and ARCHITECTURE §2.4.4/§3.1/FS-05 lock wording; limitations remain as documented in §3.
