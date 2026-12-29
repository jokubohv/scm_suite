# Phase 3 — Counts / consigned counts (D-05, D-12, D-15; M-17/M-07/C-13)

> **Post-0040 note:** this workstream handoff was written before the task-38/task-40 closure (head 0039 or earlier). Authoritative state: [OPEN-DECISIONS.md](OPEN-DECISIONS.md) and [PHASE3-EXIT.md](PHASE3-EXIT.md) at head `0040_phase3_closure` — W1 field retirements/derivations, C-05/C-06/C-10/C-20 gate changes (incl. review-14 B1 key-level C-06 policy), and posted immutability. Historical statements here (e.g. 'report-only', 'unowned', '22/22 real-writer' from ad-hoc smokes) are superseded.

**Date:** 2026-12-24 · **Task:** task-22 (`p3-counts`) · **Base:** main @ `8058075` + uncommitted Phase 0/1/2/3 tree.
**Scope:** the counts/consigned workstream only: counts snapshot writer + invariants, approval guard, reject/recount,
owned T-20 posting, consigned T-23 posting, CYCLE / internal CANCELLED, and counts/consigned tests. Write scope:
`app/modules/counts/**`, `app/modules/consigned/**`, counts/consigned routers/schemas, counts/consigned unit +
integration tests, this file. No `inventory_ledger` edits (posting goes through existing `PostingPort`), no
migrations/contracts/design/broad-doc edits, no commit/push, no production DB, `inv-s0-gate` untouched.

## Result

| Requirement (DECISIONS + GAP Phase 3 counts row / C-13) | Status | Evidence |
|---|---|---|
| Snapshot `uom_id` populated for new rows (base UoM, non-empty); `qty_class=ON_HAND` | **Implemented** | `SnapshotRow.as_values` now writes `uom_id` (from the position/item base UoM) + `qty_class=ON_HAND`; `load_positions` resolves UoM (`item.base_uom_id`, fallback balance base UoM) and fails fast `COUNT_UOM_MISSING` instead of writing an empty id. `test_snapshot_uom_qty_class_and_in_transit_excluded`, unit `test_snapshot_rows_carry_base_uom_and_on_hand_qty_class` |
| Count positions restricted to **ON_HAND**; `IN_TRANSIT` excluded in `load_positions` / repository | **Implemented** | `load_positions` passes `qty_class="ON_HAND"` to `BalanceReadPort.balances`, filters raw rows defensively and paginates (`next_cursor`) so scope is not truncated at 500; `by_bin` rows are ON_HAND-only. `CountPosition.qty_class` is fixed to `ON_HAND`. `test_snapshot_uom_qty_class_and_in_transit_excluded` (same-position IN_TRANSIT balance 4 is not counted and stays 4 after approval) |
| `assert_snapshot_consistency` actually called (DM-CNT-01/03) | **Implemented** | Called in `submit`, `approve`, `post_variance`, and after snapshot recalculation; now also checks line/snapshot UoM + `qty_class`. `test_submit_rejects_line_snapshot_drift`, `test_reject_recalculates_snapshot_then_recount_and_approve`, unit `test_snapshot_consistency_checks_qty_uom_and_qty_class` |
| D-05 owned non-zero variance = **one atomic T-20** signed-lines transaction | **Implemented** | `post_variance` builds all OWNED deltas into one `T-20` (`COUNT_VARIANCE`, `qty_class=ON_HAND`); T-20 guard stays owned-only. `test_owned_signed_variance_posts_one_t20` (2 signed lines −3/+3 in one T-20, balances 7/8) |
| D-05 zero-variance count may finish **POSTED with NULL posted txn** | **Implemented** | No ledger transaction; count status POSTED + `posted_transaction_id NULL`; `count.variance_posted` emitted with `zero_variance=true`. `test_zero_variance_count_finishes_posted_with_null_txn`, `test_zero_variance_consigned_count_finishes_posted_with_null_txn` |
| D-05 approval guard: reject zero/negative resulting on-hand with clear domain error, no partial state | **Implemented (see addendum: M2 zero-variance fix)** | `_assert_positive_result` computes `current on-hand + count variance` per ledger balance key (bins aggregate onto the balance; current on-hand is read at approval time, so stale snapshots are caught). For positions with a **net non-zero variance**, any resulting `<= 0` → `409 COUNT_RESULT_NOT_POSITIVE` (`CountResultNotPositive`) with per-position details; **zero-variance lines are skipped** so a depleted zero position can finish POSTED with NULL txn (review 11 M2). Runs **before** approval-request completion and count-status writes; re-checked at `/post`. `test_approval_blocks_zero_result_without_partial_state` (request stays PENDING, count PENDING_REVIEW, no txn, stock 10), `test_approval_blocks_negative_result_when_balance_moved_after_snapshot`, `test_zero_position_zero_variance_count_finishes_posted_with_null_txn`, `test_nonzero_negative_result_still_blocked_on_zero_onhand` |
| D-15 CONSIGNED ownership included in count scope, distinguished by ownership/status | **Implemented** | `load_positions` keeps both ownerships; position key/unique constraint keeps OWNED and CONSIGNED lines distinct (same item/location/status). `test_mixed_owned_and_consigned_count_posts_t20_and_t23` starts a count with 2 lines (10 OWNED, 2 CONSIGNED) and count detail exposes both ownerships |
| D-15 approved consigned variance posts via **T-23**, never T-20; T-20 owned path kept | **Implemented** | `build_t23_movements` → `CONSIGNED_ADJUST`, `ownership=CONSIGNED`, `qty_class=ON_HAND`, `source_doc_type=INVENTORY_COUNT`, idempotency `count:<id>:consigned`, posted through `PostingPort.post_consigned_adjustment` (`CountsRepository.post_consigned_variance`). T-20 still raises `ProhibitedCountType` for CONSIGNED lines (`build_t20_movements` + `assert_postable_lines`); `assert_postable_consigned_lines` rejects non-consigned input. `test_mixed_owned_and_consigned_count_posts_t20_and_t23` also reads the result through `ConsignedService.balances()` (owned 7, consigned 1); `test_consigned_only_variance_posts_single_t23_and_links_count`; unit T-23/T-20-guard tests |
| D-12 `CYCLE` valid; Start→Complete→Approve/Reject flow; reject → recount/Started; no public cancel | **Implemented** | `CYCLE` create accepted (unit + `test_manual_cycle_create_type_is_accepted`); plan-generated CYCLE start now honors the plan scope (`test_cycle_count_from_plan_scopes_start_to_plan_location`). Reject (`recalc_snapshot` true/false) → REJECTED → `recount` → COUNTING → submit → approve tested. `CANCELLED` remains internal stale-DRAFT cleanup only; there is no cancel route (`test_no_public_cancel_and_stale_cleanup_is_internal_draft_only`); only DRAFT rows are cancelled. |
| Multiple counts per tenant (0031 partial unique index) | **Preserved / tested** | Existing `test_multiple_unposted_counts_are_allowed_per_tenant` plus `test_multiple_zero_variance_counts_can_both_post_with_null_txn` (two POSTED counts with NULL txn coexist) |
| C-13 snapshot/recount revision semantics | **Improved** | `recalculate_snapshot` now links each new row to the prior revision of **its own position** (was an arbitrary position's id), only reads the count's own items/locations (bins included when the count has bin lines), forces a strictly newer `snapshot_at` (avoids equal-timestamp revision collisions), updates every line's `snapshot_qty`, and asserts consistency afterwards. Still no revision column (migration out of scope): revision = distinct `snapshot_at` count. `test_reject_recalculates_snapshot_then_recount_and_approve` |
| Existing tests encoding the old "consigned prohibited" default updated | **Updated to new decision** | `test_consigned_position_is_prohibited_from_t20` → `test_consigned_count_posts_t23_not_t20`: asserts 200 POSTED, both T-20 and T-23 exist, and **0** CONSIGNED lines on the T-20 transaction. No other existing test was weakened/removed. |

## Behaviour detail

### Snapshot capture (`start_count` + `load_positions`)
* `load_positions` reads only `qty_class='ON_HAND'` balances (via `BalanceReadPort.balances(..., qty_class="ON_HAND")`
  and a defensive row filter), keeps both OWNED and CONSIGNED ownerships, resolves the base UoM from
  `item.base_uom_id` (fallback to the balance-joined base UoM), and pages through balances/bin balances so a
  count is not silently capped at 500 positions.
* New snapshot rows carry `uom_id` + `qty_class='ON_HAND'`; lines carry the same `uom_id`; `CountPosition` rejects an
  empty UoM or a non-ON_HAND `qty_class`. Old snapshot rows remain valid (nullable columns, no backfill).
* **Scope fidelity (adjacent bug fixed, needed for CYCLE):** `start_count` previously re-read positions only from
  `item_ids`/`locations` and ignored statuses/bins/ABC and plan filters, so a plan-generated CYCLE count snapshotted
  every tenant position. `_resolve_scope_positions` is now shared by create/generate/start: plan scopes persist
  `filters`, `item_ids`, `include_zero_qty`, `max_lines`; manual scopes honor items/locations/statuses/bins/abc.
  `LOCATION`, `STATUS`, `ITEM`, `BIN`, `ITEM_CATEGORY` filter semantics now apply at Start as well as Generate.

### Approval gate
* `_assert_positive_result` aggregates **non-zero** variance per ledger balance key
  `(item, location, inventory_status, ownership, lot, serial)` (bin lines sum onto the aggregate balance), reads the
  **current** ON_HAND balance and rejects `current + variance <= 0`. Lines with `variance == 0` (and keys whose
  non-zero line deltas net to zero) are skipped: they post no adjustment, so they do not "result" in zero/negative
  inventory (D-05 zero-variance promise; review 11 M2). It runs in `approve` before
  `complete_count_request`/count update, and again in `post_variance`; a blocked approval leaves the approval
  request PENDING, the count PENDING_REVIEW, no ledger transaction and stock unchanged.
* The rule is deliberately stricter than the tenant negative-inventory policy: zero resulting on-hand is blocked even
  if the ledger policy is `ALLOW`/`WARN` (NetSuite "cannot approve a count that results in zero or negative inventory",
  D-05). This is a policy choice, not the ledger `BLOCK` check.

### Posting split (`post_variance`)
* **OWNED:** one `T-20` per count containing all owned non-zero variance lines (signed `qty = counted − snapshot`),
  `movement_type=COUNT_VARIANCE`, `ownership=OWNED`, `qty_class=ON_HAND`. Zero-variance owned lines are skipped.
* **CONSIGNED:** one `T-23` per count containing all consigned non-zero variance lines, `movement_type=CONSIGNED_ADJUST`,
  `ownership=CONSIGNED`, `qty_class=ON_HAND`, `source_doc_type=INVENTORY_COUNT`, `source_doc_id=<count>` (DATA-MODEL
  T-23 allows a count as the consigned-adjustment source), posted through `PostingPort.post_consigned_adjustment`
  — never through `post_count_variance`/T-20.
* **Zero variance:** no T-20 and no T-23; count → POSTED with `posted_transaction_id = NULL`; `count.variance_posted`
  emitted with `zero_variance=true`, `inventory_transaction_id=null`, `line_count=0`.
* **Mixed count:** one T-20 + one T-23 in the same request transaction, wrapped in a nested savepoint so a failure of
  the second posting rolls the first back. `inventory_count.posted_transaction_id` is the T-20 (primary); the T-23 is
  linked with `platform.document_link` (`link_type=INVENTORY_COUNT_CONSIGNED_ADJUSTMENT`; owned link stays
  `INVENTORY_COUNT_VARIANCE`), recorded in `count.variance_posted` (`posting_types`, `adjustments`,
  `consigned_inventory_transaction_id`) and discoverable via `inventory_transaction.source_doc_type/source_doc_id`.
* **Consigned-only count:** `posted_transaction_id` is the T-23 transaction id; no T-20 is created.
* Both org paths keep `count.variance_posted`; `count.approved` remains unchanged.
* Both entry points — auto-post inside `approve` (`counts.post_on_approve=true` default) and the separate
  `POST /inventory-counts/{id}/post` when auto-post is disabled — go through the same `post_variance` split
  (tested: `test_separate_post_path_with_auto_post_disabled_posts_t20_and_t23`).
* Rationale for signed-lines shape: one T-20 with signed lines is the documented repo simplification of NetSuite's
  "up to two adjustments" (D-05); T-23 is the consigned adjustment path required by D-15/INV-23.

### Reject / recount / recalculate
* Reject (`recalc_snapshot` true or false) → REJECTED with `count_round+1`; `recount` accepts REJECTED → COUNTING,
  appends `inventory_count_recount` attempts, then submit/approve works from the (possibly recalculated) snapshot.
* With `recalc_snapshot=true`, a new snapshot revision is appended from current ON_HAND positions; each new row's
  `recalculated_from_id` is the previous revision of the same position; lines get the new `snapshot_qty`; the old
  revision is retained (immutability trigger untouched). `assert_snapshot_consistency` then passes.
* No public cancel: `CANCELLED` only via internal `stale_cleanup` for stale DRAFT rows (extension per D-12); started
  counts are never cancelled by it.

## Files changed (this task)

| File | Change |
|---|---|
| `app/modules/counts/engine.py` | `POSITION_QTY_CLASS`; `CountPosition.qty_class` + UoM validation; snapshot `uom_id`/`qty_class`; `assert_postable_consigned_lines`; T-20 consigned guard + `qty_class`; `build_t23_movements` / `build_t23_command`; consistency checks for UoM/qty_class |
| `app/modules/counts/repository.py` | ON_HAND-only paginated `load_positions` (+ UoM resolution/`COUNT_UOM_MISSING`), `post_consigned_variance` (T-23 via `PostingPort`), `document_links(link_type=...)` |
| `app/modules/counts/service.py` | shared `_resolve_scope_positions` (create/generate/start scope fidelity); snapshot consistency in submit/approve/post/recalc; `_assert_positive_result` approval/posting guard; `_plan_posting` T-20/T-23 split; zero-variance event; mixed-count savepoint + links; per-position recalculation revision |
| `app/modules/counts/errors.py` | `CountResultNotPositive` (`COUNT_RESULT_NOT_POSITIVE`, 409) |
| `app/tests/integration/counts/conftest.py` | `seed_balance(qty_class=...)`; `_seed_location_status(is_default=...)` |
| `app/tests/integration/counts/test_counts_api.py` | replaced old consigned-prohibited test with T-23 routing test (see above) |
| `app/tests/integration/counts/test_counts_phase3.py` | **new**: 19 acceptance tests (snapshot/UoM/IN_TRANSIT, T-20, zero variance incl. depleted zero-position, 0031, guards, reject/recount/recalc, drift, consigned T-23 mixed/only/zero, separate `/post` path with auto-post disabled, CYCLE plan scope, manual CYCLE, cancel/stale cleanup) |
| `app/tests/unit/counts/test_counts_phase3_units.py` | **new**: 8 unit tests (snapshot values, T-23 shape, T-20 guard, postability, consistency) |
| `inventory-data-model/phase3/counts.md` | this report |

No changes were made by this task to `app/modules/inventory_ledger/**`, migrations, contracts, design, or broad docs.
`app/modules/consigned/**` needed **no code change**: T-23 is reached through the existing `PostingPort` and the count
serves as its source document (see residual 2 for the consigned transfer/event extension boundary). Pre-existing
working-tree edits in `counts/tables.py`, `api/routers/counts/router.py`, `api/schemas/counts.py`,
`consigned/tables.py` came from Phase 0–2, not this task.

## Tests / evidence (disposable Postgres only)

**Disposable DB (removed afterwards):** Docker container **`p3-counts-pg`** (`postgres:18.7-alpine`), host
**`127.0.0.1:55441`** → container `5432`, database **`inventory_test`**, user/password `inventory`/`inventory`.
Created fresh, migrated with
`DATABASE_URL=postgresql+asyncpg://inventory:inventory@127.0.0.1:55441/inventory_test python -m alembic -c alembic.ini upgrade head`;
at the time of the counts run the head was **`0037_transfer_stage_links`** (started at 0036/Phase 2 head, then upgraded
to current head after `p3-ledger` added 0037). Test env:
`TEST_DB_PROFILE=url TEST_DATABASE_URL=postgresql+asyncpg://inventory:inventory@127.0.0.1:55441/inventory_test`.
The container was **removed** after the final run (`docker rm -f p3-counts-pg`); no production DB or `inv-s0-gate`
was touched.

| Command | Result |
|---|---|
| `pytest app/tests/unit/counts app/tests/integration/counts app/tests/unit/consigned app/tests/integration/consigned -q` (at 0037) | **74 passed** after the M2 fix (counts unit 22, counts integration 42, consigned unit 2, consigned integration 8); baseline before changes was 47 passed |
| `pytest app/tests/invariants app/tests/contracts/test_fs07_provider_contract.py app/tests/contracts/test_fs11_provider_contract.py app/tests/unit/test_pagination_services.py -q` | **152 passed, 1 skipped** (153 collected) at 0037 |
| `pytest app/tests/integration/platform_integrations/test_r5_must_fixes.py app/tests/integration/platform_integrations/test_mcp.py -q` | **16 passed** |
| `python app/contracts/counts/build_from_app.py --check` and `.../consigned/build_from_app.py --check` | exit 0 (no drift) |
| `python -m ruff check` on counts/consigned modules + counts/consigned tests | All checks passed |
| Full `pytest app/tests/integration -n 0 -q` (run at 0036, before the 0037 upgrade) | **No counts/consigned failures.** 16 pre-existing/unrelated failures remain outside this workstream: transfer-order flow (7, `p3-ledger` in progress), item-master costing methods (2, `p3-costing`), platform admin/attachments/finance-reference/outbox-jobs (6), reporting available-to-build (1) — outbox partition-boundary + validation-expectation classes already noted in Phase 2. Not fixed/claimed here. |
| Full `pytest app/tests/unit -q` | 1 unrelated failure: `app/tests/unit/tools/test_inventory_baseline.py::test_discover_repo_alembic_head_real_and_synthetic` expects head `0036_` but `p3-ledger` added `0037_transfer_stage_links` (tool/test owner outside counts scope). |

C-13 coverage (all asserted on real rows in `test_counts_phase3.py`): snapshot `uom_id` non-null + `qty_class=ON_HAND`;
no IN_TRANSIT snapshot/line; line snapshot = latest revision; T-20 lines = owned counted−snapshot per line;
consigned T-23 lines = consigned counted−snapshot, no consigned T-20 line; zero-variance POSTED count NULL txn;
owned zero-variance-only count POSTED NULL txn; approval guard on zero and on stale-snapshot negative; reject/recalc
per-position revision link; start scope filtered to plan LOCATION.

## Residual / risks (honest, not faked)

1. **One `posted_transaction_id` column for mixed counts.** A count with both owned and consigned non-zero variance
   posts two transactions (T-20 + T-23). `inventory_count.posted_transaction_id` holds the T-20 (owned primary); the
   T-23 is linked via `platform.document_link` (`INVENTORY_COUNT_CONSIGNED_ADJUSTMENT`), the `count.variance_posted`
   payload and `inventory_transaction.source_doc_type/source_doc_id`. `CountOut`/`CountActionOut` have no secondary
   txn field and adding one would need a contract change (out of scope). Consigned-only counts put the T-23 id in
   `posted_transaction_id`. Follow-up if the API must expose both ids: add a contracts-approved action field / link
   read.
2. **Count-sourced T-23 does not create consignment-domain artifacts.** It is a direct `PostingPort.post_consigned_adjustment`
   with `source_doc_type=INVENTORY_COUNT` (allowed by DATA-MODEL T-23); it does **not** create a
   `consignment_ownership_transfer` ADJUST document, a `consigned.adjusted` outbox event or `CONSADJ` finance
   intents — those are produced by `ConsignedService.post_transfer` for transfer-originated adjustments, whose event
   schema requires `transfer_id`/`agreement_id` that a count does not have. Counts emits `count.variance_posted`
   (with `posting_types`/`adjustments`/`consigned_inventory_transaction_id`). If consigned reporting/GL intents must
   include count-sourced adjustments, extend the consigned event/finance-intent contract and add a hook.
3. **RESOLVED (task-31 baseline refresh; re-verified at 0040).** Phase 0 baseline probes CNT-03/CNT-04 are
   **not** mis-scoped any more: CNT-03 flags only a non-cancelled line with non-zero snapshot at a position that has
   non-zero IN_TRANSIT and **no ON_HAND balance row at all**; CNT-04 accepts a T-23 for consigned-only variance (and
   T-20 for OWNED). See `baseline.md` and the `app/tests/unit/tools/test_inventory_baseline*.py` DB regressions.
4. **Group-average prohibition kept.** `assert_postable_lines`/`assert_postable_consigned_lines` still reject
   GROUP_AVERAGE positions from count variance (existing DM-CNT-06 "worksheet" prohibition, now also on T-23). Not
   changed; NetSuite's wording is worksheet-specific and this may deserve a later decision.
5. **Snapshot revision identity** remains `snapshot_at`-based (no revision column; migration out of scope). New
   revisions are monotonically later than prior ones, and `recalculated_from_id` is now per position; the returned
   `snapshot_revision` is the count of distinct `snapshot_at` values.
6. **Plan filter coverage.** Scope fidelity now honors `LOCATION`/`STATUS`/`ITEM`/`BIN`/`ITEM_CATEGORY` filters at
   Start; `ABC_CLASS` still cannot match (no `abc_class` column in item master; engine intentionally ignores an
   unmapped ABC include) and `ZONE` remains a no-op/full-include as before this task (repository zone resolution was
   never implemented). Not worsened; documented residual.
7. **`CNT-03`-adjacent**: `load_positions` still loads zero-qty balance rows and relies on `select_positions` for the
   `include_zero_qty` policy for plan counts; manual counts keep their pre-existing behaviour of including zero-balance
   rows. `counts.post_on_approve` default `True` (approve auto-posts; `/post` only when disabled) is unchanged.
8. **No public cancel** is an intentional extension; `CANCELLED` stays reachable only through internal DRAFT cleanup and
   old rows remain readable. If a user-facing cancel is later required it must be labelled a repo extension (NetSuite
   has no documented cancel).

## Addendum — review 11 MAJOR-2 fix (2026-12-24, task-28)

**Finding (review 11 M2).** `_assert_positive_result` applied `current + variance <= 0` to every counted line,
including a zero-variance line at an already depleted position (`snapshot 0`, `counted 0`, current ON_HAND 0,
`variance 0`) → `409 COUNT_RESULT_NOT_POSITIVE`. Zero-qty balance rows are in manual count scope, so a truthful zero
count could never finish POSTED, contradicting D-05's zero-variance POSTED promise. Reproduced independently by the
reviewer (`variance_qty=0`, `current=0`, `resulting=0`).

**Fix (option a from the review).** `_assert_positive_result` now skips lines with `variance == 0` before building the
guarded balance-key deltas; keys whose non-zero line deltas net to zero are skipped too. Only positions with a **net
non-zero count variance** are guarded: `current on-hand + net variance <= 0` still raises `409
COUNT_RESULT_NOT_POSITIVE` with per-position details. The `uncounted` / empty-lines checks and both call sites
(`approve` before approval-request completion/status writes, and `post_variance` for the separate `/post` path) are
unchanged. Zero-variance counts therefore post no T-20/T-23 and finish `POSTED` with `posted_transaction_id = NULL`
and `count.variance_posted` (`zero_variance=true`).

**Regression tests added** (`app/tests/integration/counts/test_counts_phase3.py`; now 19 tests in the file):
* `test_zero_position_zero_variance_count_finishes_posted_with_null_txn` — ON_HAND depleted to 0, count starts with
  one snapshot-0 line (zero-qty rows stay in manual scope), counted 0 → approve 200 / POSTED / NULL txn / no
  `inventory_transaction` / balance stays 0 / `count.variance_posted` `zero_variance=true`.
* `test_zero_position_zero_variance_allowed_on_separate_post_path` — `counts.post_on_approve=false`: approve 200
  APPROVED, then `POST /post` 200 POSTED / NULL txn (proves the `/post` guard call site also skips zero variance).
* `test_nonzero_negative_result_still_blocked_on_zero_onhand` — snapshot 10, counted 3 (variance −7), current ON_HAND
  moved to 0 → approve 409 `COUNT_RESULT_NOT_POSITIVE`, details current 0 / variance −7 / resulting −7, count stays
  PENDING_REVIEW, no txn, balance stays 0.
* Existing nonzero guards were kept and still pass: `test_approval_blocks_zero_result_without_partial_state`
  (10 → 0, resulting 0), `test_approval_blocks_negative_result_when_balance_moved_after_snapshot` (current 2 +
  variance −5 = −3).

**Re-run evidence (fresh disposable Postgres; container removed).** Container **`p3-counts-fix-pg`**
(`postgres:18.7-alpine`), host **`127.0.0.1:55442`** → `5432`, db `inventory_test`, `inventory`/`inventory`, fresh
`alembic upgrade head` → **`0037_transfer_stage_links`** (head), removed afterwards with `docker rm -f p3-counts-fix-pg`.
`inv-s0-gate` untouched; no production DB; no commit.

| Command (at 0037, `TEST_DB_PROFILE=url TEST_DATABASE_URL=postgresql+asyncpg://inventory:inventory@127.0.0.1:55442/inventory_test`) | Result |
|---|---|
| `pytest app/tests/unit/counts app/tests/integration/counts app/tests/unit/consigned app/tests/integration/consigned -q` | **74 passed** (was 71 before the 3 regression tests) |
| `pytest app/tests/invariants app/tests/contracts/test_fs07_provider_contract.py app/tests/contracts/test_fs11_provider_contract.py app/tests/unit/test_pagination_services.py -q` | **152 passed, 1 skipped** (153 collected) |
| `pytest app/tests/integration/platform_integrations/test_r5_must_fixes.py app/tests/integration/platform_integrations/test_mcp.py -q` | **16 passed** |
| `python -m ruff check` on counts/consigned modules + counts/consigned tests | All checks passed |

**Residual after fix.** M2 is resolved. The guard is now intentionally "net non-zero variance only": a zero-variance
count on any current on-hand (including 0) is accepted; a count whose net variance would leave the position at zero
or below is still blocked at approval and at `/post`. The earlier residuals (single `posted_transaction_id` for mixed
counts, count-sourced T-23 not creating consignment transfer/event/finance intents, mis-scoped baseline probes
CNT-03/CNT-04, group-average exclusion, `snapshot_at`-based revision identity, ABC/ZONE filter limits, no public
cancel) are unchanged.
