# 11a — Post-fix verification of review-11 MAJOR-1..MAJOR-5 (task-27 / task-28)

**Reviewer:** `p3-reviewer` (task-29; same independent reviewer as review 11, not an author of the fixes)
**Date:** 2026-12-24 (America/New_York)
**Repository:** `/Users/jokubo/Documents/hive/scm_suite`, `main` @ `8058075` + uncommitted Phase 0/1/2/3 tree
**Scope:** focused, adversarial re-verification of the fixes for review 11
([`11-phase3-review.md`](11-phase3-review.md)): **M1/M3/M4/M5** by `p3-ledger` (task-27) and **M2** by `p3-counts`
(task-28). Re-ran independent probes on disposable Postgres, reviewed the code and the new/changed tests for
strength, checked contract/schema drift, and re-checked whether **BLOCKER-1** (Phase 3 exit) is still open.
**Write scope:** I wrote only this file. I did not fix anything; no commit/push, no production DB, `inv-s0-gate`
untouched. Disposable container `inv-p3rev2-pg-2026` (`postgres:17-alpine`, `127.0.0.1:55461`, DB
`inventory_test`) was created and removed afterwards.

---

## 0. Verdict

**Fixes accepted: 5/5 review-11 MAJORs are resolved.** **BLOCKER-1 remains open** (not part of task-27/28), so
**Phase 3 exit is STILL NOT MET**. No new MAJOR/BLOCKER was found; two new MINOR observations are recorded for
decision/follow-up (R1, R2); the 11 review-11 MINORs are unchanged.

| Level | Count | Summary |
|---|---:|---|
| BLOCKER | **1 (open, unchanged)** | BLOCKER-1 — imports R-01/R-08/D-10 still POSTED without a real transaction; M-23/C-20 fiscal period and M-18/C-08 serial not implemented; C-02b/C-04/C-05/C-17 gates and legacy repair/rebuild/full-copy evidence absent. Verified unchanged in this tree (see §4). |
| MAJOR | **0 open (5/5 resolved)** | M1 backordered fulfil after restock + replay: **resolved**; M2 zero-on-hand zero-variance count + nonzero negative block: **resolved**; M3 balance/availability backordered: **resolved**; M4 0037 dirty DESTINATION→EXW destination holder (+ downgrade/re-upgrade): **resolved**; M5 reconcile job qty_class + FULL JOIN/missing balances: **resolved**. Evidence in §1. |
| MINOR | **2 new + 11 prior** | **R1** (new, decision): under-restocked backorder fulfilment can leave the remaining commitment over-allocated (allocations > on-hand) and `qty_backordered` under-reported until `reallocate`; **R2** (new, pre-existing job arm): `availability_mismatch` in the reconcile job still false-positives on policy-allowed `COMPLETE` backorders; review-11 MINOR-1..11 unchanged (baseline tool/model, CNT-03/04 probes, unowned value_base/lot/serial, doc staleness, etc.). |

The reported M1/M2/M3/M4/M5 defects are genuinely fixed — I reproduced the before/after on real Postgres, confirmed
the new tests are strong and non-tautological, and confirmed the prior test expectations were retained. The
remaining BLOCKER is the Phase 3 exit scope that was never in tasks 22–25/27–28.

---

## 1. MAJOR-by-MAJOR verification

### M1 — Backordered commitment fulfilment after restock without `reallocate` — **RESOLVED (with one edge, R1)**

**Fix reviewed.**
- `post_fulfillment` now resolves a replay **before** any validation/top-up/consume (`documents.py:2229-2244`) and
  tops up backordered allocations against the **pre-posting** on-hand before `ledger.post` T-12
  (`:2336-2347`, T-12 at `:2349-2359`, consume at `:2363`).
- `_consume_commitment_row` (`:627`) now tops up opportunistically, releases `min(qty, allocated)` units with
  `strict=False` (`:664-681`), and consumes any still-unallocated remainder from the backorder instead of raising a
  false "allocation is short" 409. It still rejects `qty > outstanding` (422) and terminal commitments (409).

**Independent probe (same scenario as review 11, throw-away test on real Postgres).** 5 on-hand; `AVAILABLE` commit
4 (priority 100); `COMPLETE` commit 4 (priority 1 → 1 allocated / 3 backordered); post 3 more stock (on-hand 8);
`POST /fulfillments` for the high-priority commitment qty 4 **without** `reallocate`:

```
review-11: HIGH BEFORE {ACTIVE, committed 4, allocated 1, backordered 3}; on_hand 8, committed 8
POST /fulfillments -> 409 "commitment allocation is short by 3.000000000000"   (before fix)
now:       FULFIL STATUS: 201  {"transaction_id": "...", "fulfilled_qty": "4", "backordered_qty": "0"}
           HIGH AFTER: status FULFILLED, qty_fulfilled 4, qty_backordered 0, released_qty 0
           on_hand 4, committed 4, backordered 0
```

**Replay probe.** Same fulfilment key twice: both return 201 with the **same** `transaction_id`; commitment
`qty_fulfilled = 4` (not 8), `FULFILLED`; 1 T-12 transaction; 0 active allocations; on-hand 4, committed 4. The old
code could not have done this safely, so the replay guard is meaningful.

**New tests (strong, not weakened; `test_commitments_allocation.py` now 9 tests, was 6):**
- `test_backordered_commitment_fulfilled_after_restock_without_reallocate` (`:470`) — exact review scenario; asserts
  201, FULFILLED, active allocations empty, low priority still ACTIVE/allocated 4, balance 4/4, backordered 0, and a
  terminal second fulfil → 409.
- `test_partially_released_backordered_commitment_fulfils_after_restock` (`:558`) — release 1, backorder 3, restock 3,
  fulfil 3; asserts terminal `RELEASED` (1 released + 3 fulfilled), allocations, balance 5/4.
- `test_fulfilment_idempotent_replay_does_not_double_consume` (`:313`) — replay of partial and completing
  fulfilments; asserts same T-12, qty_fulfilled 2 then 6, allocations 4 then 0, balance 8 then 4.
- Existing 6 tests retained (including explicit `reallocate` + completeness), with new backordered-projection
  assertions appended.

**Residual edge (new R1, see §2).** If the restock is **smaller than the backorder** and the user fulfils more than
the free stock covers (on-hand 6, low reserved 4, high COMPLETE 4 with 1 allocated/3 backordered, restock 1, fulfil
high 4), the fulfilment now succeeds (201) but leaves low `committed 4 / active allocations 4` against `on_hand 2`
and `qty_backordered 0` — an over-allocated state until `reallocate`. This is a consequence of "consume the
unallocated remainder straight from the backorder"; it is not the reported false-409 and is recoverable by
`reallocate`. It is not covered by the new tests. **Decision required** (accept as documented semantics / restrict
fulfil qty / re-derive remaining allocations after a backorder fulfilment).

### M2 — Zero-variance count on a current zero ON_HAND position blocked — **RESOLVED**

**Fix reviewed.** `_assert_positive_result` (`counts/service.py:784-850+`) now skips lines with `variance == ZERO`
**before** building guarded deltas (`:808-812`) and skips balance keys whose non-zero deltas cancel to zero
(`:834-836`); only positions with a net non-zero variance are checked against `current + variance <= 0`
(`:841-846`). The uncounted/empty-lines checks and both call sites (`approve`, `post_variance`) are unchanged.

**Independent probes (counts API, `seeded` world, ITEM_A ON_HAND set to 0, balance row retained).**

```
snapshot 0 / counted 0 (variance 0):  review-11 -> 409 COUNT_RESULT_NOT_POSITIVE (current 0, variance 0, resulting 0)
                                      now       -> approve 200, ON_HAND 0 (POSTED, NULL txn; test asserts no txn + event)
snapshot 10 / counted 3 (variance -7), current ON_HAND moved to 0:
                                      now       -> 409 COUNT_RESULT_NOT_POSITIVE
                                                   current_on_hand 0, variance_qty -7, resulting_on_hand -7;
                                                   count stays PENDING_REVIEW, no txn, balance 0
```

**New tests (strong; `test_counts_phase3.py` now 19 tests, was 16):**
- `test_zero_position_zero_variance_count_finishes_posted_with_null_txn` (`:297`) — deplete to 0, start (snapshot-0
  line still in manual scope), counted 0 → 200 POSTED, NULL txn, no `inventory_transaction`, balance 0,
  `count.variance_posted.zero_variance=true`.
- `test_zero_position_zero_variance_allowed_on_separate_post_path` (`:329`) — `post_on_approve=false`; approve
  APPROVED, then `POST /post` → 200 POSTED NULL txn (proves both guard call sites).
- `test_nonzero_negative_result_still_blocked_on_zero_onhand` (`:452`) — snapshot 10, counted 3, current 0 → 409
  with exact current/variance/resulting values, PENDING_REVIEW, no txn, balance 0.
- Prior nonzero guards retained and passing: `test_approval_blocks_zero_result_without_partial_state` (10 → 0) and
  `test_approval_blocks_negative_result_when_balance_moved_after_snapshot` (2 + −5 = −3). No assertion removed.

The `counts.md` addendum (lines 173-220) matches the code and the tests. No residual on M2 itself (the pre-existing
counts residuals in review-11 MINOR-10 are unchanged).

### M3 — `inventory_balance.qty_backordered` / `AvailabilityOut.backordered` placeholder — **RESOLVED**

**Fix reviewed.** `_sync_balance_committed` (`documents.py:124-166`) now derives both projections from outstanding
commitments at the `(item, location, status, ownership)` key:
`qty_committed = Σ GREATEST(committed−fulfilled−released, 0)` and `qty_backordered = Σ qty_backordered`
(`ACTIVE`/`PARTIALLY_FULFILLED`), writing both on UPDATE (`:143-150`) and insert/upsert (`:157-164`). Every
commit/release/fulfil/reallocate path already calls it; `availability_summary` (`service.py:798-804`) and
`BalanceOut.qty_backordered` now read real values.

**Independent probe** (5 on-hand, `COMPLETE` commit 10 → 5 allocated / 5 backordered):

```
COMMITMENT: qty_committed 10, qty_allocated 5, qty_backordered 5
GET /inventory/availability -> {on_hand: 5, committed: 10, available: 0, backordered: 5}   (was 0)
GET /inventory/balances     -> qty_backordered: 5                                        (was 0)
```

**Tests.** `test_complete_mode_backorders_and_reallocate_moves_allocations` (`test_commitments_allocation.py:351`)
now asserts balance `qty_backordered=3` and availability `backordered=3` before/after reallocate/restock;
`test_backordered_commitment_fulfilled_after_restock_without_reallocate` asserts balance and availability
`backordered=0` after fulfilment; the C-06 gate (`test_phase3_c06_c07_c09_c18.py:167-217`) now selects balance
`qty_backordered`, asserts it equals `Σ commitment.qty_backordered`, asserts it is >0 in the mixed fixture, and
asserts availability `backordered` equals the balance sum. Strong and non-tautological.

**Doc note.** As documented in `transfers-commitments.md` §7, `qty_backordered` mirrors the commitment rows and is not
refreshed merely by a restock; it changes on reallocate / the fulfilment top-up. That semantics is acceptable and
was confirmed in the M1 probes.

### M4 — `0037` dirty upgrade legacy `DESTINATION` mis-mapped — **RESOLVED**

**Fix reviewed.** The in-transit back-fill now maps `o.in_transit_ownership IN ('EXW','DESTINATION') → 'EXW'` and
holder `to_location_id` (`0037_transfer_stage_links.py:306-324`), while the header canonicalisation still maps
`DESTINATION→EXW` (`:326-331`); `SOURCE`/`DAP` → `DAP` at source.

**Independent probe** (fresh head → `downgrade 0036` → seed **two** legacy orders: `DESTINATION` and `SOURCE`, each
with whole in-transit line + projection → `upgrade head` → `downgrade 0036` → `upgrade head`):

```
AFTER UPGRADE:      header DEST: EXW | proj DEST: EXW holder==to: True
                    header SRC:  DAP | proj SRC:  DAP holder==from: True
AFTER DOWNGRADE:    header DEST: DESTINATION | header SRC: SOURCE | new cols: 0
AFTER RE-UPGRADE:   header DEST: EXW | proj DEST: EXW holder==to: True
                    header SRC:  DAP | proj SRC:  DAP holder==from: True
M4 PROBE PASS
```

(review-11 result was header EXW / projection DAP / holder=source for `DESTINATION`). The downgrade still restores
`DESTINATION`/`SOURCE` and re-upgrade back-fills correctly again.

**Tests (strong).** `test_0037_transfer_stage_links.py::test_dirty_0036_preflight_backfill_downgrade_and_reupgrade`
now seeds a second `DESTINATION` order (`:498-521`) and asserts after upgrade: header `EXW`, projection `EXW`,
`holder_location_id == dest` (`:582-593`); after downgrade header `DESTINATION` (`:637-639`); after re-upgrade
projection `EXW` at destination again (`:662-668`). The `SOURCE→DAP` assertions are retained. No preflight change
needed; the fallback for any other value is still `DAP` (preflight blocks unknown values).

### M5 — `ledger.reconcile_balances_job` false mismatches under IN_TRANSIT / missing balances invisible — **RESOLVED**

**Fix reviewed.** `app/core/jobs/handlers.py:174-240`: `detail_totals` now includes `l.qty_class` and physical lines
only (`l.qty_base <> 0`), grouped by the full key; the comparison is a **FULL JOIN** (`:201`) with both arms —
`b.id IS NULL AND COALESCE(d.detail_qty,0) <> 0` (missing) and
`b.id IS NOT NULL AND b.qty_on_hand IS DISTINCT FROM COALESCE(d.detail_qty,0)` (mismatch) — filtered by
`COALESCE(b.tenant_id, d.tenant_id) = :tenant`. Result adds `missing_balances` and `mismatched_balances`, with
`detail_balance_mismatch = missing + mismatched`.

**Independent probe calling the real job** (DAP TO: 10 on-hand → 6 in transit; source ON_HAND 4 / source IN_TRANSIT 6):

```
BALANCES: [('IN_TRANSIT','6'), ('ON_HAND','4')]
CLEAN JOB:         {detail_balance_mismatch: 0, missing_balances: 0, mismatched_balances: 0, ...}
delete IN_TRANSIT balance row -> {detail_balance_mismatch: 1, missing_balances: 1, mismatched_balances: 0}
corrupt ON_HAND to 3         -> {detail_balance_mismatch: 2, missing_balances: 1, mismatched_balances: 1}
```

(review-11 old job returned 2 mismatches on the clean state). The missing arm is genuinely exercised.

**Tests (strong).** New `test_reconcile_balances_job.py` (`:44`, 1 test) uses the real handler and asserts: clean DAP
ON_HAND+IN_TRANSIT state → 0/0/0; detail-only position at a fresh location → `missing=1`; matching balance row →
clean; corrupt balance → `mismatched=1`; receipt (IN_TRANSIT nets 0) → clean; deleting destination ON_HAND → `missing=1`.
`app/tests/invariants/test_balance_equals_sum_lines.py` (1 test, rewritten) now uses the same C-03 detail-grain +
`qty_class` + FULL JOIN oracle and a DAP ON_HAND/IN_TRANSIT fixture plus a full-join missing-balance probe — strictly
stronger than the old line-grain LEFT JOIN. `test_worker.py` asserts the new keys and all-zero result on an empty
tenant. C-06 gate/C-09 fixture are unaffected and pass.

**New observation R2 (pre-existing, not caused by this fix; see §2).** The job's separate `availability_mismatch`
arm (`qty_on_hand <> qty_committed + qty_available`) is not policy-aware: on a legitimate `COMPLETE`-mode
backordered state (on-hand 5, committed 10, available 0, backordered 5) it reports `availability_mismatch = 1`.
The M5 detail-mismatch arms are correct; only that older metric needs a backorder-aware formula or a documented
exception.

---

## 2. New observations / residual after the fixes

**R1 (MINOR — decision/follow-up; M1 edge): under-restocked backorder fulfilment leaves the remaining commitment
over-allocated until `reallocate`.**
Repro: 5 on-hand; `AVAILABLE` commit 4 (low); `COMPLETE` commit 4 (high, priority 1 → 1 allocated/3 backordered);
restock **1** (on-hand 6); fulfil high qty 4 → **201**:

```
BALANCE AFTER: on_hand 2, qty_committed 4, qty_backordered 0, qty_available 0
LOW:  status ACTIVE, committed 4, fulfilled 0, backordered 0, active allocations 4   (> on-hand 2)
HIGH: status FULFILLED, fulfilled 4, backordered 0, active allocations 0
backordered commitment rows at key: 0
reconcile job: availability_mismatch 1 (detail arms 0)
POST /inventory/commitments/reallocate -> allocated 2, backordered 2  (recovers: LOW allocated 2 / backordered 2)
```

The fix intentionally allows a backorder to be consumed when `qty ≤ outstanding` and the T-12 itself succeeds, so
the reported false-409 is gone; but in this under-restocked case the higher-priority backorder is fulfilled partly
from stock reserved by the lower-priority commitment, and the low commitment's allocation/backordered projection is
not re-derived. The balance then shows committed > on-hand with no backordered commitment (the C-06 fixture's
`committed <= on_hand or backordered_commitments > 0` assertion would fail), active allocations exceed on-hand, and
`qty_backordered` under-reports until `reallocate`. **Options:** (a) restrict fulfilment top-up to free stock and
recompute/de-backorder other commitments (or auto-reallocate the key) after the T-12; (b) document this as accepted
"reallocate after stock changes" semantics and add a regression test + C-06 gate condition; (c) treat fulfilment
qty above allocated+free as a validation error when other commitments would be left uncovered. Not a corruption —
historical T-12 is correct and `reallocate` recovers the projection — so I rank it MINOR/decision, not a reopening
of M1.

**R2 (MINOR — pre-existing job arm): `availability_mismatch` flags policy-allowed backorders.** On a valid
`COMPLETE` state (on-hand 5, committed 10, available 0, backordered 5), the M5 job returns
`availability_mismatch: 1` because it assumes committed ≤ on-hand. Detail/missing/mismatch arms are 0. This was
present before task-27 and is not part of the M5 fix; fix the metric to accept `committed <= on_hand` unless a
backordered commitment exists (mirroring the C-06 policy in `test_phase3_c06...`), or label it a warning.

**Review-11 MINORs unchanged:** baseline tool/model 86 tables/294 FKs/43 migration-only vs head 87/299/44 (opt-in
baseline integration still fails; `tools/inventory_baseline.py:80,84` untouched), CNT-03/CNT-04 baseline probes,
unowned `inventory_balance.value_base`/lot/serial projections, zero-residual WIP close / CLOSE header-only / T-19
COGS-only, `released_at` conflation, C-09(c) holder interpretation, costing grain/effective-date/single-ACTIVE
limits, counts secondary T-23 / consignment artifacts / commit idempotency, stale STATUS/model pack docs.
`inventory-data-model/STATUS.md:3` still says "Phase 3 not started".

---

## 3. Test-integrity review

All changed/new tests were inspected and run. **No existing test was removed or weakened; new assertions are
DB/state-level and non-tautological.**

| File | Change | Assessment |
|---|---|---|
| `test_commitments_allocation.py` | 6 → **9** tests: + replay guard, + restock/no-reallocate, + partially-released backorder; backordered balance/availability assertions added to the reallocate test | **Strong/additive**; existing tests retained; exact review scenario asserted (201, FULFILLED, allocations, balance, terminal 409). |
| `test_reconcile_balances_job.py` (new) | Real job handler on a DAP fixture: clean / detail-only missing / corrupt mismatch / receipt / deleted destination balance | **Strong**; exercises both FULL JOIN arms and the old false-positive case. |
| `test_balance_equals_sum_lines.py` | Rewritten to C-03 detail grain + `qty_class` + FULL JOIN; DAP ON_HAND+IN_TRANSIT fixture; missing-balance probe; committed≥0 retained | **Stronger** than the old line-grain oracle; no weakening. |
| `test_worker.py` | Asserts `missing_balances`/`mismatched_balances` keys and zero result for the reconcile sweep | Additive. |
| `test_phase3_c06_c07_c09_c18.py` | Balance `qty_backordered` == Σ commitment backordered, >0 in fixture; availability backordered == balance sum; existing C-06/C-07/C-09/C-18 assertions retained | Additive/stronger. |
| `test_0037_transfer_stage_links.py` | Dirty path adds second legacy `DESTINATION` order; asserts EXW+destination holder after upgrade, `DESTINATION` after downgrade, EXW again after re-upgrade; SOURCE path retained | Strong; covers exactly the review-11 dirty bug. |
| `test_counts_phase3.py` | 16 → **19** tests: zero-position zero-variance (auto + separate `/post`), nonzero negative on zero on-hand; old nonzero guards retained | **Strong/additive**; asserts POSTED/NULL txn/no txn/balance 0 and 409 details. |
| `counts.md` / `transfers-commitments.md` | Addenda §7 / M2 addendum describe fixes, tests and residuals | Consistent with code/tests; do not overclaim M1 edge/R2 or BLOCKER-1. |

No contract, schema, model or migration **DDL** change was made for these fixes (0037 change is data back-fill SQL
only; oracle still matches). No test in the already-passing migration/contract suites was relaxed.

---

## 4. BLOCKER-1 / Phase 3 exit re-check — **still open / still NOT MET**

Nothing in the task-27/28 changes touches the remaining Phase 3 scope. Re-verified in the current tree:

- **Imports (R-01/R-08/D-10, C-12):** `post_import` (`documents.py:2825-2890`) still calls `create_adjustment`
  (DRAFT only, `:949+`), then marks the row `status='POSTED'` (`:2868`) and batch `status='POSTED',
  success_count=posted` (`:2880`) with no row→transaction link / `import_batch_id` (M-21) and unchanged retry
  semantics. No import-posting test was added.
- **Fiscal period (M-23/C-20):** still no write of `fiscal_period_id`/`is_backdated`/`backdated_original_date`/
  `period_shifted` in the ledger/costing posting path (`grep` over `app/modules`; only the uncalled costing helper
  parameter remains). Closed-period rejection / backdated + reversal fixtures absent.
- **Serial projections (M-18/C-08):** still no write of `serial_number.current_bin_id` / history bin columns; no
  C-08 gate.
- **C-02b / C-04 / C-05 / C-17:** detail `value_base` still not allocated (C-02b report-only); no bin-conservation
  or lot-projection gates; no explicit C-17 gate.
- **No legacy data repair / rebuild / `audit.after` / full-copy evidence**; no posted-immutability triggers
  (deferred by plan).

The delivered MAJOR-fix scope is now clean on independent re-verification, but the Phase 3 acceptance framing
(`DECISIONS.md:89`: "no POSTED row without a real transaction, no orphan/unowned projection") is still not
satisfied. **Phase 3 exit remains NOT MET**; keep it open and assign imports/fiscal/serial/remaining gates +
repair/rebuild. (Review-11 MINOR-1 baseline tool/model & CNT-03/04 probes also remain lead-owned.)

---

## 5. Independent evidence / suites / contracts / hygiene

Container `inv-p3rev2-pg-2026` (`postgres:17-alpine`, `127.0.0.1:55461`, DB `inventory_test`, user/password
`inventory`/`inventory`); env `ENV=test TEST_DB_PROFILE=url
TEST_DATABASE_URL=postgresql+asyncpg://inventory:inventory@127.0.0.1:55461/inventory_test`; removed afterwards.

| Check | Result |
|---|---|
| Fresh `alembic upgrade head` | exit 0 → **`0037_transfer_stage_links`** |
| `tools/phase2_oracle.py --check` | **ORACLE MATCH** 288 tables / 864 FKs / 830 unique-PK / 561 checks / 1262 indexes / 48 costing + 3 default partitions; 57 partitions in `pg_inherits` |
| Targeted suites (`unit/inventory_ledger`, `integration/inventory_ledger`, `invariants`, `unit/core_services/jobs`, `unit/counts`, `integration/counts`) | **294 passed, 1 skipped, 0 failed** |
| Migrations + contracts + unit | **1118 passed, 1 skipped, 0 failed** (migrations 80 — includes 0037 dirty DESTINATION case; contracts 158; unit 880) |
| Full `app/tests/integration` | **497 passed, 7 failed, 4 skipped** — only the 7 known pre-existing unrelated failures (platform_admin 1, finance_reference 2, outbox_jobs 2, reporting ATB 1, attachments 1); no counts/ledger/costing/manufacturing/item-master failure (review-11 run was 489/8/4 with 7 new tests added and the xdist `CONFIGURATION_BUSY` flake now passing) |
| Contract freshness | `export_runtime_openapi.py --check` → current; `contracts.cli generate --check` → exit 0, `written: []`; `contracts.cli lint` → PASS errors=0 warnings=0 (16 FS / 21 contracts / **1273 ops / 994 paths** / 159 event schemas) |
| Contract/runtime hashes vs review-11 | **byte-identical**: runtime `900d383a…`, aggregate `7dd5f5c4…`, `contract-runtime-diff.json` `dc81fbbe…` → runtime **984 / 1262**, aggregate **994 / 1273**, scopes 1243+19 unchanged; no schema drift |
| Chain / manifests | chain guard `ok=true`, 37 revisions, tail 0037; parallel plan tasks=22 / migrations=37; feature sets 16/21/0 warnings |
| Independent probes | M1 201 + replay (1 T-12, qty_fulfilled 4); M1 under-restock edge (R1); M2 zero-on-hand 200 + nonzero −7 → 409; M3 availability/balance backordered 5; M4 upgrade/downgrade/re-upgrade DESTINATION→EXW@dest & SOURCE→DAP@source; M5 clean/missing/mismatch 0/1/1; R2 `availability_mismatch=1` on COMPLETE backorder |

**Hygiene:** `git rev-parse HEAD` = `8058075`; `git status --short` = 163 entries vs 160 at review 11 (new
`test_reconcile_balances_job.py` + fix edits; the model pack is untracked as a whole, so the new verification file
adds no entry); no commit/push. Only this file was written by me (probes/scratch under `/tmp`); container removed;
no production DB or `inv-s0-gate` touched. No files outside the fix scope were changed by this verification.

**Bottom line:** M1–M5 are fixed, independently reproduced and covered by strong tests; the fixes introduced no
contract/schema drift and no new test failures. Two MINOR observations remain for decision (R1 under-restock
backorder allocation edge; R2 pre-existing `availability_mismatch` false positive), and **BLOCKER-1 / Phase 3 exit
is still open**.
