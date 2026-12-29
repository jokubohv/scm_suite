# Phase 3B — serial projections (M-18 / C-08), task-35

> **Post-0040 note:** this workstream handoff was written before the task-38/task-40 closure (head 0039 or earlier). Authoritative state: [OPEN-DECISIONS.md](OPEN-DECISIONS.md) and [PHASE3-EXIT.md](PHASE3-EXIT.md) at head `0040_phase3_closure` — W1 field retirements/derivations, C-05/C-06/C-10/C-20 gate changes (incl. review-14 B1 key-level C-06 policy), and posted immutability. Historical statements here (e.g. 'report-only', 'unowned', '22/22 real-writer' from ad-hoc smokes) are superseded.

**Status:** implemented + tested on a disposable Postgres 17; no commit, no production DB.
**Date:** 2026-12-24 · **Base:** `main` @ `8058075` + uncommitted Phase 0/1/2/3 tree.
**Head:** **`0039_serial_projection_writers`** (revises `0038_import_batch_links`; 39 revisions;
29 chars) — **the only schema-adjacent change is replacing three trigger functions**; no table,
column, FK, check, unique or index changes.
**Oracle at 0039:** `ORACLE MATCH` — 288 tables / 868 FKs / 830 unique-PK / 563 checks / 1265
indexes / 48 costing partitions / 3 default partitions; baseline targets unchanged
(87 core tables / 57 partitions / 43 migration-only FKs / 260 metadata / 303 installed).
Authority: GAP Rev 2 **M-18 / C-08**, DECISIONS **D-02** (in-transit holder), review 11 BLOCKER-1
("Serial projections have no writer").

The 0013 migration installed DB triggers (`traceability.sync_serial_from_ledger`,
`sync_serial_from_commitment`, `release_serial_from_commitment`) bound to
`inventory_transaction_detail` INSERT and `inventory_commitment_allocation` INSERT / `released_at`
UPDATE. They were the only writers of `serial_number` / `serial_number_history` (history is
append-only; the projection UPDATE is guarded by `traceability.projection_write`). M-18 is
therefore fixed **in the trigger functions** via migration 0039 — Python cannot interpose on the
trigger without duplicating/contradicting it.

---

## 1. Migration `0039_serial_projection_writers`

* `CREATE OR REPLACE FUNCTION` for the three trigger functions (same names/OIDs → the 0013
  triggers stay bound); also re-creates the three triggers idempotently (`DROP TRIGGER IF EXISTS`
  + `CREATE TRIGGER`, repairing a manually dropped trigger). Guarded/idempotent upgrade.
* **Downgrade** restores the exact 0013 function bodies (same constants embedded as
  `OLD_*`), so 0038 shape has the old semantics again. Tested downgrade → re-upgrade.
* `TN001` (serial detail qty = ±1), `TN003` (numbered-detail requirement / serial identity
  required) and `TN004` (expired lot) guards are unchanged (same code path).
* **No enum change**: `SERIAL_EVENTS` / `SERIAL_STATES` / `ck_history_event` / `ck_serial_state`
  are unchanged, so `traceability_numbered` metadata, contract.json and the oracle catalog are
  unchanged; the baseline `real_head` prefix was bumped to `0039_` by p3-counts.
* Head artefacts updated: `design/DATA-MODEL.md` M23 + serial rows notes;
  `design/feature-sets.json` + `design/parallel-plan.json` (`migrations=39`);
  `tools/phase2_oracle.py` `EXPECTED_HEAD`; regenerated
  `inventory-data-model/phase2/expected-head-catalog.json` (head 0039, counts identical);
  `app/migrations/__init__.py`; head-set tests (`test_0001_0002_0003`, `test_platform_schema_live`,
  `test_0035` FINAL_HEAD, `test_0036`/`test_0037`/`test_0038` chain positions,
  `test_phase2_exit_gates` HEAD + 0039 trigger assertions; `test_0038` now upgrades to its own
  revision explicitly; new `app/tests/migrations/test_0039_serial_projection_writers.py`).

---

## 2. M-18 — what the 0039 writers do

Inputs available to `sync_serial_from_ledger` (AFTER INSERT on `inventory_transaction_detail`):
the detail (`qty_base`, `bin_id`, `serial_id`, `inventory_status_id`, `ownership`) and its line
(`location_id`, `movement_type`, `qty_class`, `inventory_status_id`, `ownership`, `item_id`,
`transaction_date`). `identity` = current `serial_number` row (locked `FOR UPDATE`).

### 2.1 Event, state, position (per detail)

| Situation (movement_type / qty_class / qty sign) | history `event` | new `state` | `current_location_id` | `current_bin_id` | `to_status_id` |
|---|---|---|---|---|---|
| `RECEIPT` (+1; incl. `CONSIGNED_RECEIPT`, `ASSEMBLY_BUILD`, `WIP_COMPLETION`) | `RECEIVED` | `AVAILABLE` | line location | `detail.bin_id` | detail status |
| `RETURN` +1 (T-13), `REVERSAL` +1 (reversal of a fulfillment) | `RETURNED` | `AVAILABLE` | line location | detail bin | detail status |
| `ADJUSTMENT`/`WORKSHEET`/`COUNT_VARIANCE` +1 | `ADJUSTED` | `AVAILABLE` | line location | detail bin | detail status |
| `FULFILLMENT` / `KIT_FULFILLMENT` −1 (T-12 etc.) | `FULFILLED` | `FULFILLED` | **NULL** | **NULL** | **NULL** |
| any other −1 (negative adjustment/count variance, `VENDOR_RETURN`, `REVERSAL` −1 = receipt reversal, transfer source leg, WIP issue, …) | contract map (`ADJUSTED`/`MOVED`/`RETURNED`/…) | **`SCRAPPED`** | **NULL** | **NULL** | **NULL** |
| `qty_class = 'IN_TRANSIT'`, qty +1 (T-10 in-transit leg) | `MOVED` (`TO_FULFILLMENT`) | **`IN_TRANSIT`** | line location = **D-02 holder** | **NULL** | detail status |
| `qty_class = 'IN_TRANSIT'`, qty −1 (T-11 transit-out leg) | `MOVED` (`TO_RECEIPT`) | `IN_TRANSIT` | holder | NULL | detail status |
| `TO_FULFILLMENT` qty −1, `qty_class = 'ON_HAND'` (T-10 source leg) | `MOVED` | `IN_TRANSIT` | source (line location) | **NULL** | detail status |
| `TO_RECEIPT` qty +1, `qty_class = 'ON_HAND'` (T-11 destination leg) | `MOVED` | `AVAILABLE` | destination (line location) | `detail.bin_id` = `bin_to` | detail status |
| two-movement transfers (T-09 source −1 / dest +1; T-29 bin; T-30 status) | `MOVED` | source leg `SCRAPPED`→destination leg `AVAILABLE` | final = positive leg | final = positive detail bin | final = detail status |

Event names follow the contract's movement→event map
(`app/contracts/traceability_numbered/contract.py::_SERIAL_EVENT_BY_MOVEMENT`): `RECEIPT→RECEIVED`,
`RETURN/REVERSAL→RETURNED`, `ADJUSTMENT/WORKSHEET/COUNT_VARIANCE→ADJUSTED`,
`FULFILLMENT/KIT_FULFILLMENT→FULFILLED`, `TO_FULFILLMENT/TO_RECEIPT/TRANSFER/BIN_TRANSFER/STATUS_CHANGE→MOVED`,
unknown→`MOVED`; the first receipt from an `UNKNOWN` serial is `RECEIVED` (as before). No new
event/state values were added (so `ck_history_event`/contract enum stay valid).

* **D-02 holder/ownership**: the `IN_TRANSIT` line's `location_id` is the holder set by
  `LedgerDocuments._transit_holder` — **source for DAP**, **destination for EXW**. The trigger uses
  the line location (never fabricates): after T-10 the serial is `IN_TRANSIT` at the holder with
  `current_bin_id = NULL` (no bin while in transit); after T-11 it is `AVAILABLE` at destination +
  `bin_to`. `ownership` is the detail/line ownership (both legs are `OWNED`; D-02's holder is the
  location dimension, not the `OWNED/CONSIGNED` enum; consigned ownership changes are handled by
  the same generic positive/negative detail path).
* **bins**: `current_bin_id` is written from the detail's `bin_id` on placement; `to_bin_id` is
  written on every positioning history row; `from_bin_id` = the previous `current_bin_id`.
  In-transit and removal positions have NULL bin; the bin is cleared on movement (never carried
  over stale). For unbinned stock `current_bin_id` is NULL (bins are not mandatory; no
  `bin_required_on_txn`).
* **removal**: negative non-fulfillment movements and FULFILLED clear location/bin/status;
  non-fulfillment removals are `SCRAPPED` (the repo's only removal state; `SERIAL_STATES` has no
  REMOVED and no ledger movement emits an explicit `SCRAPPED` event). A positioning history row
  with `to_location_id IS NULL` therefore means "no current position".
* **allocation events**: `COMMITTED`/`RELEASED` are **non-positioning** (`to_*` = `from_*` =
  current position, ownership unchanged, `current_bin_id` untouched). `sync_serial_from_commitment`
  keeps `state='COMMITTED'` on allocation INSERT (serial allocation qty must be 1).
  `release_serial_from_commitment` now writes `RELEASED` + sets `AVAILABLE` **only when** the
  serial was `COMMITTED` and no other active allocation remains; a serial already `FULFILLED` /
  `IN_TRANSIT` / `SCRAPPED` keeps its state and gets **no** spurious `RELEASED` event (the old
  trigger always inserted RELEASED after the state guard failed — observed after T-12
  fulfillment; fixed). Reallocate = release + new allocation ⇒ `RELEASED` then `COMMITTED` events.

### 2.2 Not changed / out of scope

`serial_number.customer_ref`, `specific_cost` are not written (not part of M-18). The `RETURNED`
state remains declared-only (a return event lands `AVAILABLE`, as before). Ownership/status/bin
moves are driven by the ledger detail shape; there is no separate serial API mutation (MD-TRACE-08
guard unchanged). `serial_number.last_transaction_id` = the posting transaction of the latest
positioning detail. `occurred_at = clock_timestamp()` (same as before); ordering for "latest" is
`occurred_at DESC, id DESC` (each ledger detail is a separate statement → distinct timestamps).

---

## 3. C-08 gate — helper, rules, wiring

**Helper (new, in scope):** `app/modules/traceability_numbered/serial_c08.py`
* `C08_SQL` — one read-only SELECT (CTEs `scoped`, `positioning`, `balances`, `allocations`); the
  only bind is an optional tenant uuid (`:tenant`, cast to uuid; NULL = all tenants).
* `expected_serial_state(positioning_event, to_location_id, *, active_allocations=0, has_intransit=False)`
  — pure state derivation (unit-tested in `app/tests/unit/traceability_numbered/test_serial_c08_rules.py`).
* `await c08_serial_projection(session, tenant_id=None, sample_limit=50)` — returns
  `{check:"C-08", tenant_id, scope_count, violations, ok, components{...}, findings[...]}`.
  Works on a SQLAlchemy `AsyncSession`; the runner's read-only transaction guarantee is the
  caller's (the helper only SELECTs).

**Scope:** serials referenced by `serial_number_history` **or** `state <> 'UNKNOWN'`
(freshly registered UNKNOWN serials with no history/balance are out of scope).
**Expected projection** (latest **positioning** history event = latest event with
`event NOT IN ('COMMITTED','RELEASED')`, order `occurred_at DESC, id DESC`):
* `current_location_id` = event `to_location_id`; `current_bin_id` = `to_bin_id`;
  `current_status_id` = `to_status_id`; `ownership` = event `ownership`.
  (Bins are now written, so `bin_mismatch` is **part of** the gate — no longer excluded.)
* expected state (precedence): `FULFILLED` if event `FULFILLED`; `SCRAPPED` if event `SCRAPPED`
  **or** `to_location_id IS NULL` (removal positioning); else `COMMITTED` if an active serial
  allocation exists (`inventory_commitment_allocation.serial_id = s.id AND released_at IS NULL`);
  else `IN_TRANSIT` if an `IN_TRANSIT` balance row with `qty_on_hand > 0` exists; else `AVAILABLE`.
  (Allocation takes precedence over AVAILABLE/IN_TRANSIT; terminal/removal positioning wins over
  a stale allocation, reported separately. IN_TRANSIT uses the D-02 quantity fact because
  `SERIAL_EVENTS` has no IN_TRANSIT event; `COMMITTED`/`RELEASED` events are never positioning.)
* per-serial quantity: `SUM(inventory_balance.qty_on_hand)` over **all** balance rows for the
  serial (ON_HAND + IN_TRANSIT, i.e. both `qty_class`s; serial dimension) must be `<= 1` and
  `>= 0`; in-stock expected states (AVAILABLE/COMMITTED/IN_TRANSIT) require sum 1, terminal
  states (FULFILLED/SCRAPPED) require 0.
* components (each count is a violation; gate fails if `violations > 0`):
  `missing_positioning_history`, `serial_qty_over_one`, `serial_qty_negative`,
  `serial_qty_vs_state`, `state_mismatch`, `location_mismatch`, `bin_mismatch`, `status_mismatch`,
  `ownership_mismatch`, `allocation_active_on_terminal_state`,
  `committed_without_active_allocation`.
  In-scope serials with no positioning event are reported (`missing_positioning_history`).

**Wiring for `tools/phase3_checks.py` (p3-gates, task-36; not edited here):**
1. Add a `CheckSpec("C-08", "Serial projection", "gate", <rule text above>, "GAP §2 C-08 / M-18 / D-02")`
   and remove C-08 from `NOT_EVALUATED`.
2. Either:
   * **asyncpg (preferred, matches the runner):** copy `C08_SQL` and replace the two
     `CAST(:tenant AS uuid)` with `CAST($1 AS uuid)` (pass the runner's optional tenant uuid,
     or `None`); run it on the existing read-only asyncpg connection; then for each row apply the
     `expected_serial_state` precedence and count the components above (the helper's `_classify`
     is the reference); return summary + sample findings.
   * or open a short-lived read-only SQLAlchemy `AsyncSession` from the same DSN and call
     `await c08_serial_projection(session, tenant_id=tenant)` (the helper is read-only).
3. Gate = `violations > 0`; report-only metrics optional (`scope_count`).
The helper's returned `findings` already includes `issues`, `state`, `expected_state`,
`positioning_event`, `serial_qty`, `active_allocations`, current vs `to_*` fields for samples.
p3-gates was sent this rule before implementation and agreed (removal→SCRAPPED; IN_TRANSIT from
the balance fact; active allocation precedence; COMMITTED/RELEASED non-positioning; release must
not clobber FULFILLED/IN_TRANSIT).

---

## 4. Files

**New**
* `app/migrations/versions/0039_serial_projection_writers.py` (new/old trigger bodies; upgrade/downgrade)
* `app/modules/traceability_numbered/serial_c08.py` (C-08 helper + `C08_SQL` + expected-state rule)
* `app/tests/migrations/test_0039_serial_projection_writers.py` (static 2 + fresh-head trigger
  behaviour + dirty 0038→0039→0038→0039 = 4 tests)
* `app/tests/integration/inventory_ledger/test_serial_projection_writers.py` (6 tests: receipt/
  fulfillment/return; negative+positive adjustment, bin transfer, status change; TO DAP;
  TO EXW; allocation commit/release/reallocate/fulfill; C-08 negative fixture)
* `app/tests/unit/traceability_numbered/test_serial_c08_rules.py` (expected-state rule)
* `inventory-data-model/phase3/serial.md` (this report)

**Modified (head/design/tests)**
* `app/migrations/__init__.py`, `design/DATA-MODEL.md` (M23 + serial rows), `design/feature-sets.json`,
  `design/parallel-plan.json`, `tools/phase2_oracle.py`,
  `inventory-data-model/phase2/expected-head-catalog.json`,
  `app/tests/migrations/test_0001_0002_0003.py`, `test_0035_fields_fks_identity.py`,
  `test_0036_default_partitions.py`, `test_0037_transfer_stage_links.py`,
  `test_0038_import_batch_links.py` (chain + explicit 0038 target in its fresh/dirty tests),
  `test_phase2_exit_gates.py`, `app/tests/integration/platform_data/test_platform_schema_live.py`.
* No changes to `tools/inventory_baseline.py`, `inventory-data-model/inventory-data-model.json`,
  `app/tests/unit/tools/**` (p3-counts), `tools/phase3_checks.py` or `phase3/gates.md` (p3-gates).

---

## 5. Tests / evidence (disposable Postgres 17, `p3-ledger-pg` :55451, removed after)

| Command (`TEST_DB_PROFILE=url TEST_DATABASE_URL=postgresql+asyncpg://inventory:inventory@localhost:55451/inventory_test`, `-o addopts=''`) | Result |
|---|---|
| `pytest app/tests/integration/inventory_ledger/test_serial_projection_writers.py -q` | **6 passed** |
| `pytest app/tests/unit/traceability_numbered/test_serial_c08_rules.py -q` | **1 passed** |
| `pytest app/tests/migrations/test_0039_serial_projection_writers.py -q` | **4 passed** |
| `pytest app/tests/migrations -q` | **89 passed** (0039 4, 0038 5, 0037 4, 0036 3, 0035 21, 0034 24, 0033 23, exit gates 2, chain 3) |
| `pytest app/tests/unit app/tests/integration/inventory_ledger app/tests/invariants app/tests/concurrency app/tests/integration/traceability app/tests/integration/costing -q` | **1156 passed, 6 skipped** |
| `pytest app/tests/integration -q` (final full run, all 0039 changes) | **540 passed, 7 failed, 4 skipped** — the 7 are the same pre-existing unrelated failures (platform_admin, platform_artifacts, platform_boundary ×4, reporting; outbox-partition & 400-vs-422 class), none touch ledger/traceability/serial |
| `python tools/phase2_oracle.py --check …expected-head-catalog.json` on fresh 0039 | **ORACLE MATCH** 288/868/830/563/1265, partitions 57 |
| `python -m app.migrations.chain_guard --json` | ok=true, 39 revisions, head `0039_serial_projection_writers` |
| `python tools/feature_sets.py validate` / `python tools/check_parallel_plan.py` | OK, migrations=39 |
| `ruff check` on changed/new files | all checks passed |
| p3-counts baseline `--strict` at 0039 (their run) | passes, counts 87/57/43/260/303, probes 38 ok / 0 flagged |

Coverage in the new integration tests: receipt writes `AVAILABLE` + location/bin/status/ownership/
`last_transaction_id` + `RECEIVED` history with `to_bin`/`from_bin`; T-12 fulfillment clears
position+bin and writes `FULFILLED`; T-13 return re-positions at a different bin (`RETURNED`);
negative adjustment → `SCRAPPED` with `to_*` NULL and `from_bin` preserved, positive adjustment
re-adds at a bin (`ADJUSTED`); T-29 bin transfer and T-30 status change final position from the
positive detail; TO DAP `IN_TRANSIT` at source (bin NULL) then `AVAILABLE` at destination +
`bin_to`; TO EXW `IN_TRANSIT` at destination (bin NULL) then destination receive; commitment
approve → `COMMITTED` (non-positioning `to_*` = current), release → `AVAILABLE` + `RELEASED`,
re-commit, reallocate → `RELEASED`+`COMMITTED`, fulfillment → `FULFILLED` with no `RELEASED`
event after it; C-08 positive gate at every stage and negative fixtures for bin drift, state
drift, location drift, duplicate serial balance (SUM=2), and an in-scope serial with no
positioning history (each producing the expected component counts; clean-up returns `ok`).

---

## 6. Residuals / notes for lead

1. **Legacy / full-copy rows are not rewritten.** The 0013 trigger's historical rows keep their
   old semantics: no `current_bin_id`/history bins, no `IN_TRANSIT` state (old T-10 legs landed
   `AVAILABLE`/`RETURNED`), and `to_location_id` filled for fulfilled rows. C-08 compares the
   projection with the *history* — old history is self-consistent with old projections, so a
   full-copy may pass much of C-08 while its serial history still lacks bins/IN_TRANSIT and its
   *in-transit* serials look `AVAILABLE` at the holder. A full-copy rebuild/repair that replays
   the serial history under 0039 semantics is Phase 3 repair/rebuild scope (still open); do not
   present a full-copy C-08 pass as M-18 parity.
2. **No new event/state enum**: `SERIAL_EVENTS` has no `IN_TRANSIT` event, so C-08 derives
   `IN_TRANSIT` from the IN_TRANSIT balance row (D-02 quantity fact) while the positioning event
   is `MOVED` to the holder. Removal-only positioning (negative adjustment/count variance, vendor
   return, receipt reversal, transfer source leg) is `SCRAPPED` with `to_location_id/to_bin_id/
   to_status_id = NULL`; `ADJUSTED` remains the event name for adjustments (contract map). The
   contract's `SERIAL_TRANSITIONS` map is descriptive (trigger does not enforce transitions; a
   removal of a `COMMITTED` serial is an edge that would produce `SCRAPPED` from `COMMITTED`).
3. **`serial_number.customer_ref` / `specific_cost`** still have no writer (not M-18); the
   `RETURNED` state remains declared-only (return event → `AVAILABLE`). Pre-registered
   `AVAILABLE` serials with no history are in C-08 scope and flagged
   `missing_positioning_history` (register as `UNKNOWN`; repair for old fixtures).
4. **C-08 wiring — done by p3-gates (task-36)**: `tools/phase3_checks.py` now loads
   `app/modules/traceability_numbered/serial_c08.py::C08_SQL` (with `:tenant`→`$1`) and` _classify`
   on its asyncpg read-only connection (no duplicated rules, no edits to my files); C-08 is a gated
   check (22/22 gates PASS on clean/WIP/real-ledger smokes; inconsistent bin / COMMITTED-without-
   allocation fixtures fail as expected). No edit to `tools/phase3_checks.py` by me.
5. **Baseline/model**: no baseline tool/model change from me; p3-counts bumps `real_head`/
   `current_head` to 0039 (counts unchanged; 0039 only changes trigger bodies). Oracle snapshot
   refrozen at head 0039 (catalog contents identical to 0038).
6. **Bins are optional**: unbinned serial stock has `current_bin_id` NULL and `to_bin_id` NULL
   (consistent); there is no `bin_required_on_txn` guard. `WIP_ISSUE`/assembly serial handling
   uses the generic removal/placement path (no WIP-specific serial state; manufacturing serial
   WIP is a residual, not claimed here). `customer_ref`/ownership consignment specifics are not
   separately modelled by the ledger trigger beyond the detail's `ownership`.
7. No commit, no production DB; `inv-s0-gate` untouched; disposable container removed.
