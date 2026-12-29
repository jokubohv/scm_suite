# 13 — Final Phase 3 exit review: fiscal/C-20, C-02b, serial/C-08 (0039), 22-gate runner

**Reviewer:** `p3-reviewer` (task-37; independent of the Phase 3 coders, author of reviews 11/11a/12)
**Date:** 2026-12-24 (America/New_York)
**Repository:** `/Users/jokubo/Documents/hive/scm_suite`, `main` @ `8058075` + uncommitted Phase 0/1/2/3 tree
**Scope:** final independent review of the Phase 3B/exit work: fiscal period gate (`M-23`/`C-20`) + C-02b detail
value allocation ([`../phase3/fiscal-c02b.md`](../phase3/fiscal-c02b.md)), serial projections (`M-18`/`C-08`) +
migration `0039_serial_projection_writers` ([`../phase3/serial.md`](../phase3/serial.md)), the 22-gate runner
`tools/phase3_checks.py` ([`../phase3/gates.md`](../phase3/gates.md)), baseline/model at 0039
([`../phase3/baseline.md`](../phase3/baseline.md)), imports (review 12), contracts/regression, and an honest
Phase 3 exit assessment.
**Write scope:** I wrote only this file. No fixes; no commit/push, no production DB, `inv-s0-gate` untouched.
Disposable container `inv-p3exit-pg-2026` (`postgres:17-alpine`, `127.0.0.1:55463`, DB `inventory_test`) created and
removed afterwards.

---

## 0. Verdict

| Level | Count | Summary |
|---|---:|---|
| BLOCKER | **1 (exit gate only)** | **Phase 3 exit is NOT MET as literally framed.** Delivered code/gates are complete, but the DECISIONS exit conditions "no orphan/unowned projection" and "fresh full copy"/"scheduled job observed" are not literally satisfied: unowned projection columns remain (`inventory_balance.value_base`, lot `qty_committed`/`expiry_date`, serial `customer_ref`/`specific_cost`, `cost_variance.fiscal_period_id`, `cost_ledger_entry.period_shifted`, …); no full-copy/legacy repair was run (real-copy waived; legacy 0013 serial history not rewritten); no end-to-end scheduled-job run is evidenced; posted-immutability is still deferred. **Exit can be closed only with explicit waivers W1–W4 (§7.2); otherwise it remains open.** |
| MAJOR | **0** | No MAJOR defect found in the fiscal gate, C-02b allocation, 0039 serial writers, the 22-gate runner, baseline refresh or contracts. |
| MINOR | **6 new** (+ carried) | **F1** C-02b runner gate skips physical lines whose `line.value_base = 0` (probe: runner gate 0 vs all-physical-lines 1); **F2** `cost_ledger_entry.period_shifted` is never set `true` on a shifted posting; **F3** `ledger.reconcile_balances_job.availability_mismatch` still false-positives on valid over-committed/lot/serial allocation states; **F4** `tools/phase3_checks.py` top docstring is stale (says C-02b report-only, C-07..C-21 not evaluated); **F5** stale/inconsistent status docs (`PHASE3-STATUS.md`, `baseline.md` residual 2, `counts.md` residual 3); **F6** gate positive evidence is fixture-seeded for C-19/C-21 (ad-hoc real-writer smokes not committed; C-14/C-16 catalog-only have no negative test). Carried: review-12 N1–N3, review-11/11a residuals. |

**Delivered final Phase 3B slice: PASS WITH MINOR — 0 BLOCKER / 0 MAJOR / 6 MINOR (new).**
**Phase 3 exit: NOT MET literally; closable only with explicit waivers/residuals (recommended wording in §7.3).**

Everything that was delivered is verified: fiscal resolution/gate (OPEN/CLOSED/LOCKED/missing/overlap/AUTO/shift/
backdating/reversal), C-02b exact allocation (negative/non-divisible/zero/value-only), 0039 serial trigger writers
(bins/history, DAP-source/EXW-destination IN_TRANSIT, T-11 destination, SCRAPPED removal, COMMITTED/RELEASED events,
downgrade/re-upgrade), the 22-gate read-only runner (22/22 on a clean fixture, on a fresh DB, and on my own
**real-writer** tenant), baseline/oracle/contracts and the regression suites. The remaining exit gap is scope/waiver,
not a missing writer or a failing gate.

---

## 1. Fiscal period gate (M-23 / C-20) — verified

**Implementation reviewed.** `LedgerService._explicit_fiscal_periods` excludes `AUTO-*`; `_resolve_fiscal_period`
(`service.py:444-594`) resolves the tenant calendar: exactly one covering explicit period → OPEN posts,
CLOSED → `409 FISCAL_PERIOD_CLOSED` unless tenant flag `inventory.post_to_open_period_when_closed` (then shifts to
the earliest OPEN explicit period with `start_date > requested`), LOCKED → `409 FISCAL_PERIOD_LOCKED` always, no
covering explicit period → `409 FISCAL_PERIOD_NOT_FOUND`, >1 → `409 FISCAL_PERIOD_AMBIGUOUS`; no explicit calendar →
materialise `AUTO-YYYY-MM` (OPEN, exact month); backdating frontier = `max(transaction_date)` →
`is_backdated`/`backdated_original_date`. `post()` calls it after idempotency replay and before any
balance/sequence/insert (`:656-663`), writes `fiscal_period_id`, `is_backdated`, `backdated_original_date`,
`period_shifted` on the transaction (`:733-747`), uses the effective date for lines/details/costing; `reverse()`
(`:955-1010`) takes the original effective date and lets the resolver apply the OPEN-or-shift rule (R-06; a reversal
in an OPEN period is not backdated — documented). Costing receives the period (`inventory_ledger/costing.py:194,251`
and `:386-387` via txn), landed costs copy the T-26 period (`costing/service.py:985-992`).
`cost_variance.fiscal_period_id` remains procurement-owned/NULL (documented).

**Independent probes** (my own script, fresh 0039 DB, `T-07` with unit cost):

| Scenario | Observed |
|---|---|
| AUTO default & backdating | Post 2026-10-23 → AUTO-2026-10 (OPEN, 10-01..10-31), `is_backdated=false`; post 2026-10-20 → same period, `is_backdated=true`, `backdated_original_date=2026-10-20`, `period_shifted=false`; cost entry period AUTO-2026-10, `effective_date=2026-10-20`; 2026-11-05 → AUTO-2026-11, not backdated. |
| CLOSED / LOCKED / missing | 409 `FISCAL_PERIOD_CLOSED` / `FISCAL_PERIOD_LOCKED` / `FISCAL_PERIOD_NOT_FOUND`; **0 transactions**, on-hand 0, no balance/sequence consumed; next Oct posting gets `ledger_sequence=1`. |
| Overlap | Two explicit Oct periods → 409 `FISCAL_PERIOD_AMBIGUOUS`, 0 txns; unambiguous date posts with sequence 1/2 continuing without a gap. |
| Closed shift (flag on) | Oct 15 in CLOSED Oct, OPEN Nov + Dec, flag on → 201; `transaction_date=2026-11-01`, period=Nov, `is_backdated=true`, `backdated_original_date=2026-10-15`, `period_shifted=true`; cost entry period=Nov, effective 2026-11-01. Flag off → 409; LOCKED never shifts; no later OPEN → 409 CLOSED `"no later OPEN"`. |
| Reversal (open / closed original / shifted original) | Open original → reversal on original date, same period, no flags, `reversal_of_transaction_id` set; CLOSED original → earliest later OPEN (Nov 1), backdated original preserved, `period_shifted=true`; reversal **of a shifted** transaction → uses its effective date (Nov 1, OPEN), no shift/backdate, same Nov period, on-hand back to 0. |
| Import inherits the gate | Import row dated in a CLOSED period → `/post` 200 batch `FAILED`, row `FAILED`/`POSTING_FAILED`, `success_count=0`, no transaction with `import_batch_id` (savepoint isolation). |

**Tests.** `test_fiscal_period_gate.py` (9 tests) covers OPEN + backdating frontier, parametrised CLOSED/LOCKED/
missing + no sequence leak, overlap, shift (earliest later OPEN, backdated non-shifted, LOCKED, flag off), reversal
open/closed/no-OPEN, unconfigured AUTO default + explicit precedence, legacy reversal AUTO materialisation.
`test_posting_port_integration`/`test_costing_api` assert cost-entry/landed period agreement. **Strong and
non-vacuous**; all pass.

**Fiscal verdict:** met on fresh/real-writer data; no writer/period defect found. Minor residuals: F2 below;
`cost_variance.fiscal_period_id` NULL and `non_open_period_refs`/`auto_period_refs` report-only are documented C-20
exceptions (not gated).

---

## 2. C-02b detail value allocation — verified (with F1 gate gap)

**Implementation reviewed.** `allocate_detail_values` (`service.py:110-139`) allocates `line.value_base` over
details proportionally to signed detail qty (12 dp, `ROUND_HALF_UP`), residual on the **last** detail, so
`Σ detail.value_base = line.value_base` exactly; negative and non-divisible included; value-only lines (`qty=0`)
are left as supplied. `post()` runs it for every movement after costing and before detail insert
(`service.py:724-731`), so lines/details/costing agree. The runner gates new rows and reports legacy all-zero rows
(`tools/phase3_checks.py:906-1010`, cutoff env `PHASE3_C02B_LEGACY_CUTOFF`, default 2026-12-24T00:00Z); the
transaction `created_at` distinguishes legacy.

**Independent probes** (`test_detail_value_allocation.py` also 5 tests, all pass):

| Probe | Observed |
|---|---|
| Pure allocation | `10 / qty 3` over 3×1 → `3.333333333333, 3.333333333333, 3.333333333334`; `−10 / −3` → the exact negative mirror; `10 / qty 5` over 2+3 → `4, 6`; zero value → `0,0`; value-only supplied value preserved. |
| Real posting (service, lots) | Positive and negative non-divisible postings: details sum exactly to line value; zero-cost physical line → details 0; every physical line of the tenant sums exactly; runner-style C-02b predicate → 0 mismatches. |
| Legacy vs new | `test_c02b_gate_flags_legacy_zero_value_details_but_not_new_postings`: pre-cutover line value 50 / detail 0 → report-only legacy 1; new posting allocated, only legacy remains. |
| **F1** zero-value physical line | A physical line with `line.value_base = 0` and `SUM(detail.value_base) = 5` is **invisible to the runner gate** (`WHERE l.qty_base <> 0 AND l.value_base <> 0`): gate predicate 0 mismatches vs all-physical-lines predicate 1. The repo's test helper `_c02b_mismatches` (no `value_base <> 0`) includes it — gate and helper definitions diverge. |

**C-02b verdict:** writer correct and well tested. F1 is a MINOR gate-coverage gap (the writer never produces a
non-zero detail on a zero-value line; only corrupt/legacy data would evade). Legacy zeros are a reported exception
on a copied DB; on a fresh rebuild the count is 0.

---

## 3. Serial projections (M-18 / C-08) + 0039 — verified

**0039 reviewed.** Only the three trigger functions are replaced (`CREATE OR REPLACE`, same OIDs; triggers
re-created guarded/idempotently: `0039_serial_projection_writers.py:394-402`); no table/column/FK/check/index change.
`sync_serial_from_ledger` (`:43-166`): event map; default target = line location/detail bin/status/ownership;
FULFILLMENT → `FULFILLED` with position cleared; `qty_class='IN_TRANSIT'` → `IN_TRANSIT` at the leg's location
(D-02 holder: source DAP / destination EXW), bin cleared; `TO_FULFILLMENT` negative source leg → `IN_TRANSIT` at
source; `qty>0` → `AVAILABLE` at target; otherwise removal → `SCRAPPED` with NULL location/bin/status; history row
gets `from_*` = previous, `to_*` = new (bins included), ownership; `last_transaction_id` updated; TN001/TN003/TN004
guards preserved. `sync_serial_from_commitment` (`:248-309`) sets `COMMITTED` (non-positioning history
`to_* = current`); `release_serial_from_commitment` (`:312-378`) releases only when the serial is still `COMMITTED`
and no other active allocation remains (`RELEASED` non-positioning) — no spurious RELEASED after FULFILLED/IN_TRANSIT.
`downgrade()` restores the exact 0013 bodies (`:404-408`; `OLD_*` constants).

**Independent probes** (fresh 0039 DB; my own API-driven scripts):

| Scenario | Observed |
|---|---|
| Receipt + bins/history | 2 serials with bins → `AVAILABLE`, location/status/bin set, `last_transaction_id` = receipt; history `RECEIVED`, `from_*` NULL, `to_bin` = bin. |
| Fulfilment / return | T-12 → `FULFILLED`, location/bin/status NULL, `from_bin` preserved, `to_*` NULL; T-13 return at a different bin → `AVAILABLE` at that bin, `RETURNED` event; C-08 `ok` at each step. |
| Removal / re-add | Negative adjustment → `SCRAPPED`, location/bin/status NULL, history `ADJUSTED` to NULL; positive re-add → `AVAILABLE` at bin, `ADJUSTED`. |
| TO DAP | Approve → both serials `COMMITTED` at source bin (non-positioning `COMMITTED` event); fulfil → **`IN_TRANSIT` at source**, bin NULL, last event `MOVED`, no `RELEASED`; receive → `AVAILABLE` at destination + `bin_to`. C-08 clean throughout. |
| TO EXW | Same flow but fulfil → **`IN_TRANSIT` at destination**, bin NULL; receive → `AVAILABLE` at destination + `bin_to`. |
| Allocation events | Commit → `COMMITTED` (position unchanged); release → `AVAILABLE` + `RELEASED` (to_* = current); re-commit → `COMMITTED`; fulfilment with the allocated serial → `FULFILLED`, history `RECEIVED, COMMITTED, RELEASED, COMMITTED, FULFILLED` — **no RELEASED after FULFILLED**. |
| C-08 negative | Fresh in-scope serial (`state='AVAILABLE'`, no history) → `missing_positioning_history=1`; corrupt `current_bin_id` (projection guard opened test-only) → `bin_mismatch=1`; clean-up returns `ok`. Committed runner test also covers bin/state/location/duplicate-balance negatives and returns clean. |
| 0039 fresh/dirty/downgrade | Fresh 0039: 3 triggers, new bodies contain `current_bin_id`/`IN_TRANSIT`; `downgrade 0038` restores old bodies (no `current_bin_id`/`IN_TRANSIT`) and keeps the 3 triggers; re-upgrade → new bodies; idempotent re-apply OK. Migration tests (4) + my probe pass. |

**Tests.** `test_serial_projection_writers.py` (6) covers receipt/fulfil/return, adjustment/removal/bin/status moves,
DAP, EXW, allocation commit/release/reallocate/fulfil, C-08 negative; `test_0039_serial_projection_writers.py` (4)
covers head/registration, unchanged enum/metadata, fresh-head trigger semantics, dirty downgrade/re-upgrade;
`test_serial_c08_rules.py` (1) pure state derivation. All pass. `C-08` in the runner reuses
`serial_c08.py::C08_SQL`/`_classify` (no duplicated rules; `phase3_checks.py:5558-5670`; exits 2 if helper absent).

**Serial verdict:** met on fresh/real-writer data. Documented residuals: legacy 0013-history rows not rewritten
(full-copy C-08 can pass with old history lacking bins/IN_TRANSIT — `serial.md` residual 1); `serial_number.customer_ref`
and `specific_cost` still unowned; `RETURNED` state declared-only; WIP serial handling generic; no `bin_required_on_txn`.

---

## 4. 22-gate runner (`tools/phase3_checks.py`) — positive/negative/non-vacuous verified

**Runner checked.** Read-only transaction (`REPEATABLE READ READ ONLY`), read-only SQL guard, 22 gated checks
(C-01..C-21 incl. C-02b), `NOT_EVALUATED = ()` (`:355`), `--checks`/`--exclude`/`--tenant`/`--output`/`--list`,
`--json`, exit 0/1/2. C-08 wired to the p3-ledger helper; `not_evaluated=[]`. **Stale top docstring** says C-02b
report-only and C-07..C-21 "not evaluated" (F4) — runtime registry is correct.

**Independent evidence:**

| Check | Result |
|---|---|
| Fresh 0039 DB, `tools/phase3_checks.py --dsn … --json` | exit 0; `selected=22, gates=22, gates_passed=22, gates_failed=0, gate_violations=0, all_selected_gates_pass=true`; `not_evaluated=[]`; `read_only.enforced=true`, `observed_transaction_read_only='on'`, `writes_issued=false`. |
| Phase3 gate integration tests (`PHASE3_CHECKS_TEST_DSN`, 17 tests) | **17 passed**. Clean fixture: 22/22 PASS with non-zero metrics (C-07 4 commitments/3 allocations, C-08 scope 1, C-10 4 item costs/1 group, C-18 link, C-19 1 close/3 wip txns, C-20 5 txns/6 cost entries, C-21 2 versions); negatives: bin, lot, illegal state, C-01/C-02a/C-03/C-06/C-09/C-11/C-12/C-13 corruptions, C-02b, allocation, C-10 mirror, C-21, C-20 period/effect, C-15, C-18, C-19 residual/events, C-08 bin/state/location/duplicate/no-history. |
| **My real-writer gate smoke** (tenant driven through the real API: T-01 receipt 3 serials/bins, T-07 lot-split value allocation, TO DAP serial approve+fulfil, sales commitment; then committed and audited — not the direct-seeded fixture) | **22/22 PASS**, exit 0, `not_evaluated=[]`. Non-vacuous: C-05 2 lot rows, C-06 1 policy over-commit (report-only), C-07 2 commitments/3 allocation rows/1 active, C-08 scope 3, C-10 1 item cost checked, C-14 1079 FK rows/103 relations, C-15 4 line rows/14 tables, C-17 1 TO, C-18 1 link, C-20 3 transactions/4 cost entries. |
| Negative/non-vacuous coverage | Per-gate corruptions exist for 20 gates; **C-14/C-16 are catalog-only** (no corruption test; validated by oracle + migration tests; fresh-run metrics 1079 FK rows/103 relations, 3 partition parents, 57 partitions). **C-19/C-21 positive gates are fixture-seeded only** (direct SQL in `_helpers.py`); their real-writer paths pass their own integration suites but the "real-writer smokes 22/22" in `gates.md` §5.4 are ad-hoc/uncommitted (F6). My real-writer smoke covers 22 gates but has no WIP/cost-version rows (C-19/C-21 zero-scope there). |

**Gate verdict:** all 22 checks exist, are read-only, pass on clean + real-writer data, and fail on targeted
corruptions. The "gates don't just trust fixtures" concern is largely answered by my real-writer 22/22 run;
the remaining evidence gap is the uncommitted WIP/cost-version real-writer smoke (F6, MINOR).

---

## 5. Regression / integration evidence

| Check | Result |
|---|---|
| Fresh `alembic upgrade head` | exit 0 → **`0039_serial_projection_writers`** (39 revisions) |
| `tools/phase2_oracle.py --check` | **ORACLE MATCH** 288 tables / 868 FKs / 830 unique-PK / 563 checks / 1265 indexes / 48 costing + 3 default partitions; 57 partitions |
| `tools/inventory_baseline.py --no-row-counts --strict` | exit 0; `alembic=match core_tables=87/87 core_partitions=57/57 migration_fks=43/43 installed_fks=303/303`; probes 38 ok / 0 error / 0 rows; RLS 87 with / 0 without, 174 core policies; FK 303 = 260 metadata + 43 migration-only (delta 0) |
| `validate_model.py` / chain / manifests | PASS 51/51, coverage 87/87; chain ok 39; parallel plan migrations=39; feature sets 16/21/0 warnings; `design/DATA-MODEL.md` M23; `current_head`/`EXPECTED_HEAD`/`real_head` = 0039 |
| Migrations | **89 passed** (0039 4; 0038 5; 0037 4; 0036 3; 0035 21; 0034 24; 0033 23; exit gates 2; chain 3) |
| Contracts | **158 passed**; runtime **984 paths / 1262 ops**, aggregate **994 / 1273**, 11 contract-first skeletons, 0 mounted-not-declared; export current, generate `written: []`, lint PASS 0/0; **hashes byte-identical to review 12** (no contract/schema drift from 0039/fiscal/serial) |
| Unit (with DB) | **892 passed, 5 skipped** (collected 897) |
| `unit/tools` with `INVENTORY_BASELINE_TEST_DSN` | **107 passed** (98 baseline + 9 `test_phase3_checks.py`) |
| Targeted ledger/invariants/jobs/unit-ledger | **255 passed, 1 skipped** |
| Phase3 gate tests (DSN) | **17 passed** |
| Full `app/tests/integration` (with PHASE3/BASELINE DSNs) | **540 passed, 7 failed, 4 skipped** — only the 7 known pre-existing unrelated failures (platform_admin 1, outbox_jobs 2, finance_reference 2, reporting ATB 1, attachments 1); no ledger/counts/costing/manufacturing/imports/phase3 failure; +38 tests vs review 12 (502 → 540) |
| Independent probes | fiscal 5, C-02b 3, serial 5, 0039 downgrade 1, real-writer 22-gate smoke — all pass (details §1–§4) |

No commit/push; `audit.before.json` untouched (2026-12-23 11:57); container removed; only this file written by me.

---

## 6. Test integrity

New/changed tests were inspected and run; **no existing test was removed or weakened**.

| File | Change | Assessment |
|---|---|---|
| `test_fiscal_period_gate.py` (new, 9) | OPEN/backdate, parametrised CLOSED/LOCKED/missing, overlap, closed shift, reversal, AUTO default + explicit precedence, legacy reversal | Strong DB assertions; each rejection asserts no txn/balance/sequence leak. |
| `test_detail_value_allocation.py` (new, 5) | pure allocate (rounding/negative), costed receipt, rounding/negative exact, value-only, legacy/new gate | Strong; real postings + DB detail values. |
| `test_serial_projection_writers.py` (new, 6) | receipt/fulfil/return, adjustment/bin/status, DAP, EXW, allocation events, C-08 negatives | Strong; projection + history + C-08 helper; real API flows. |
| `test_0039_serial_projection_writers.py` (new, 4) | head/registration, unchanged enum/metadata, fresh trigger semantics, dirty downgrade/re-upgrade | Strong; exact old/new function bodies; downgrade warning. |
| `test_phase3_gates.py` (new, 17) + `_helpers.py` | clean fixture 22/22 + per-gate corruptions + C-08/C-10/C-19/C-20/C-21 positives | Strong gate tests, non-vacuous metrics; **fixtures are direct-SQL seeded** (not real writer); F6. |
| `test_phase3_checks.py` (new, 9) | registry/filters, read-only guard, classifiers/C-17 sets/FKs/partitions/C-02b cutoff/report/exit | Strong pure unit coverage. |
| `test_serial_c08_rules.py` (new, 1) | expected state derivation | Additive. |
| `test_costing_api.py`, `test_posting_port_integration.py` | added fiscal-period assertions to T-26/landed/cost entries; new explicit-period cost-entry test | Additive; existing assertions retained. |
| `test_0001_0002_0003`, `test_0035`–`test_0038`, `test_phase2_exit_gates`, `test_platform_schema_live` | head 0039, chain positions, 0039 trigger assertions | Required head updates; oracle/counts unchanged; all pass. |
| `test_inventory_baseline*.py` | `real_head` 0039 (counts unchanged) | Required; pass. |

Handoffs `fiscal-c02b.md`, `serial.md`, `gates.md`, `baseline.md` are honest about exceptions/residuals. Minor doc
issues caught: F2/F4/F5 below.

---

## 7. Phase 3 exit assessment — honest verdict

### 7.1 C-01..C-21 (all 22 gates delivered and passing)

| Check | Gate status | Notes / explained exceptions |
|---|---|---|
| C-01 header totals | **PASS** | Fresh/real-writer/fixture; negative test. |
| C-02a detail qty | **PASS** | Negative test; value-only excluded. |
| C-02b detail value | **PASS** (new rows) | Legacy all-zero pre-cutover rows report-only; **F1** zero-value physical line not gated; fresh rebuild legacy 0. |
| C-03 balance qty | **PASS** | Detail truth incl. `qty_class`, FULL JOIN; negative. |
| C-04 bin conservation | **PASS** | IN_TRANSIT excluded; unbinned remainder report-only (`bin_required_on_txn` unenforced). |
| C-05 lot projection | **PASS** | `qty_on_hand` across qty_class+serial gated; lot `qty_committed`/expiry unowned report-only. |
| C-06 commitments | **PASS** | Derived committed/backordered; policy over-commit report-only (COMPLETE backorder legal). |
| C-07 allocations | **PASS** | Bounds/backorder/serial uniqueness; no on-hand re-derivation; `released_at` semantics not audited beyond active. |
| C-08 serial | **PASS** on fresh/real-writer | Helper + runner; legacy 0013 rows not rewritten; `customer_ref`/`specific_cost` unowned; WIP serial generic. |
| C-09 in-transit | **PASS** | Projection/holder/ledger/T-10/T-11 legs; `value_base`/expected receipt date ownership not gated here (C-18). |
| C-10 cost | **PASS** | item_cost/cost-ledger/group mirror/layers; `COGS_ADJUST`/`VARIANCE` excluded by design; `cost_variance`/period not gated; `inventory_balance.value_base` unowned. |
| C-11 posting links | **PASS** | 10 partial unique indexes; family/source checks; not amount-level reconciliation. |
| C-12 imports | **PASS** | Real T-07 + links; review-12 N1/N2 edge residuals remain. |
| C-13 counts | **PASS** | Snapshot dims/variance/T-20/T-23; approval guard runtime-only; legacy NULL snapshot dims flagged. |
| C-14 orphans | **PASS** | 103 composite + tenant FK specs installed/validated + orphan scan. |
| C-15 identity | **PASS** | Duplicates/ownership/qty_class; null/blank doc numbers report-only (**M-05 backfill not performed**). |
| C-16 partitions | **PASS** | 57 partitions, DEFAULT 0 rows, serial 6-month window; fixed costing window 2026-01..2027-12. |
| C-17 legal state | **PASS** | 35 allowed sets + derived TO-line state; current rows only, no transition history. |
| C-18 TO stage links | **PASS** | Links/legs/header/qty; `posted_transaction_id` not required. |
| C-19 WIP | **PASS** on fixture | Real-ledger writer tests + fixture gate (zero-scope in my real-writer smoke); zero-residual status-only; target-only events not required; reversal/reopen not gated. |
| C-20 fiscal | **PASS** | Non-open refs/cost_variance/unposted landed report-only; legacy NULL flagged; **F2** cost-entry `period_shifted` not set/gated. |
| C-21 cost versions | **PASS** on fixture | Real-writer cost-version suite passes; gate positive fixture-only (F6); single ACTIVE via service/advisory lock; unpublished events report-only. |

**"All C-01..C-21 zero on seeded fixtures" = met** (22/22 on the clean fixture, fresh DB and my real-writer tenant),
with the documented report-only exceptions above. **"No POSTED row without a real transaction" = met** (imports fixed
review 12; C-11/C-12 pass on real writer; no fake POSTED path found). **"Phase 1/2 gates green" = met** (oracle,
migrations, unit/contracts/integration). **"No orphan/unowned projection" = NOT met** (list in W1).
**"fresh full copy" = not performed** (real-copy waived; fresh rebuild only; legacy rows not rebuilt).
**"scheduled job executes/observed" = not evidenced** end-to-end (job fixed + worker unit test only; R2 false
positive remains). **Posted-immutability = deferred.**

### 7.2 What is actually required to close the exit

The delivered Phase 3 code is complete for a fresh rebuild; the remaining items are **acceptance/waiver decisions**,
not missing writers. To close Phase 3 I recommend the lead/user record an explicit **"Phase 3 closed on the
fresh-rebuild path with accepted residuals"** covering:

- **W1 — unowned projection columns remain** (violates the literal "no orphan/unowned projection"): on real-writer
  data I confirmed `inventory_balance.value_base` is 0 on all 9 balance rows, `inventory_balance_lot.qty_committed`/
  `expiry_date` unwritten, `serial_number.customer_ref`/`specific_cost` unwritten; also `costing.cost_variance.
  fiscal_period_id` NULL, `costing.cost_ledger_entry.period_shifted` always false (F2), legacy
  `transfer_order.posted_transaction_id`/`transfer_order_line.qty_committed` writerless. Either explicitly waive
  (keep as documented residual/report-only) or retire the fields from model/API / assign writers.
- **W2 — full-copy / legacy repair/rebuild waived**: real-copy already waived (data disposable, fresh rebuild
  supported). Legacy serial history under 0013 is not rewritten (full-copy C-08 can pass while bins/IN_TRANSIT are
  absent); legacy C-02b all-zero details / legacy NULL fiscal periods / M-05 null document numbers remain flagged or
  report-only; no `audit.after` on a restored copy. Accept fresh-rebuild-only evidence.
- **W3 — scheduled job observation**: `ledger.reconcile_balances_job` is fixed and unit-tested via the worker
  (`test_worker.py`), but no scheduler/sweep run on the rebuilt DB is recorded; and `availability_mismatch` still
  false-positives on valid over-committed states (F3). Either run/record the job or waive ("job exercised via worker
  unit test").
- **W4 — posted-immutability deferred**: Phase 2 exit deferred it until after Phase 3 repairs; repairs are now
  complete, but no immutability triggers were enabled. Explicitly defer (with the plan's "after repair" now due) or
  enable.
- **W5 — documented report-only gate exceptions** (list in §7.1): accept as the "explained exceptions" allowed by
  C-01..C-21 exit wording.

If W1–W4 cannot be accepted, **Phase 3 exit remains open**; the literal DECISIONS exit framing is not satisfied.

### 7.3 Recommended exit wording

> **Phase 3 is closed on the approved fresh-rebuild path (user waived real-copy).** All 22 C-01..C-21 gates pass on
> the seeded fixture, a fresh head-0039 database and an independent real-writer tenant; imports/fiscal/serial/C-02b
> writers delivered; 11 MAJORs resolved. **Accepted residuals/waivers:** unowned projections (W1), no full-copy/legacy
> rebuild (W2), scheduled-job observation via worker test only (W3), posted-immutability deferred (W4), and the
> documented C-02b/C-04/C-05/C-06/C-15/C-20/C-21 report-only exceptions (W5). This is not a claim of NetSuite parity
> and does not cover legacy data.

Do **not** write "Phase 3 exit = all C-01..C-21 zero, no unowned projection, full copy verified" — that would
overclaim.

---

## 8. Prioritized residual / findings

**New MINOR (this review):**
- **F1** C-02b runner gate excludes physical lines with `line.value_base = 0` (`tools/phase3_checks.py:940-941`);
  a non-zero detail on a zero-value line is missed (probe: gate 0 vs all-physical 1); test helper `_c02b_mismatches`
  includes them. Drop the `l.value_base <> 0` predicate or align the helper; add a test.
- **F2** `costing.cost_ledger_entry.period_shifted` stays `false` on a shifted posting (probe: shifted txn →
  entry period Nov / effective 2026-11-01 / `period_shifted=false`); the column is unwritten/un-gated. Set it from
  the txn or mark it retired.
- **F3** `ledger.reconcile_balances_job.availability_mismatch` (`on_hand <> committed + available`) false-positives
  on valid over-committed states (real-writer tenant: 1; aggregate ON_HAND row on_hand 0 / committed 1 / available 0
  from a lot/serial allocation). Make it policy-aware (allow with a backordered commitment) or label warning.
- **F4** `tools/phase3_checks.py:1-40` top docstring is stale: says C-02b report-only, C-04/C-05/C-06 report-only,
  and C-07/C-08/C-10/C-15/C-18/C-19/C-20/C-21 "not evaluated" — the registry gates all 22 and `not_evaluated=[]`.
  Update the docstring; operators read the module header.
- **F5** Stale/inconsistent docs: `PHASE3-STATUS.md` Verdict/"Still needed"/"Next" still say imports/fiscal/serial
  open and baseline 86/294 while the same file lists 3B as delivered; `baseline.md:148-153` still claims declared
  metadata = 251 + 9 legacy (actual at 0039: **260 declared**, installed 303, 43 listed migration-only, **0
  unlisted** — verified independently; real residual is frozen `cross_entity_edges=114` + `build_model.py` validate
  still fails on `transfer_order_stage_link` + 86-table literals); `counts.md:149-155` still says CNT probes
  mis-scoped (fixed in task-31). Update/retire before exit.
- **F6** Gate evidence: the 17 runner tests seed rows with direct SQL (`_helpers.py:120+`), and gates.md's
  real-writer smokes are ad-hoc/uncommitted; C-19 and C-21 positive gates are fixture-only (C-14/C-16 have no
  negative corruption test — catalog-only). My real-writer and fresh runs cover 22/22; recommend committing a
  real-writer gate smoke for WIP + cost-version flows.

**Carried / accepted residuals (unchanged):**
- Review 12: **N1** validate-after-partial-failure gives `PARTIAL` success 1 / `error_count 0` and `_assert_c12`
  fails (`assert 0 == 2-1`); **N2** reset/preflight "linked" predicate only checks same-batch txn, not T-07/IMPORT
  adjustment; **N3** replay POST bumps version and re-emits `import.posted`.
- Review 11a: **R1** under-restocked backorder fulfilment can leave the remaining commitment over-allocated until
  `reallocate`; **R2** = F3.
- Review 11: WIP zero-residual close status-only / CLOSE header-only / T-19 COGS-only + caller-supplied WIP values;
  `released_at` conflation; C-09(c) EXW holder interpretation; costing grain/effective-date/single-ACTIVE limits;
  counts secondary T-23 only in link/event; `commit` idempotency; baseline model generator frozen; C-15 M-05 null
  doc numbers; C-04 `bin_required_on_txn`; C-21 unpublished events; C-19 reversal/reopen; C-11 not amount-level;
  C-17 no transition history; C-02b legacy zeros cutoff; C-08 legacy/0013 history; `cost_variance.fiscal_period_id`
  NULL; `serial_number` `customer_ref`/`specific_cost`; `inventory_balance.value_base`; lot committed/expiry.

---

## 9. Independent evidence / hygiene

Container `inv-p3exit-pg-2026` (`postgres:17-alpine`, `127.0.0.1:55463`, DB `inventory_test`, `inventory`/`inventory`);
env `ENV=test TEST_DB_PROFILE=url TEST_DATABASE_URL=postgresql+asyncpg://inventory:inventory@127.0.0.1:55463/inventory_test`
(+ `PHASE3_CHECKS_TEST_DSN`/`INVENTORY_BASELINE_TEST_DSN` for the gate/baseline tests); removed afterwards.
Probes/scratch under `/tmp` only. Contract artifacts re-checked with `sha256sum -c` after the diff run
(hashes OK, identical to review 12). `audit.before.json` untouched. `git rev-parse HEAD` = `8058075`;
`git status --short` = 176 entries (model pack untracked as a whole); **no commit/push**. Only this file was written
by me; no production DB or `inv-s0-gate` touched.

**Bottom line:** the final Phase 3B code (fiscal/C-20, C-02b, serial/C-08 + 0039, 22-gate runner, baseline 0039,
contracts) is correct, independently reproduced and well tested — **PASS WITH MINOR**, 0 BLOCKER/MAJOR in the
delivered work. **Phase 3 exit is not literally met**; it can be closed only by recording explicit waivers for the
remaining unowned projections, the waived full-copy/legacy rebuild, the un-evidenced scheduled-job run and deferred
posted-immutability (plus the documented report-only exceptions). Without those waivers, keep the exit open.
