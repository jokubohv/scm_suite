# Phase 3 — transfer orders + commitments/allocations (task-23 / `p3-ledger`)

> **Post-0040 note:** this workstream handoff was written before the task-38/task-40 closure (head 0039 or earlier). Authoritative state: [OPEN-DECISIONS.md](OPEN-DECISIONS.md) and [PHASE3-EXIT.md](PHASE3-EXIT.md) at head `0040_phase3_closure` — W1 field retirements/derivations, C-05/C-06/C-10/C-20 gate changes (incl. review-14 B1 key-level C-06 policy), and posted immutability. Historical statements here (e.g. 'report-only', 'unowned', '22/22 real-writer' from ad-hoc smokes) are superseded.

**Status:** implemented + tested on a disposable Postgres 17; no commit, no production DB.
**Date:** 2026-12-24 · **Base:** `main` @ `8058075` + uncommitted Phase 0/1/2/3 tree
**Authority:** [`DECISIONS.md`](DECISIONS.md) (D-02, D-03, D-04, D-09, D-08, M-14/M-16/G-14/M-10), GAP Rev 2
(§2 C-06/C-07/C-09/C-18, Phase 3 transfers/commitments rows) and NetSuite SCM (`section_N2308766`,
`section_4813066512`, `section_N2281482`).

Head is now **`0037_transfer_stage_links`** (37 revisions, ≤32 chars). Migration 0037 is additive +
guarded; no row is deleted/updated except derived projection back-fill and the incoterm canonicalisation
described below.

---

## 1. Decisions as implemented

### D-02 — in-transit authority / ownership timing
* `inventory_transaction_line.qty_class = 'IN_TRANSIT'` is the **quantity fact** for in-transit stock.
  The T-10 fulfilment stage posts two ledger lines per processed line: source `ON_HAND −qty` and a
  `qty_class='IN_TRANSIT' +qty` leg. The T-11 receipt posts `IN_TRANSIT −qty` and destination
  `ON_HAND +qty`. No COGS is posted on either stage (asserted against `costing.cost_ledger_entry`).
* **`in_transit_ownership` is canonical `EXW`/`DAP`** (accepts legacy `SOURCE`→`DAP`,
  `DESTINATION`→`EXW`; `SOURCE`→`DAP` was the old default; new DB default `DAP`). The **holder** of the
  in-transit ledger balance is derived from the incoterm:
  * **DAP** (source owns until receipt): `IN_TRANSIT` balance sits at the **source location**; T-11
    removes it at source and adds `ON_HAND` at destination.
  * **EXW** (ownership passes at shipping): `IN_TRANSIT` balance sits at the **destination location**;
    T-11 reclassifies `IN_TRANSIT`→`ON_HAND` within the destination.
  This is the D-02 sentence "source location owned in transit for DAP" applied to the ledger
  balance holder. **Note:** the GAP C-09(c) sketch says "destination `qty_class=IN_TRANSIT` balances";
  under D-02 the balance is at destination only for EXW. The C-09 gate below reconciles the ledger
  balance at the **holder** to the per-line projection (deliberate D-02 interpretation, recorded in §5).
* `inventory_in_transit` is a **derived projection per TO line** written by the T-10/T-11 writer in the
  same transaction: `qty_in_transit`, `value_base` (sum of the T-10 `IN_TRANSIT` ledger-line values;
  0 after receipt), `fulfilled_at`, `expected_receipt_date` (= `transfer_order_line.required_by_date`),
  `status`, `in_transit_ownership`, `holder_location_id`. New columns are NOT NULL with CHECKs
  `ck_inventory_in_transit_ck_in_transit_holder` and `..._ownership` so the projection cannot drift
  from the incoterm; `ck_inventory_in_transit_ck_in_transit_state` ties `RECEIVED` to qty 0.
* **Destination `qty_on_order`** writer (D-02): approval raises the destination's aggregate ON_HAND
  `qty_on_order` by `qty_requested` for each line; each receipt lowers it by the received qty; close /
  cancel release the open remainder (`Σ(qty_requested − qty_received)` of the closed lines). On-order
  never goes negative (`GREATEST(...,0)`).
* `inventory_balance.value_base` remains unowned (not touched here; M-08 residual, costing owns the
  canonical value projection). Value *is* moved through the ledger lines and captured on
  `inventory_in_transit.value_base`.

### D-04 — whole-line processing
* A TO line is fulfilled and received **in full at one time**. `TransferOrderStageLine.qty` is now
  optional: omitted (or equal to `qty_requested`) means the full line; any other value is rejected with
  `422 VALIDATION_FAILED` ("must be fulfilled/received in full"). Already-processed lines are `409`.
* DB CHECKs on `transfer_order_line`:
  `ck_transfer_order_line_ck_to_fulfilled_whole` (`qty_fulfilled = 0 OR qty_fulfilled = qty_requested`),
  `ck_transfer_order_line_ck_to_received_whole` (`qty_received = 0 OR qty_received = qty_requested`),
  `ck_transfer_order_line_ck_to_in_transit` (`qty_in_transit = qty_fulfilled - qty_received`; also the
  pre-existing INV-05 trigger), `ck_transfer_order_line_ck_to_qty_closed`
  (`0 ≤ qty_closed ≤ qty_requested - qty_fulfilled`).
* **Header-level partial across different lines stays supported**: a T-10/T-11 may process a subset of
  lines. `fulfilment_status`/`receipt_status` become `PARTIALLY_FULFILLED`/`PARTIALLY_RECEIVED` when
  some lines are processed; the header `status` stays `APPROVED` until every line is fulfilled and then
  becomes `FULFILLED`. Multiple T-10s and multiple T-11s per order are allowed (across lines).
* No partial-line state/column was added; the legacy partial-line extension is removed from code,
  tests, `design/DATA-MODEL.md` and the writer (the old code paths that summed `qty_fulfilled += qty`
  are gone).

### M-14 / D-09 — stage links
* New table **`inventory_ledger.transfer_order_stage_link`** (migration 0037). One row per
  `(transfer_order_line_id, role)` where `role ∈ {FULFILL, RECEIPT}`:
  columns `transfer_order_id`, `transfer_order_line_id`, `line_number`, `role`,
  `inventory_transaction_id` (T-10 or T-11), `qty`, compatibility provenance
  `source_doc_type='TRANSFER_ORDER'`, `source_doc_id` (= order id), `source_line_ref` (= line number) +
  audit columns. Unique `uq_to_stage_line_role`; FKs to order, line, transaction
  (`fk_to_stage_order`, `fk_to_stage_line`, `fk_transfer_order_stage_link_inventory_transaction_id`,
  `fk_transfer_order_stage_link_tenant`); indexes `ix_to_stage_order`, `ix_to_stage_txn`; CHECKs
  `ck_transfer_order_stage_link_ck_to_stage_role`, `..._ck_to_stage_qty`.
* Written in the same transaction as the ledger posting for each processed line:
  `fulfil_transfer_order` inserts FULFILL rows, `receive_transfer_order` inserts RECEIPT rows. A T-11
  covering several lines yields several rows with the same `inventory_transaction_id`.
* **`transfer_order.posted_transaction_id` is not the multi-receipt authority**: it is documented as
  legacy/unused, **gets no writer**, and is asserted NULL throughout the new fixtures. No FK was added
  to it (D-09). Read API: `GET /api/v1/transfer-orders/{id}/stage-links` (`TransferOrderStageLinkPage`)
  and `TransferOrderOut.stage_links` on `GET /transfer-orders/{id}` (read-only; no new write endpoint).
* Idempotency: `fulfil`/`receive` first replay an existing transaction by `Idempotency-Key`
  (`replayed: true`, same transaction id, no second link/quantity); no duplicate stage links.

### M-16 / G-14 — receipt completion, close/cancel guards, qty_closed
* Receipt completion writes `inventory_in_transit.status='RECEIVED'`, `qty_in_transit=0`,
  `value_base=0`, and `transfer_order.receipt_status='RECEIVED'` once every line is received.
  `PARTIALLY_RECEIVED` is only written while a fulfilled line is still in transit; the DB CHECK makes
  `RECEIVED` ⇔ qty 0.
* **Receive guard**: order must be `APPROVED`/`FULFILLED`; line must be fully fulfilled, unreceived and
  fully in transit; qty must equal `qty_requested`. Receiving before fulfilment is `409`.
* **Close guard**: only `APPROVED`/`FULFILLED`; **refuses while any line has `qty_in_transit > 0`**
  (`409 INVALID_STATE_TRANSITION`, no DDL/commitments released on failure); close is idempotent when
  already `CLOSED` (`replayed: true`). Close writes `qty_closed = qty_requested - qty_fulfilled` and
  `is_closed=true` on every line (0 for received lines), releases each unfulfilled line's outstanding
  commitment, releases remaining destination on-order, sets `status='CLOSED'`,
  `receipt_status='CLOSED'`, `closed_at=now()`. Emits `to.closed`.
* **Cancel**: allowed from `DRAFT`/`PENDING_APPROVAL`, or `APPROVED`/`FULFILLED` **only while nothing
  is in transit and nothing has been received** (after a receipt use close for the remainder). Cancel
  of an approved order releases the same commitment + on-order side effects and writes `qty_closed` /
  `is_closed`; draft cancel only closes lines (no commitment/on-order existed). `CANCELLED`/`CLOSED`
  replay no-ops; closed cannot be cancelled. Emits `to.cancelled`.
* `qty_closed` writer (previously unused) is close/cancel only; CHECK bounds it.

### D-03 / M-10 / G-09 / G-10 — commitments and allocations
* **`inventory_commitment` + `inventory_commitment_allocation` are the source of truth.**
  `inventory_balance.qty_committed` is now **derived** and never mutated independently:
  `Σ GREATEST(qty_committed − qty_fulfilled − released_qty, 0)` over `status IN
  ('ACTIVE','PARTIALLY_FULFILLED')` at `(item, location, inventory_status_id, ownership)` on the
  aggregate `ON_HAND` position (lot/serial NULL). Re-derived after every commit, release, fulfilment
  and reallocate (`LedgerDocuments._sync_balance_committed`). `qty_available` remains the generated
  `GREATEST(on_hand − committed, 0)`.
* **Allocation writer (G-09)** — `LedgerDocuments._write_allocations` / `_release_allocations`:
  * `commit` allocates against currently free on-hand positions (serial rows first, then lot rows, then
    aggregate; allocations carry `lot_id`/`serial_id`; `bin_id` stays NULL per D-06);
  * `release` shrinks/retires allocations by the released qty; `fulfil` retires/reduces allocations for
    the consumed qty (preferring the fulfilled serials); `reallocate` rebuilds them;
  * a fully consumed/released allocation keeps its `qty` for audit and gets `released_at` (inactive);
    a partially reduced row shrinks `qty` (`ck_alloc_qty` holds). `released_at` means "no longer
    active" (released **or** consumed) — there is no separate consumed column;
  * `uq_alloc_active_serial` keeps one live allocation per serial; the serial fixture shows two
    commitments allocated to distinct serials and the partial unique index definition.
* **`qty_backordered` writer**: `max(0, outstanding − Σ active allocation qty)`, refreshed by
  commit/reallocate/fulfil; bounded by `qty_fulfilled + released_qty + qty_backordered ≤ qty_committed`.
* **Release arithmetic (G-10)**: `release_commitment` uses `outstanding = qty_committed −
  qty_fulfilled − released_qty` (never `qty_committed`). `qty > outstanding` → `422`; `qty=None`
  releases all outstanding; terminal `FULFILLED`/`RELEASED` is an idempotent no-op (`replayed: true`,
  `released_qty: "0"`) that **never reopens** to ACTIVE/PARTIALLY_FULFILLED; a partially fulfilled row
  whose remainder is released becomes `RELEASED`; status is always the quantity-derived state
  (`commitment_status`). No negative availability / over-release.
* **Commit modes (D-03)**: optional `commit_mode` on `POST /inventory/commitments`:
  `AVAILABLE` (default — requires `available ≥ qty`, existing `409 INSUFFICIENT_AVAILABLE` behaviour),
  `COMPLETE` (commits the full qty; non-covered remainder is backordered and allocated = min(qty,
  free)), `NONE` (no row; returns `status: NOT_COMMITTED`, `commitment_id: null`). `ownership` is an
  optional commit input and is used in the availability check and derivation key.
* **Fulfilment consumption**: `POST /fulfillments` lines with `commitment_id` validate the key
  (item/location/status/ownership) and `qty ≤ outstanding` **before** posting the T-12 (over-fulfil →
  `422`, nothing posted); after posting, `qty_fulfilled += qty`, allocations retired, status derived and
  balance re-derived. A line for a terminal commitment is `409`.
* **`reallocate` is no longer a no-op**: it releases all live allocations for the item/location (optionally
  filtered by status/ownership), then rebuilds them **in priority order**
  (`priority, required_by_date NULLS LAST, committed_at, id`), sets each commitment's
  `qty_backordered`, re-derives the balance and returns `moved` (commitment ids whose allocation set
  actually changed), plus `allocated_qty` / `backordered_qty`. Commitments keep their committed qty;
  reallocate only moves/resizes allocations. It does not create ledger rows.
* `GET /inventory/commitments/{id}` now returns `allocations`; list supports `source_line_ref` filter
  (used by manufacturing to find component commitments); `CommitmentCreate` accepts `commit_mode` /
  `ownership`; `CommitmentReallocateRequest` accepts optional `inventory_status_id` / `ownership`.
* **Manufacturing hook** (cross-team, `p3-manufacturing`): `PostingPort.consume_commitment(commitment_id,
  qty, *, transaction_id=None, serial_ids=None, reason=None)` → `LedgerDocuments.fulfill_commitment`
  consumes a commitment after the caller's T-17 posting (no new ledger transaction), and
  `PostingPort.list_commitments(...)` / `release_commitment(...)` behave as above. Verified by
  `app/tests/integration/manufacturing` (91 passed incl. other suites).

### Cross-team items requested by lead / costing (in `service.py` + 0037)
* **D-08**: 0037 guarded-drops any `item_master.item_inventory` CHECK mentioning `costing_method` and
  re-adds the canonical `ck_item_inventory_item_inventory_costing_method` allowing 7 methods incl.
  `LOT`. Widening only; downgrade preflight refuses while rows use `LOT`. `item_master` metadata was
  updated by `p3-costing` (not by me).
* **D-07**: `LedgerService.post` now passes `qty_class=movement["qty_class"]` to `value_line(...)`
  (so the costing adapter can tell `IN_TRANSIT` legs from `ON_HAND`); `_line_id` is assigned for every
  movement before costing/insert.
* **R-02 value-document hook**: after the value-only transaction/lines are persisted (and before
  events), `LedgerService.post` calls the optional adapter method
  `record_value_document(transaction_id=<uuid>, posting_type, transaction_date, source_doc_type,
  source_doc_id, movements)` for value-only types (T-19/24/25/26/27/28). Adapter absence is guarded;
  costing exceptions are wrapped as `409 COSTING_ERROR` and abort the posting transaction.
  `p3-costing` owns `inventory_ledger/costing.py` (not edited here).

---

## 2. Files

**New**
| File | Purpose |
|---|---|
| `app/migrations/versions/0037_transfer_stage_links.py` | M-14 table, D-02 in-transit ownership/holder, D-04 whole-line checks, G-14/M-16 state check, D-08 LOT check; preflight; downgrade |
| `app/tests/migrations/test_0037_transfer_stage_links.py` | static + fresh-head + dirty 0036→0037→downgrade→re-upgrade coverage |
| `app/tests/integration/inventory_ledger/test_transfer_order_flow.py` | 6 TO flow tests (DAP, EXW, whole-line/header partial, close short, cancel, guards/replay) |
| `app/tests/integration/inventory_ledger/test_commitments_allocation.py` | 6 commitment/allocation tests (writer, release arithmetic, fulfil consumption, COMPLETE+reallocate, NONE, serials) |
| `app/tests/integration/inventory_ledger/test_phase3_c06_c07_c09_c18.py` | one mixed fixture + C-06/C-07/C-09/C-18 reconciliation gates |
| `inventory-data-model/phase3/transfers-commitments.md` | this report |

**Modified (owned scope)**
| File | Change |
|---|---|
| `app/modules/inventory_ledger/tables.py` | stage-link table; transfer_order DAP default + ownership CHECK; line whole-line/qty_closed CHECKs; in_transit ownership/holder columns + CHECKs/FK; `ALL_TABLES` still 22 (stage link is a 0037 table, exported in metadata only) |
| `app/modules/inventory_ledger/documents.py` | pure commitment rules; derived balance sync; allocation writer/release; `fulfill_commitment`/`_consume_commitment_row`; commit modes; release fix; reallocate writer; `post_fulfillment` validation/consumption; TO create/submit/approve/fulfil/receive/close/cancel rewrite; on-order writer; stage links; `list_stage_links`; `get_document` attaches `stage_links` |
| `app/modules/inventory_ledger/service.py` | `qty_class` to `value_line`; `_line_id` for all movements; value-only `record_value_document` hook; `availability_summary(ownership=)` |
| `app/modules/inventory_ledger/facade.py` | `consume_commitment`, `reallocate`, `list_commitments` on `PostingPort` |
| `app/api/routers/inventory_ledger/router.py` | `GET /transfer-orders/{id}/stage-links`; `source_line_ref` filter on commitments list |
| `app/api/schemas/inventory.py` | `TransferOrderStageLinkOut/Page`, `TransferOrderOut.stage_links`, optional stage `qty`, `CommitmentAllocationOut`, `CommitmentOut.allocations`, `commit_mode`/`ownership`, reallocate fields, in-transit ownership/holder |
| `app/tests/migrations/test_0001_0002_0003.py`, `app/tests/integration/platform_data/test_platform_schema_live.py` | allowed head += `0037_transfer_stage_links` |
| `app/tests/migrations/test_phase2_exit_gates.py` | head 0037; counts 288 tables / 864 FKs / 820 metadata FKs / 830 unique-PK; 0037 + LOT check assertions |
| `app/tests/migrations/test_0033_…`, `test_0034_…`, `test_0035_…`, `test_0036_…` | expected counts at those revisions updated (+1 holder FK compiled by 0010/0011 metadata → 284 at 0033/0034; 299 core FKs at head); 0036 test upgrades to `0036` head explicitly and asserts chain position before 0037; 0035 in-transit fixture extended for the new NOT NULL/state rules |
| `app/tests/integration/inventory_ledger/test_dto_migration.py` | route count 74→75 (new stage-link route) + new components |
| `app/tests/unit/inventory_ledger/test_commitment_rules.py` | pure-rule unit tests (outstanding/status/backordered/incoterm) |
| `app/tests/invariants/test_commitment_le_onhand.py` | **old as-built oracle replaced by C-06 target** (derived balance == outstanding sum), partial fulfilment + release fixture; bounds kept |
| `design/DATA-MODEL.md` | new `transfer_order_stage_link` row; updated in_transit / transfer_order / line rows; M21 row; FS-04 22→23 and totals 287→288 (also §20/§22 totals) |
| `design/feature-sets.json`, `design/parallel-plan.json` | `0037_transfer_stage_links` appended to FS-00 migrations / PAR-00 migration_revisions (same pattern as 0033–0036) |
| `tools/phase2_oracle.py`, `inventory-data-model/phase2/expected-head-catalog.json` | `EXPECTED_HEAD` → 0037; snapshot regenerated at fresh 0037 (288 tables, 864 FKs, 830 unique/PK, 561 checks, 1262 indexes, 48 costing + 3 defaults) |
| `app/tests/unit/tools/test_inventory_baseline.py` | "real head" prefix assertion `0036_` → `0037_` (only this baseline file touched; see residual) |
| `app/migrations/__init__.py` | docstring head mention updated |

**Not touched** (other owners): `app/modules/inventory_ledger/costing.py` (p3-costing), counts/consigned,
manufacturing, procurement, WMS, contracts/OpenAPI artifacts, `inventory-data-model/inventory-data-model.json`
/ ENTITY-CATALOGUE / phase0/2 docs.

---

## 3. Migration 0037 details

`0037_transfer_stage_links` (revises `0036_default_partitions`; revision id 25 chars).
Guarded/idempotent like Phase 2: read-only preflight first, `CREATE TABLE IF NOT EXISTS`, `ADD COLUMN
IF NOT EXISTS`, catalog-checked `_add_check`/`_add_fk`, dynamic drop of the costing_method CHECK.

**Upgrade**
1. create `transfer_order_stage_link` + indexes `ix_to_stage_order`, `ix_to_stage_txn`;
2. add `inventory_in_transit.in_transit_ownership` / `holder_location_id` (nullable), back-fill from the
   TO (`CASE WHEN order.in_transit_ownership='EXW' THEN 'EXW' ELSE 'DAP'`, holder = to for EXW / from
   for DAP), set default `DAP` + NOT NULL, add `fk_inventory_in_transit_holder_location_id`;
3. canonicalise `transfer_order.in_transit_ownership` (`SOURCE`→`DAP`, `DESTINATION`→`EXW`), default
   `DAP`;
4. add checks: `ck_transfer_order_ck_to_in_transit_ownership`, `ck_transfer_order_line_ck_to_fulfilled_whole`,
   `..._ck_to_received_whole`, `..._ck_to_in_transit`, `..._ck_to_qty_closed`,
   `ck_inventory_in_transit_ck_in_transit_ownership`, `..._ck_in_transit_holder`, `..._ck_in_transit_state`;
5. replace item_inventory costing_method check with the 7-value one incl. `LOT`.

**Preflight** (any finding → `RuntimeError` naming rows, **no DDL**, no rows deleted):
(a) `transfer_order.in_transit_ownership` outside `SOURCE/DESTINATION/EXW/DAP`;
(b) TO lines violating whole-line/qty_in_transit/qty_closed rules;
(c) `inventory_in_transit` rows with qty<0 or `(status='RECEIVED') <> (qty_in_transit=0)`.
(Verified in the dirty test: partial line, then qty-0 PARTIALLY_RECEIVED, then bogus ownership each block
with the version staying 0036 and the stage table absent.)

**Downgrade** (preflight: refuses while any `item_inventory.costing_method='LOT'` row exists, naming the
count, no DDL): restores the 6-value check, drops the new checks, maps `DAP`→`SOURCE` / `EXW`→
`DESTINATION` and default `SOURCE`, drops the holder FK + both in-transit columns, and **drops the
stage-link table** (its provenance has no other copy — recorded caveat, not recoverable). Re-upgrade
recreates the table and back-fills legacy in-transit rows again (tested).

**Catalog names added:** table `inventory_ledger.transfer_order_stage_link` with
`pk_transfer_order_stage_link`, `uq_transfer_order_stage_link_tenant_id_id`, `uq_to_stage_line_role`,
`fk_transfer_order_stage_link_tenant`, `fk_to_stage_order`, `fk_to_stage_line`,
`fk_transfer_order_stage_link_inventory_transaction_id`,
`ck_transfer_order_stage_link_ck_to_stage_role`, `ck_transfer_order_stage_link_ck_to_stage_qty`;
`inventory_in_transit`: `in_transit_ownership` (NOT NULL default DAP), `holder_location_id` (NOT NULL),
`fk_inventory_in_transit_holder_location_id`, `ck_inventory_in_transit_ck_in_transit_ownership`,
`ck_inventory_in_transit_ck_in_transit_holder`, `ck_inventory_in_transit_ck_in_transit_state`;
`transfer_order`: `ck_transfer_order_ck_to_in_transit_ownership`; `transfer_order_line`:
`ck_transfer_order_line_ck_to_fulfilled_whole`, `..._ck_to_received_whole`, `..._ck_to_in_transit`,
`..._ck_to_qty_closed`; `item_master.item_inventory`:
`ck_item_inventory_item_inventory_costing_method` (7 methods incl LOT).
`transfer_order.posted_transaction_id` unique partial index from 0033 unchanged (no writer).

---

## 4. Tests / evidence (disposable Postgres)

Container **`p3-ledger-pg`** (`postgres:17-alpine`, host port **55451** → 5432), DB `inventory_test`,
user/password `inventory`/`inventory`; temp DBs created/dropped by tests on the same server. Container
and all test DBs **removed at the end of the task**.

| Command (env `TEST_DB_PROFILE=url TEST_DATABASE_URL=postgresql+asyncpg://inventory:inventory@localhost:55451/inventory_test`; `-o addopts=''`) | Result |
|---|---|
| `pytest app/tests/integration/inventory_ledger app/tests/unit/inventory_ledger app/tests/invariants/test_commitment_le_onhand.py -q` | **77 passed** (includes new 6+6+1 tests) |
| `pytest app/tests/unit/tools/test_inventory_baseline.py app/tests/unit/inventory_ledger app/tests/integration/inventory_ledger app/tests/invariants/test_commitment_le_onhand.py -q` | **168 passed** |
| `pytest app/tests/unit -q` (with migrated DB) | **880 passed, 1 skipped** |
| `pytest app/tests/invariants -q` | **135 passed, 1 skipped** |
| `pytest app/tests/migrations -q` | **80 passed** (0033 23, 0034 24, 0035 21, 0036 3, 0037 4, exit gates 2, chain 3) |
| `pytest app/tests/integration -q` | **490 passed, 7 failed, 4 skipped** — same pre-existing unrelated class as Phase 2 (outbox partition boundaries / 400-vs-422 validation in platform_admin, platform_artifacts, platform_boundary, reporting); none touch inventory_ledger |
| `pytest app/tests/integration/procurement app/tests/integration/wms app/tests/integration/manufacturing app/tests/integration/platform_data -q` | **91 passed, 4 skipped** |
| `pytest app/tests/contracts/test_fs04_provider_contract.py app/tests/integration/platform_data/test_platform_schema_live.py -q` | **9 passed** |
| `pytest app/tests/contracts -q` | **155 passed, 3 failed** — all stale generated artifacts: `test_phase1_contract_hardening[...item_master]`, `[...inventory_balances]`, `test_runtime_openapi_artifact_is_current`. `inventory_ledger` fragment is stale too (`build_from_app.py --check` → stale) but not in that parametrised list. **Lead to regenerate contracts/OpenAPI** (I did not, per instruction). |
| `python -m app.migrations.chain_guard --json` | `ok=true`, 37 revisions, tail `0036_default_partitions`, `0037_transfer_stage_links` |
| `python tools/feature_sets.py validate` | OK (16 sets, 116 edges, 21 contracts, 10 waves; 0 warnings) |
| `python tools/check_parallel_plan.py` | OK: tasks=22, `migrations=37` |
| `python tools/phase2_oracle.py --check inventory-data-model/phase2/expected-head-catalog.json` | **ORACLE MATCH** (288 tables, 864 FKs, 830 unique/PK, 561 checks, 1262 indexes, 48 costing + 3 default partitions) |
| `ruff check` on all changed/in-scope files | All checks passed |

New test coverage highlights:
* **DAP**: approve commits source 6 / raises dest on-order 6 (no ledger rows); T-10 → source on-hand 4,
  source `IN_TRANSIT` 6, `inventory_in_transit` DAP/holder=source/qty 6/value>0, FULFILL link, commitment
  FULFILLED, dest on-order 6; T-11 → dest on-hand 6, on-order 0, `IN_TRANSIT` 0 at source, projection
  RECEIVED/value 0, RECEIPT link; no COGS movement; close → CLOSED/qty_closed 0, replay; legacy
  `posted_transaction_id` NULL throughout.
* **EXW**: `IN_TRANSIT` at destination; holder=destination; `DESTINATION`→EXW, `SOURCE`→DAP.
* **Whole-line + header partial**: partial fulfil/receive `422`; two lines fulfilled separately
  (`APPROVED`/`PARTIALLY_FULFILLED` then `FULFILLED`), two separate T-10s; receive one line →
  `PARTIALLY_RECEIVED`, close blocked with in-transit `409`; receive other → `RECEIVED`; 4 stage links
  (2 FULFILL + 2 RECEIPT, distinct T-10/T-11 txns, type/source/qty verified); close → CLOSED.
* **Close short**: line 2 unfulfilled → `qty_closed=4`, `is_closed=true`, commitment RELEASED
  (`released_qty=4`), source committed 0, dest on-order 0, allocations retired, `balance.qty_committed=0`.
* **Cancel**: approved order → commitment RELEASED + on-order released + qty_closed; in-transit cancel
  `409`; draft cancel no side effects; closed cannot be cancelled.
* **Commitments**: allocation rows written; `balance.qty_committed == Σ outstanding`; release 3→1→0
  with over-release `422`, terminal no-op, allocation shrink, no negative available; partial/full
  fulfil consumes outstanding and retires allocations, over-fulfil `422` with no T-12; COMPLETE commit
  with backordered remainder; reallocate moves allocations between priorities and backordered→0 after
  restock; NONE creates no row; serial allocations distinct + `uq_alloc_active_serial` definition.
* **C-06/C-07/C-09/C-18 fixture** (`test_phase3_c06_c07_c09_c18.py`): 10 commitments across
  ACTIVE/PARTIALLY_FULFILLED/FULFILLED/RELEASED + COMPLETE backorder; verifies balance derivation,
  bounds, status/quantity identity, allocation ≤ outstanding, `qty_backordered == outstanding −
  allocated`, no duplicate active serials; TO line/projection/ledger/per-stage-link consistency, holder
  rule, value in transit, qty 0 ⇔ RECEIVED, closed/cancelled have no in-transit and
  `qty_fulfilled+qty_closed=qty_requested`, dest on-order = open TO lines, no COGS, stage link↔txn↔line
  resolution, multiple T-11s across lines.

**Existing-test changes (only where old behaviour conflicted with D-02/D-03/D-04/M-14 or head moved):**
`test_commitment_le_onhand` oracle → C-06 target + partial-fulfil/release; `test_dto_migration` route
count 74→75; `test_0001…`/`platform_schema_live` allowed head; `test_0033…`/`test_0034…` FK count at
those revisions 283→284 (holder FK compiled by 0010 metadata) and comments; `test_0035…` head FK count
294→299, in-transit fixture + status loop (new NOT NULL/state rules); `test_0036…` upgrades to
`0036_default_partitions` explicitly and asserts its position between 0035 and 0037; `test_phase2_exit_gates`
head/counts + 0037/LOT checks; `test_inventory_baseline` real-head prefix. No assertion was relaxed to
hide a failure.

---

## 5. Deliberate interpretations / residual (not faked)

1. **C-09(c) wording vs D-02 holder**: GAP C-09(c) says "destination `qty_class=IN_TRANSIT` balances".
   Under D-02 ("source location owned in transit for DAP") the balance is at the **source** for DAP and
   at the **destination** for EXW; my C-09 gate reconciles ledger `IN_TRANSIT` balances at the
   projection's `holder_location_id` (asserted equal to the incoterm-derived location). This is a
   documented D-02 interpretation, not a destination-only IN_TRANSIT model. If the reviewer requires
   destination-held IN_TRANSIT for both incoterms, `holder_location_id` and the T-10/T-11 location
   choice are the single place to change (plus DAP ownership-at-receipt would then need an ownership
   dimension rather than a location holder).
2. **Allocation `released_at`** marks an allocation inactive for both release and consumption (no
   `consumed_at` column). Audit for partial consumption is via `qty_fulfilled`/balance + remaining row
   qty; a fully consumed row keeps its qty and `released_at`. Optional improvement: explicit
   `released_qty`/`consumed_at` columns on the allocation.
3. **`qty_backordered`** is derived as `outstanding − active allocated`; it only becomes > 0 through
   `commit_mode=COMPLETE` or when reallocate finds insufficient free stock. With the default `AVAILABLE`
   mode and full allocations it is 0 (the pre-existing value). `balance.qty_committed` can exceed
   `qty_on_hand` only when such backordered demand exists (C-06 bound is "policy-dependent"; the gate
   allows it only when a backordered commitment exists at that key).
4. **`transfer_order.posted_transaction_id`** remains a nullable column with its 0033 partial unique
   index and **no writer**; stage links are the authority. Removing the column was out of scope/Phase 4.
5. **`inventory_in_transit.status='PARTIALLY_RECEIVED'`** stays in the allowed-status CHECK but is
   unreachable under D-04 whole-line processing (receipt is always full per line; header partial shows
   on `transfer_order.receipt_status`). `expected_receipt_date` is written from
   `transfer_order_line.required_by_date`.
6. **`inventory_balance.value_base`** (M-08) is still unwritten; canonical value is costing's
   `item_cost`/cost journal. `inventory_in_transit.value_base` is written from T-10 `IN_TRANSIT` line
   values (0 after receipt). `inventory_balance_lot.qty_committed` is still not written (C-05 does not
   gate lot committed; commitments are kept on the aggregate ON_HAND key).
7. **`TransferOrderLine.qty_committed`** keeps the approved commitment qty; it is not reset on
   release/close (the commitment row/released_qty is the audit). `qty_closed` is the close/cancel fact.
8. **Commitment idempotency**: `commit(payload, idempotency_key)` still does not persist the key; a
   retry is idempotent through the outstanding source-line pre-check / partial unique index, not a key
   table. Over-commit beyond available is rejected in AVAILABLE mode; COMPLETE mode intentionally allows
   it. `commit_mode=NONE` emits `inventory.committed.changed` aggregate=item id (no row).
9. **Baseline tool**: `tools/inventory_baseline.py` `TARGETS`/`inventory-data-model/inventory-data-model.json`
   still encode the 0036 head (86 core tables, 294 FKs, 251 metadata FKs). I updated only the
   real-head prefix assertion (`0037_`) and did not refresh the Phase 0 model/tool counts because the
   model JSON / phase0 docs are outside task-23's write scope. Consequence: opt-in
   `test_inventory_baseline_integration.py` (runs only with `INVENTORY_BASELINE_TEST_DSN`) would report
   87 tables / 298 FKs at 0037 until the baseline owner refreshes `TARGETS`+model artifact. The Phase 2
   oracle snapshot WAS regenerated (288 tables / 864 FKs).
10. **Generated contracts/OpenAPI are stale** (expected; lead does them): `app/contracts/inventory_ledger/openapi.fragment.json`,
    `inventory_balances`, `item_master`, `deployment/runtime.openapi.json` / `contracts/openapi`. Changes
    drivers: new `GET /transfer-orders/{id}/stage-links`, `TransferOrderOut.stage_links`,
    `TransferOrderStageLine.qty` optional, commitment allocation/DTO fields, `commit_mode`/`ownership`,
    reallocate fields, in-transit ownership/holder (plus p3-costing's item_master/costing changes).
11. **`inventory-data-model/inventory-data-model.json`, `ENTITY-CATALOGUE.md`, `INVENTORY-DATA-MODEL.md`,
    `README.md`, `phase0/BASELINE.md`, `phase2/*` status docs** still describe 22 ledger tables / 86
    tables / 294 FKs at the 0032–0036 baseline. `design/DATA-MODEL.md` was updated (23/288, M21) but
    the broader model-pack refresh is outside task-23's write scope (lead/broad docs).
12. **No posted-immutability triggers** were added (Phase 2 deferred; out of this task). Transfer order
    reversal is not modelled (close/cancel is terminal; no reverse of T-10/T-11 was added).
13. **No partial TO-line states** remain by design (D-04); DB CHECKs reject legacy partial rows at
    upgrade, so a data copy containing them is blocked by the 0037 preflight until reconciled/rebuild
    (SCM data is disposable; fresh rebuild is the supported path).
14. `app/tests/invariants/test_commitment_le_onhand.py` is outside the literal task write-scope list but
    is the test the task/lead explicitly asked to fix (old as-built commitment oracle). It was replaced
    with the C-06 target oracle, not weakened.

---

## 6. Evidence / DB cleanup

Disposable DB server: container **`p3-ledger-pg`**, port **55451**, DB `inventory_test` (removed after the
runs). All migration/DB tests used throwaway DBs named `inv_p3_0037_fresh_*`, `inv_p3_0037_dirty_*`,
`inv_p2_*` created and dropped by `app/tests/utils/phase2_fixtures.py` on that server. No production DB
was contacted; `inv-s0-gate` was never touched. No commit/push was performed.

---

## 7. Review 11 addendum (task-27) — ledger MAJOR-1, MAJOR-3, MAJOR-4, MAJOR-5 fixed

Independent review 11 (`inventory-data-model/verification/11-phase3-review.md`) returned **CHANGES
REQUIRED**: 1 BLOCKER (imports, not this workstream), 5 MAJOR — 4 of them ledger (M1/M3/M4/M5; M2 is
counts) — and 11 MINOR. Task-27 fixes the four ledger MAJORs; no commit/prod. Baseline model / baseline
probes and contracts/OpenAPI were not touched (lead-owned).

### M1 — backordered commitment fulfilment after restock without `reallocate` (fixed)
**Root cause:** `post_fulfillment` posted the T-12 first and `_consume_commitment_row` tried to top up
allocations afterwards; the top-up then ran against the post-decrement on-hand, so a restocked backorder
(5 on hand, low priority 4, high COMPLETE 4 = 1 allocated / 3 backordered, restock 3) raised a false
`409 "commitment allocation is short by 3"`. `reallocate` was the only workaround.

**Fix (two layers, so ordering no longer matters):**
1. `post_fulfillment` now **tops up backordered allocations against the PRE-posting on-hand** before
   `ledger.post` (`documents.py`, loop after the `qty ≤ outstanding` validation). A retry/replay with the
   same `Idempotency-Key` is resolved before any validation/top-up and returns the original T-12
   (`replayed: true`), so no second top-up/consume can happen.
2. `_consume_commitment_row` is now **tolerant of an unallocated remainder**: it tops up
   opportunistically from whatever free stock is visible, then consults: allocated units are retired via
   `_release_allocations(min(qty, allocated), strict=False)` and any still-unallocated remainder is
   consumed straight from the backorder. This also covers `fulfill_commitment`/`posting.consume_commitment`
   (manufacturing) which necessarily runs after the caller's T-17 posting, and means a shortfall in
   free stock can never become a false 409 when `qty ≤ outstanding` and the T-12 itself succeeds.
   `qty > outstanding` is still rejected before posting (`422`); terminal commitments still `409`.

**Tests:** `test_backordered_commitment_fulfilled_after_restock_without_reallocate` (exact review
scenario, no `reallocate`), `test_partially_released_backordered_commitment_fulfils_after_restock`
(release 1 → outstanding 3, restock 3, fulfil 3), plus
`test_fulfilment_idempotent_replay_does_not_double_consume` (new replay guard). The existing
`test_complete_mode_backorders_and_reallocate_moves_allocations` still covers explicit reallocate.
Note: with a mixed release+fulfil history (1 of 4 released, 3 fulfilled) the terminal state is
`RELEASED` (not all committed qty was fulfilled); outstanding is 0 and C-06/C-07 exclude it either way.

### M3 — `inventory_balance.qty_backordered` / `AvailabilityOut.backordered` stayed 0 (fixed)
**Root cause:** `_sync_balance_committed` derived only `qty_committed`; the balance `qty_backordered`
column was hard-coded 0 on insert and never updated, so `availability_summary` (which sums the balance
column) returned 0 while `inventory_commitment.qty_backordered` was 5.

**Fix:** `_sync_balance_committed` now derives **both** projections from the outstanding commitments at
the `(item, location, status, ownership)` key:
`qty_committed = Σ GREATEST(qty_committed − qty_fulfilled − released_qty, 0)` and
`qty_backordered = Σ qty_backordered` over `status IN ('ACTIVE','PARTIALLY_FULFILLED')`; both the
UPDATE and the insert/upsert write both columns. Every commit / release / fulfil / reallocate path
already calls `_sync_balance_committed`, so `inventory_balance.qty_backordered` and
`AvailabilityOut.backordered` (and `BalanceOut.qty_backordered`) now mirror the commitment rows:
5 on-hand + COMPLETE 10 → commitment 5 backordered → balance/availability `backordered = 5`.
`qty_on_order` remains owned by the transfer-order writer (D-02); unchanged.
Note: `qty_backordered` is the commitment backorder (outstanding not covered by an active allocation),
**not** "free stock exists but reallocate has not run yet": after a restock without `reallocate` it
stays at the last allocation state until `reallocate` or the fulfilment top-up refreshes allocations.

**Tests:** assertions added to `test_complete_mode_backorders_and_reallocate_moves_allocations`
(balance + `/inventory/availability` before/after reallocate, restock, fulfil),
`test_backordered_commitment_fulfilled_after_restock_without_reallocate`,
`test_partially_released_backordered_commitment_fulfils_after_restock`, and the C-06 gate
(`balance.qty_backordered == Σ commitment.qty_backordered`, `> 0` in the mixed fixture, availability
`backordered` equals the balance sum).

### M4 — 0037 dirty-upgrade legacy `DESTINATION` mapped to DAP at source (fixed)
**Root cause:** the in-transit back-fill CASE only recognised `'EXW'`, so a legacy `DESTINATION` header
was canonicalised to `EXW` later while the projection became `DAP`/holder=source.

**Fix:** the back-fill now uses the same mapping as the header canonicalisation:
`o.in_transit_ownership IN ('EXW','DESTINATION') → 'EXW'` and holder `to_location_id`;
everything else (`'SOURCE'`/`'DAP'`) → `'DAP'` and holder `from_location_id`.

**Tests:** the dirty 0036→0037→downgrade→re-upgrade test now seeds a second legacy TO with
`in_transit_ownership='DESTINATION'` + whole in-transit line/projection and asserts: header `EXW`,
projection `EXW`, `holder_location_id == to_location`; after downgrade the header returns to
`DESTINATION`; after re-upgrade header/projection are `EXW` at the destination again (the SOURCE→DAP
case is still asserted too).

### M5 — `ledger.reconcile_balances_job` false mismatches under IN_TRANSIT / missing balances invisible (fixed)
**Root cause:** the detail CTE grouped without `l.qty_class` and the query was a `LEFT JOIN` from
`inventory_balance`; ON_HAND and IN_TRANSIT balance rows for one key were both compared with the
combined detail sum (2 false mismatches on a consistent DAP TO), and a detail position without a
balance row could never be reported.

**Fix (`app/core/jobs/handlers.py`):** C-03 detail-grain truth
`SUM(detail.qty_base)` joined to the line for `l.qty_class`, physical lines only
(`l.qty_base <> 0`), grouped by `(tenant, item, location, status, ownership, qty_class, lot, serial)`,
compared with `inventory_balance` via **FULL JOIN** on the full key (NULL-safe lot/serial) and both
arms: `b.id IS NULL AND truth.qty <> 0` (missing balance) or
`b.qty_on_hand IS DISTINCT FROM truth.qty` (mismatch). Result now includes
`detail_balance_mismatch` (= missing + mismatched), `missing_balances`, `mismatched_balances`
(existing keys unchanged).

**Tests:**
* new `app/tests/integration/inventory_ledger/test_reconcile_balances_job.py`: real DAP TO
  (ON_HAND 4 + IN_TRANSIT 6 at source) → 0 mismatches (old job: 2); detail-only position at a fresh
  location → `missing_balances == 1`; add its balance row → clean; corrupt its qty →
  `mismatched_balances == 1`; receipt (IN_TRANSIT nets to 0, dest ON_HAND 6) → still clean; deleting the
  destination balance row → `missing_balances == 1`.
* `app/tests/unit/core_services/jobs/test_worker.py`: reconcile sweep result asserts all zero +
  the two new arm keys.
* `app/tests/invariants/test_balance_equals_sum_lines.py` (G-16; outside the original task-23 list but
  flagged by review 11 MAJOR-5) rewritten from the line-grain oracle to the same C-03 detail-grain +
  `qty_class` + FULL JOIN oracle, with a DAP ON_HAND+IN_TRANSIT fixture and a full-join missing-balance
  probe. No assertion was weakened; the old line-grain LEFT JOIN oracle is gone.

### Re-verification (task-27, disposable Postgres 17, container `p3-ledger-pg` :55451, removed)
| Command (`TEST_DB_PROFILE=url TEST_DATABASE_URL=postgresql+asyncpg://inventory:inventory@localhost:55451/inventory_test`, `-o addopts=''`) | Result |
|---|---|
| `pytest app/tests/unit/inventory_ledger app/tests/integration/inventory_ledger app/tests/invariants app/tests/unit/core_services/jobs -q` | **230 passed, 1 skipped** |
| `pytest app/tests/integration/inventory_ledger/test_commitments_allocation.py -q` | **9 passed** (M1 ×2, replay guard, existing 6) |
| `pytest app/tests/integration/inventory_ledger/test_reconcile_balances_job.py -q` | **1 passed** (M5 DAP/missing/mismatch/receipt) |
| `pytest app/tests/migrations/test_0037_transfer_stage_links.py -q` | **4 passed** (M4 DESTINATION dirty path + SOURCE) |
| `pytest app/tests/unit/core_services/jobs/test_worker.py -q` | **11 passed** (with M5 keys/zeros) |
| `pytest app/tests/unit -q` | **880 passed, 1 skipped** |
| `pytest app/tests/integration/manufacturing app/tests/integration/platform_boundary -q` | **50 passed, 4 failed** — same pre-existing unrelated platform_boundary failures as before (finance reference 2, outbox jobs 2); manufacturing (uses `consume_commitment`) green |
| `ruff check` on changed files | All checks passed |

**Still residual / lead-owned after task-27:** M2 (counts zero-on-hand approval guard) is `p3-counts`;
BLOCKER-1 (imports) is not ledger; review 11 MINOR-1 baseline model/probes and MINOR-2 baseline probe
scoping are lead's (baseline model untouched here); generated contracts/OpenAPI remain for lead;
`inventory_balance.value_base` / lot committed / serial bin projections remain declared residuals
(MINOR-3); `qty_backordered` semantics for "restocked but not yet reallocated/fulfilled" are documented
above; the C-09(c) holder interpretation (MINOR-8) is unchanged and still recorded in §5 #1.
