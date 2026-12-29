# 14 — Independent review of the Phase 3 open-decision resolution (task-39)

**Reviewer:** `p3-reviewer` (independent of `p3-decision-owner`; author of reviews 11/11a/12/13)
**Date:** 2026-12-25 (America/New_York)
**Repository:** `/Users/jokubo/Documents/hive/scm_suite`, `main` @ `8058075` + uncommitted Phase 0/1/2/3 tree
**Head reviewed:** `0040_phase3_closure` (40 revisions)
**Scope:** verify the decision-owner's binding closure record [`../phase3/OPEN-DECISIONS.md`](../phase3/OPEN-DECISIONS.md)
(W1–W5, D-01/D-13/D-14, F1–F6, N1–N3, R1, I-05), [`../phase3/PHASE3-EXIT.md`](../phase3/PHASE3-EXIT.md),
[`../phase3/PHASE3-STATUS.md`](../phase3/PHASE3-STATUS.md), migration `0040_phase3_closure`, the
changed code/docs/tests and the resulting Phase 3 exit disposition.
**Write scope:** I wrote only this file. No edits/fixes, no commit/push, no production DB; `inv-s0-gate` untouched.
Disposable container `inv-openrev-pg-2026` (`postgres:17-alpine`, `127.0.0.1:55465`) created and removed after.
**Method:** fresh head-0040 database + two independent probe databases (`inv_p14_probe`, `inv_p14_mig`) and my
own API/SQL probes; full suites; NetSuite pages fetched and quoted text matched.

---

## 0. Verdict

| Level | Count | Summary |
|---|---:|---|
| **BLOCKER** | **1** | **C-06 `policy_over_commitment` (newly gated in W5) false-positives on valid lot/serial-allocated commitments.** Any tenant whose on-hand stock sits on lot/serial rows and has a commitment allocated against it fails the gate: `over_committed_positions=1`, `over_committed_without_backorder=1`. My real-writer serial-only and lot probes each scored **21/22 gates, exit 1**, breaking the exit claim "22/22 on real-writer tenants". Root cause: the SQL compares the *aggregate ON_HAND row's* `qty_on_hand` (0 when stock is on lot/serial rows) with `qty_committed` (projected on the aggregate row) instead of key-level total on-hand. **Must be fixed before Phase 3 closes.** |
| **MAJOR** | **0** | No other correctness defect found. W1 value/lot/serial/TO retirements, cost-variance/period_shifted writers+gate, W3 worker/F3, W4 guards, 0040 upgrade/downgrade, F1/F2/N1–N3/R1, oracle/baseline/contracts/suites all reproduce. |
| **MINOR** | **9** | M1–M9 below: W4 reversal-transition field breadth; missing `cost_variance` period test; C-06 gating test gap; F3 `availability_mismatch` tautology (+ job aggregate-row over-commit metric); no 0040 preflight for irreversible drops; maintenance GUC not privilege-gated; citation/interpretation breadth; stale pre-0040 workstream docs + overstatement of real-writer evidence; test hygiene (vacuous constraint name, no dedicated C-10 negative, empty C-06 samples). |

**Phase 3 exit: NOT MET yet — one exit-blocking gate defect (B1).** With B1 fixed (and a regression test added),
the decision record otherwise supports **closing Phase 3 on the fresh-rebuild path with the documented
residuals/waivers** (fresh-rebuild-only W2, W5 accepted exceptions, W4 family scope, external scheduler topology,
D-13 follow-up, model generator residual). **Do not close while `tools/phase3_checks.py --checks C-06` can fail on
a valid receipt-and-commit tenant.**

All 13 review open items (W1–W5), F1–F6, N1–N3, R1 and I-05 are otherwise implemented or explicitly accepted —
there are **no undecided W items**. The failure is an implementation defect in one new gating rule, not a missing
decision.

---

## 1. NetSuite citations / decision audit

I fetched the cited Oracle pages and matched the quoted sentences (and checked the surrounding semantics).
**All quotes examined are accurate and appear on the cited pages**; no fabricated or misquoted authority found.

| Citation used | Check | Result |
|---|---|---|
| Bin Management (`section_N2270284`) | "item costing is not calculated per bin. Only on-hand quantity is tracked per bin. Available, committed, backordered, and ordered quantities are also not tracked per bin" | **Exact, on page** (W1-b). |
| Assessing Stock Levels (`section_N2262573`) | "Quantity Available is never tracked as a negative quantity… You cannot commit items in an underwater state"; "Quantity Available = Quantity On Hand less Quantity Committed" | **Exact, on page** (C-06/W5, W3). |
| Reallocating Items (`section_N2263567`) | "The total Quantity Committed of all orders cannot exceed the Quantity On Hand." | **Exact, on page** (R1/W4 rationale). |
| Voiding, Deleting, or Closing Transactions (`section_N563543`) | "After you void a transaction, you can't make changes that have general ledger impact to the original transaction, including changing the posting period"; "You can't delete a transaction if: … linked to other transactions … in a closed accounting period" | **Exact, on page** (W4). |
| Inventory Transfer Orders (`section_N2308766`, also `section_N2310933`) | "Items are committed out of the source location's inventory"; "Only available stock can be committed to transfer orders"; "After the transfer order is approved, this setting cannot be changed"; in-transit value leaves Inventory Asset and enters Inventory in Transit | **All present on N2308766** (verified in the fetched HTML; the last two also on the "Entering a Transfer Order" page) (W4, W1-b/i). |
| Serial Numbered Items (`section_N2230290`) | "Customer records show the serial numbers of items purchased by each customer…" | **Exact, on page** (W1-d). |
| Lot Numbered Items (`section_N2235684`) | "Lot numbered item records track the quantity of items and the specific cost for each lot… On the lot number record, you can identify an expiration date…" | **Exact, on page** (W1-c/e). |
| Costing Methods (`section_N2191818`) | "Specific - This method uses the exact cost of a serial number you enter."; "If there are closed periods … you need to create an inventory adjustment" | **Exact, on page** (W1-e, W1-g). |
| Standard Costing (`section_N2199708`) | "Purchase price variances are generated during the procurement process. Production quantity and cost variances are generated during the production process." | **Exact, on page** (W1-f). |
| Set Auto-Generated Numbers (`section_N252198`) | "Auto-generated numbers are always enabled for transaction and document types" | **Exact, on page** (W5 C-15). |
| Working with an Inventory Count (`section_N2299731`) | "You cannot edit quantities or results of a count in Completed/Pending Approval status"; "The count is final and the status becomes Approved" | **Exact, on page** (W4). |

**Interpretation nuance (M7, not a false quote).** W4's transfer-order quote is about the *Use Item Cost as Transfer
Cost* preference, and the void quote is about changes with *GL impact*; the repo guard freezes *all* identity/qty
fields and *all* columns of posted documents. The repo is deliberately stricter than the quoted NetSuite statements.
OPEN-DECISIONS states no parity is claimed and labels repo differences elsewhere, but this particular broadening is
not called out; add one sentence ("repo is stricter than the cited NetSuite rule") so the citation is not read as a
claim that NetSuite requires the same guard. Similarly, NetSuite "void" zeroes totals while the repo uses a
compensating reversal transaction — the repo difference should be labelled where the void quote is used.

**Decisions are actually made:** W1-a..i each has a decision (own/derive/retire/write+gate), W2 fresh-rebuild-only,
W3 external scheduler + worker observation + F3, W4 immutability with audited override, W5 per-exception decisions,
D-01/D-13/D-14 no change. The residual list at the end of OPEN-DECISIONS is honest and matches what I observed.
No TBD/open question remains; **B1 is an implementation bug, not an unresolved decision**.

---

## 2. W1 — owned / retired / derived projections

### 2.1 `inventory_balance.value_base` — owned & gated (W1-a) — **verified**
- Writer: `LedgerService._apply_balance_deltas` (`service.py:861-930`) accumulates `Σ detail.value_base` at the
  detail-truth key and upserts `value_base` in the same statement as `qty_on_hand`; value-only transactions skip
  the balance writer (`service.py:806`), and details always exist (default detail, `service.py:263-275`).
- Gate: `tools/phase3_checks.py::check_c10` `balance_value_projection` (`:3910-3995`) compares balance.value_base
  to `Σ detail.value_base` over `qty_base <> 0` at the full key (FULL JOIN; missing/mismatch counted).
- **My independent probe** (fresh DB, real API; lot item + serial item + TO + value-only + zero-value line):

| Step | Observed |
|---|---|
| T-07 lots 2+1, value 30 | lot balance value: L1 qty2 = 20, L2 qty1 = 10; C-10/C-02b PASS |
| T-01 2 serials/bin, value 20 | two ON_HAND rows qty1 value10; C-10 PASS |
| TO DAP 1 serial, fulfil | sent serial ON_HAND row qty0/value0; **IN_TRANSIT at source qty1 value10**; C-10/C-09/C-20/C-02b PASS |
| TO receive | destination ON_HAND qty1 value10; C-10/C-09/C-20/C-02b PASS |
| zero-value physical line (qty1, value0) | C-02b/C-10 PASS; then corrupt its detail value to 5 via `app.immutable_maintenance` → **C-02b FAIL 1 and C-10 FAIL 1**; revert → PASS; two audit rows written |
| value-only T-24 (qty0, value5) | total `inventory_balance.value_base` 50 → 50; no balance row; C-02b/C-10/C-20 PASS |

So value moves correctly through transfer legs (costing supplies the T-10 leg value), value-only postings do not
change the quantity-position value, and the gate catches a value-only-line-adjacent corruption. Good.

### 2.2 Lot projections (W1-b / W1-c) — **verified**
- 0040 drops `inventory_balance_lot.qty_committed` and `expiry_date` (+ `ck_balance_lot_committed`,
  `ix_balance_lot_expiry`); `BalanceLotOut` keeps `expiry_date` only; by-lot read joins `traceability.lot`;
  V-17 recreated without `qty_committed`/`qty_available` (`reporting/views.py:335-345`).
- My probe: by-lot API returned `expiry_date` from the lot master (`2026-12-31`, `2027-01-15`) and **no
  `qty_committed` key**; `lot_committed` derived from active allocations: allocated lot = 1, other = 0;
  **FEFO plan qty 3 → L2 (earlier expiry) 1 + L1 1, unfilled 1** (allocation happened to take L1, but the FEFO
  *plan* correctly skips the committed quantity; allocation ordering is by lot id, not FEFO — not claimed otherwise).
- `lot_positions`/`lot_committed`/FEFO queries use active allocations (`repository.py:217-256,309-390`);
  no runtime references to the retired columns remain (grep: only comments/tests).

### 2.3 Serial / transfer-order / cost columns — **verified**
- Catalog at 0040: **0** occurrences of the seven retired columns; 12 new guard triggers, 8 guard/helper functions.
- `TransferOrderOut` has no `posted_transaction_id`, `TransferOrderLineOut` no `qty_committed`,
  `SerialRegister` has no `customer_ref`/`specific_cost`; runtime OpenAPI reflects this.
- Grep of `app/` + `tools/` (excluding historical migrations/tests) finds no runtime use of the retired fields;
  only comments and the 0033/0034 fresh-build guards. `test_0033` skips the TO posted-link index/preflight only when
  the column is absent; on a dirty DB it still applies (verified logic and fresh migration run).
- W1-b residual is correctly stated: a COMPLETE backorder has no lot identity and does not reduce lot availability.

### 2.4 `cost_variance.fiscal_period_id` (W1-f) and `cost_ledger_entry.period_shifted` (W1-g/F2) — **verified, test gap**
- Writer: `ProcurementService._post_landed_cost_absorption_variance` reads the T-06 transaction's period and writes
  it on each variance (`procurement/service.py:4785-4812`). **My real T-06 probe** (actual landed-cost true-up via
  `test_landed_cost_true_up` helpers) printed: `variance.fiscal_period_id == txn.fiscal_period_id`
  (`02be8aec-…`, txn type T-06). Good.
- Gate: `cost_variance_fiscal_period` (`phase3_checks.py:5410-5416`): NULL → **2 violations** (`null_period=1`,
  `mismatch_with_transaction_period=1`); correcting to the txn period → **0** (`variance_total=1`). Good.
- F2: my rerun of the review-13 shifted-posting probe at 0040 printed
  `SHIFT cost entries: [('52e386…', '2026-11-01', True)]` — cost entry now follows the transaction's
  `period_shifted`; C-20 compares entries to their transaction. 5/5 fiscal probes pass.
- **M2:** no automated test asserts `cost_variance.fiscal_period_id` or exercises the
  `cost_variance_fiscal_period` component (no test file mentions the column; `grep cost_variance`
  over `app/tests/integration/phase3`, `test_phase3_checks.py` → none). OPEN-DECISIONS W1-f says "C-20 gate tests;
  … C-20 passes on … cost_variance rows created by landed true-up tests now carry a period" — the landed suites do
  not assert the new column. Add a direct assertion + a NULL-period gate negative test (I verified both manually).

---

## 3. W3 (scheduler/F3) and W4 (posted immutability)

### 3.1 W3 — **verified, with M4**
- `test_worker_reconcile_balances_evidence.py` is real: fresh temp DB → `alembic upgrade head` → seeded tenant →
  subprocess `python -m app.worker --job ledger.reconcile_balances --tenant … --no-definition` → asserts
  `succeeded`, `balances >= 5`, detail mismatches 0, `availability_mismatch=0`, `over_committed_balances >= 1`.
  It passed in my phase3 run (19 tests). The external-scheduler topology is documented in
  `deployment/HEADLESS-READINESS.md`; that is an honest scope statement (no in-process scheduler).
- F3: `availability_mismatch` now compares `qty_available` with `GREATEST(qty_on_hand − qty_committed, 0)` and
  reports `over_committed_balances` separately (`handlers.py:174-263`). On my serial-only real-writer tenant the
  worker returned `balances=2, availability_mismatch=0, over_committed_balances=1, detail_balance_mismatch=0`.
- **M4:** `qty_available` is a **generated column** (`ALWAYS AS GREATEST(qty_on_hand - qty_committed, 0)` — checked
  in `information_schema`), so the F3 comparison is a tautology (always 0) and the worker test's
  `availability_mismatch == 0` assertion cannot detect anything. The metric is now dead; the useful signal is
  `over_committed_balances`. Also, that `over_committed_balances` uses the same aggregate-row comparison as B1
  (reports 1 on my valid serial-only commitment). Non-gating, but fix both together.

### 3.2 W4 — **verified** (independent probe `inv_p14_probe`, own DB/tenant)
| Probe (asyncpg/SQL or API) | Observed |
|---|---|
| PATCH posted adjustment via API | 409 `INVALID_STATE_TRANSITION` |
| `UPDATE inventory_adjustment SET memo=…` (POSTED) | blocked: "document … in status POSTED is immutable after posting: only POSTED -> REVERSED …" |
| `DELETE` posted adjustment | blocked: "posted/terminal document … cannot be deleted; reverse it or use an audited maintenance exception" |
| `SET LOCAL app.immutable_maintenance='p14-w4-posted-override'` + UPDATE memo | allowed; memo changed; `platform.audit_event` row `immutability.maintenance_override`, resource `inventory_ledger.inventory_adjustment` |
| `POST /inventory-adjustments/{id}/reverse` | 200, status → REVERSED; then UPDATE/DELETE blocked |
| cost_variance OPEN → CLOSED | allowed (`status+detail+updated_at/updated_by/version`) |
| cost_variance amount UPDATE while OPEN; CLOSED→OPEN; DELETE | blocked; "immutable except OPEN -> CLOSED" / "DELETE is not permitted" |
| cost_variance DELETE under maintenance override | allowed + audit row |
| append-only `inventory_transaction` memo UPDATE | blocked ("append-only table … set app.immutable_maintenance …") |
| same under maintenance GUC | allowed + audit row (action/resource/op/reason/db_user/txid present in `diff`) |
| whitespace-only GUC | still blocked (btrim → NULL) |
| TO after approve: `in_transit_ownership` UPDATE, line `qty_requested` UPDATE | blocked ("identity/quantity fields are immutable after approval") |
| TO after approve: line DELETE, TO DELETE | blocked ("non-DRAFT order"/"status APPROVED cannot be deleted") |
| TO identity change under maintenance override | allowed + audit row |
| Writers still work | my W1 probe did real TO create → submit → approve → fulfil → receive; full integration reversals/counts/imports/TO-close/costing all pass |

Additional checks: `platform.audit_event` is itself append-only via `platform.reject_mutation` — which 0040 does
**not** replace (only the six owning schemas are replaced), so override audit rows cannot be removed via the GUC;
all override audit rows I inspected carry reason, operation, db_user and txid. `counts.inventory_count` gets the
same posted-document guard and the old `reject_posted_count_change` is removed; downgrade restores the old count
guard. `consignment_ownership_transfer` may still backfill `vendor_bill_id` while POSTED (trigger arg), as documented.

**M1 (finding):** `guard_posted_document` returns NEW immediately for `POSTED → REVERSED` (`0040:180-182`)
**before** computing `v_changed`; a same-statement field edit rides the reversal transition with no maintenance
override/audit. Direct probe (rolled back): `UPDATE inventory_ledger.inventory_adjustment SET status='REVERSED',
memo='silent-edit' …` → `REVERSED|silent-edit`, `UPDATE 1`. Also a bare status flip is possible at DB level without
the compensating reversal transaction — the trigger cannot verify that; the API writer is the authority. Since the
decision says "only POSTED→REVERSED is allowed", restrict the reversal branch to an allowlist
(`status, scope, updated_at, updated_by, version`; `scope` is needed by `cost_revaluation` reversal, which adds
`reversal_transaction_id` to `scope`; landed/cogs/adjustment writers only change status/updated_at/version), or
explicitly document that the DB guard permits concurrent edits on the reversal transition and that reversal
transaction integrity is API-enforced. Low risk with trusted DB access; not a data corruption observed through any
writer.

**M5 (accepted risk):** 0040 has **no preflight/guard** for the destructive column drops (unlike 0037/0038): a dirty
0039 DB upgrades and silently loses values in the seven retired columns; downgrade restores shapes but not data
(the migration docstring and OPEN-DECISIONS W2 say so, and the user authorized deletion). Fresh rebuild is the
supported path; a `NOTICE`/count preflight would make the data loss explicit but is not required for the exit.

**M6 (accepted design):** `app.immutable_maintenance` is an ordinary session GUC any DB session can set; there is no
role/privilege gate. Overrides are logged in an append-only audit table, and no application path sets the GUC, so
this is an audited break-glass rather than a hard permission. This matches the W4 decision; note it explicitly as
a trusted-DB-operator assumption.

---

## 4. Migration 0040, W5, F1–F6, N1–N3, R1, I-05

### 4.1 Migration 0040 — **verified** (fresh, downgrade, re-upgrade; my `inv_p14_mig`)
- Fresh head-0040: 40 revisions ending `0040_phase3_closure`; retired columns absent; 12 guard triggers;
  helper functions present; V-17 columns = `expiry_date, inventory_status_id, is_active, item_id, item_name,
  item_number, location_code, location_id, lot_id, lot_number, qty_on_hand, status_code, tenant_id` (no
  qty_committed/qty_available); V-18 has no `customer_ref`.
- **Downgrade to 0039** (`alembic downgrade 0039_serial_projection_writers`, exit 0): 7 columns restored
  (`balance_lot.qty_committed/expiry_date`, `serial_number.customer_ref/specific_cost`,
  `serial_number_history.customer_ref`, `transfer_order.posted_transaction_id`, `transfer_order_line.qty_committed`);
  `ck_balance_lot_committed` and `ck_serial_number_ck_serial_specific_cost` present; `ix_balance_lot_expiry` and
  `uq_transfer_order_posted_txn` index present; guard triggers removed except the restored old count guard
  (`reject_posted_count_change` + before-UPDATE trigger); helper/guard functions gone; `reject_mutation` bodies have
  no `immutable_maintenance`; V-17/V-18 restored with retired columns.
- **Re-upgrade to 0040** (exit 0): retired columns absent again, 12 triggers, new reject_mutation bodies.
  `test_0040_phase3_closure.py` (3 tests) passed; my probe agrees. Data is not restored by downgrade (documented).
- `test_0040`'s `assert "ck_serial_specific_cost" not in serial_checks` checks a name that never existed (actual:
  `ck_serial_number_ck_serial_specific_cost`; metadata/downgrade use the actual name) — vacuous assertion (**M9**).

### 4.2 W5 exceptions — **justified; one gate has B1**
- C-02b legacy zeros (cutoff env; fresh rebuild → 0), C-04 unbinned remainder (NetSuite does not require bins on
  positive receipts/adjustments), C-15 null legacy doc numbers (no backfill; duplicates gated), C-20 non-OPEN refs
  (row-state audit cannot prove posting-time OPEN), unposted landed NULL (by design), C-21 unpublished events
  (relay state), C-19 target-only events, C-14/C-16 catalog-only, C-09/C-13 informational, C-17 declared states:
  each is a genuine non-gating observation or documented repo difference, not a hidden bug found in my probes.
- C-05 lot unowned columns **closed** (retired/derived); C-20 cost_variance + cost-entry `period_shifted`
  **closed** (verified); C-06 over-commit tightened **has the B1 false positive**.
- The clean fixture's C-06 assertions (`test_phase3_gates.py:122-129`: `over_committed_positions=1`,
  `over_committed_with_backorder=1`, `without_backorder=0`, violations 0) exercise only the backordered shape;
  the existing C-06 corruption (`mutate_c06`, `:415-420`) changes `qty_backordered` and hits the projection/bounds,
  not the new policy component. **M3:** no negative test and no lot/serial real-writer test for the new gating;
  that is why B1 escaped.

### 4.3 F1, F2, F3, F4–F6 — **verified**
- **F1:** predicate is now `l.qty_base <> 0` only (`phase3_checks.py:940-953`); my zero-value-line corruption
  produced C-02b FAIL 1 + C-10 FAIL 1; committed test asserts C-02b new-row violation (`test_phase3_gates.py:579-590`).
  (Only C-02b is asserted there; C-10 negative is not — **M9**.)
- **F2:** verified by the shifted-posting probe (§2.4); C-20 `cost_sql` flags `period_shifted` mismatch.
- **F3:** verified; see §3.1/M4 (false positive removed, metric is now tautological).
- **F4/F5:** `phase3_checks.py` header now gates all 22 incl. C-02b value-bearing lines; `baseline.md` residual 2
  corrected to 260 declared / 303 installed / 43 migration-only / 0 unlisted (I recomputed 0039→0040: 260 declared,
  303 installed, 43 listed, 0 unlisted); `PHASE3-STATUS` rewritten; `build_model.py` dev-tool residual remains
  (accepted).
- **F6:** `test_real_writer_gate_evidence.py` (1 test) drives real WIP + cost-version API flows on a fresh head DB,
  asserts C-19/C-21 PASS with non-zero metrics; passed in my phase3 run. (It does not cover lot/serial commitments —
  see B1; the claim "22/22 on real-writer tenants" is broader than this committed evidence.)

### 4.4 N1–N3 and R1 — **verified with my old adversarial probes (adapted to 0040)**
| Probe | Result |
|---|---|
| **N1** validate after PARTIAL with FAILED row | BEFORE: `PARTIAL, success=1, error=1, row2 FAILED/POSTING_FAILED`; validate → `PARTIAL, valid=0, error=1, posted=1, row_count=2`; AFTER unchanged; retry → 200 `PARTIAL posted0 failed1 success1 error1`; old probe now **1 passed** (previously failed `error_count 0`). |
| **N2** legacy POSTED row linked to a wrong same-batch T-07 | POST → `reset_unlinked_rows=1, success=1, error=0, status=POSTED`; row POSTED with real entity + txn; old-probe assertion expecting the bug now fails (`rows[1].entity_id` is set). The legacy wrong transaction still carries `import_batch_id` and is now unreferenced; `_assert_c12` reports one `bad_posted`/batch-reference violation in that synthetic dirty scenario. Fresh rebuild has no such rows; on a dirty DB the stale transaction needs manual resolution (consistent with fresh-rebuild-only). |
| **N3** replay POST | `replayed=True`, batch version 2→2, `finished_at` unchanged, `import.posted` events 1→1; probe **1 passed**. |
| **R1** under-restock backorder fulfilment | after fulfil: balance on_hand 2 / committed 4 / backordered 2 / available 0; low commitment ACTIVE qty4 backordered2 active_alloc2; high FULFILLED; job `availability_mismatch=0, over_committed_balances=1, detail_balance_mismatch=0`; manual reallocate 200 `{allocated_qty:2, backordered_qty:2}`; probe **1 passed**. (`over_committed_balances=1` here is the legitimate backordered state; non-gating.) |

### 4.5 I-05 — **closed for Phase 3 schema**
- `inventory-data-model/validate_model.py`: PASS 51/51, 87/87 tables.
- `tools/phase2_oracle.py --check` → **ORACLE MATCH**: 288 tables / 868 FKs / 830 unique-PK / **561 checks** /
  **1263 indexes** / 48 costing + 3 default partitions.
- `tools/inventory_baseline.py --no-row-counts --strict` → exit 0: `alembic=match core_tables=87/87
  core_partitions=57/57 migration_fks=43/43 installed_fks=303/303`; FK 303 = 260 metadata + 43 migration-only;
  **35 probes, 35 ok, 0 unavailable, 0 error, 0 rows**; RLS 87 with / 0 without / 174 core policies; retired probes
  PRJ-04, PRJ-05, TO-02 gone (PRJ-03 kept, now "owned balance value").
- `inventory-data-model` metadata no longer carries the retired columns/indexes/checks; `check_parallel_plan` and
  `feature_sets.py validate` OK at migrations=40; chain 40 ending 0040.
- Accepted residual: `build_model.py` (86-table literals / frozen Phase-2 appendix) not regenerated — dev tool only;
  `validate_model.py`, oracle and baseline are authoritative.

---

## 5. Regression, contracts, tests / no weakening

| Check | My run (fresh head-0040 container, own DSNs) |
|---|---|
| `pytest app/tests/migrations app/tests/contracts app/tests/unit` | **1142 passed, 0 failed, 0 skipped** = 90 migrations + 158 contracts + 894 unit |
| Targeted: `integration/phase3`, `integration/inventory_ledger`, `integration/traceability`, `invariants`, `unit/core_services/jobs`, `unit/inventory_ledger` | **302 passed, 1 skipped, 0 failed** (phase3 dir = 19: 17 gate + F6 + W3) |
| Full `app/tests/integration` (with PHASE3_CHECKS/BASELINE DSNs) | **548 passed, 7 failed, 4 skipped** — exactly the 7 known unrelated failures (platform_admin 1, outbox_jobs 2, finance_reference 2, reporting ATB 1, attachments 1); +8 vs review 13 |
| Contracts | export current; generate `written: []`; lint PASS 0/0; runtime **984 paths / 1262 ops**, aggregate **994 / 1273**, 11 skeletons, 0 mounted-not-declared; `contract_runtime_diff` `ok: true`; hashes after diff run OK |
| `validate_model` / chain / manifests / feature sets | 51/51; chain 40; parallel plan tasks=22 migrations=40; features valid 0 warnings |
| No fake POSTED found | imports 8 tests pass (incl. N1–N3); real-import flows populate T-07/adjustment/row/batch links; C-12 gate passes on clean + my full-gate tenants |

New/changed test counts (collected): `test_0040_phase3_closure.py` 3; `test_real_writer_gate_evidence.py` 1;
`test_worker_reconcile_balances_evidence.py` 1; `test_phase3_gates.py` 17; `test_imports_posting.py` 8 (was 5);
`test_commitments_allocation.py` 10 (+R1); `test_lot_balance_probe.py` 3; `test_numbered_api.py` 6; `test_worker.py` 11;
`test_inventory_baseline.py` 90; `test_phase3_checks.py` 9. Counts only increased; no test was removed/skipped/xfailed
in the changed files I inspected; the only "skips" are the same 4 integration / 1 targeted pre-existing skips.
Expectations updated for intentional schema/behaviour change (`qty_committed`/`posted_transaction_id` absent,
C-11 9 partial indexes, C-05 lot-master metric, 0033/0034 fresh-build column guards, oracle 561/1263, head 0040) —
not weakened. The one vacuous assertion is M9 above.

**Test gaps worth closing with B1:** no negative/positive lot or serial real-writer test for the tightened C-06
policy; no negative for `C-10 balance_value_projection` (F1's corruption does make C-10 fail, but the committed test
only asserts C-02b); no test for `cost_variance_fiscal_period`; no explicit negative for `cost_entry.period_shifted` mismatch (the fiscal shift fixture exercises the writer; a C-20 corruption test would help).

---

## 6. BLOCKER B1 — C-06 `policy_over_commitment` false positive on lot/serial allocations

**What I ran (two independent real-writer tenants on the disposable probe DB; all writes via the real API):**

1. **Serial-only** (tenant `062c928d-…`): T-01 receipt of 1 serial in a bin, value 5 → sales commitment qty 1
   (ACTIVE, allocated qty 1, `qty_backordered=0`). Valid state: 1 on hand, 1 committed.
   `tools/phase3_checks.py --tenant … --json` → **exit 1; 21/22 PASS**; only C-06 fails:
   `policy_over_commitment violations=1`, metrics `{over_committed_positions:1, over_committed_with_backorder:0,
   over_committed_without_backorder:1}`.
2. **Lot** (tenant `b4a10b43-…`, my W1 probe): lot item with T-07 lot adjustment qty 3 (L1=2, L2=1, value 30),
   commitment qty 1 fully allocated to a lot; plus receipt/TO/zero-value/value-only transactions.
   → **exit 1; 21/22 PASS**; only C-06 fails with the same metrics.
   The offending row: lot item `d9eb6433…` ON_HAND aggregate row **qty_on_hand 0 / qty_committed 1 /
   qty_backordered 0**, while the same key has 3 units on lot rows (L1 2, L2 1); the commitment is ACTIVE qty1,
   allocated qty1, no backorder. Key-level on-hand 3 ≥ committed 1 — **not over-committed**.

**Root cause** — `tools/phase3_checks.py::check_c06`, `policy_sql` (`:1553-1583`):
```
FROM inventory_ledger.inventory_balance b
LEFT JOIN commitment_backorders cb ON …item/location/status/ownership…
WHERE b.qty_class = 'ON_HAND' AND b.lot_id IS NULL AND b.serial_id IS NULL
```
and it counts `b.qty_committed > b.qty_on_hand` (`:1562-1564`). `qty_committed` is intentionally projected on the
ON_HAND **aggregate** row (lot/serial NULL — C-06's own `balance_commitment_projection`), but `qty_on_hand` for
lot/serial stock lives on the lot/serial rows. Whenever all on-hand stock is dimensioned (the normal case for
lot/serial items), the aggregate row has `qty_on_hand = 0` and any allocation makes `qty_committed > 0` → false
"over-committed without backorder". The clean fixture does not catch it because its only over-committed position is
a COMPLETE backorder (with `qty_backordered > 0`). This is a regression from the W5 tightening (it was report-only
before 0040 and would not have failed the gate).

**Required fix (suggestion):** evaluate over-commit at the stock key against **total ON_HAND across lot/serial +
aggregate rows**:
```
key_onhand AS (SELECT tenant_id,item_id,location_id,inventory_status_id,ownership, SUM(qty_on_hand) qty
               FROM inventory_ledger.inventory_balance WHERE qty_class='ON_HAND' [tenant] GROUP BY 1..5)
… FROM inventory_ledger.inventory_balance b JOIN key_onhand k USING (tenant_id,item_id,location_id,inventory_status_id,ownership)
  LEFT JOIN commitment_backorders cb …
 WHERE b.qty_class='ON_HAND' AND b.lot_id IS NULL AND b.serial_id IS NULL
   AND b.qty_committed > k.qty
```
(keep `qty_committed` from the aggregate row; compare to key total; over-commit-with-backorder remains allowed).
Apply the same key-level definition to the worker's `over_committed_balances` metric (M4). Then:
- add **positive** real-writer tests: serial-only receipt+commit → C-06 PASS; lot T-07+commit → C-06 PASS;
- add a **negative** test that creates genuine over-commit without a backorder (e.g., SQL lower `qty_on_hand`
  / raise committed on a clean fixture) → `over_committed_without_backorder >= 1`, exit 1;
- rerun `phase3_checks` 22/22 on clean + all real-writer tenants (WIP/cost-version, TO, serial, lot, import).

This is a surgical gate-SQL fix (no data/writer change), but it is **exit-blocking** because the central exit
claim ("22/22 gates on clean and real-writer tenants") is false without it, and normal lot/serial operations would
produce a failing gate.

---

## 7. Phase 3 exit assessment — what is met vs remaining

**Met (independently reproduced):** W1-a value ownership/gate; W1-b/c lot retirement/derivation+FEFO; W1-d/e serial
retirement; W1-h/i TO retirement; W1-f/g cost-variance period and cost-entry `period_shifted` writers/gates;
W2 fresh-rebuild-only decision (no full-copy claim; 35 probes; no legacy repair assertion); W3 worker CLI run and
F3 false-positive removal; W4 posted immutability + audited maintenance exception (modulo M1/M6); W5 per-item
decisions (modulo B1); D-01/D-13/D-14 decisions recorded; F1/F2/F4/F5/F6 fixed; N1–N3/R1 fixed; I-05 schema
consistency; oracle 561/1263, baseline 35 probes, validate 51/51, chain 40, contracts 158/984-1262/994-1273;
migrations 90, unit 894, integration 548/7 known/4 skip.

**Not met until fixed:**
- **B1** — C-06 policy gate false positive on valid lot/serial-allocated commitments; 21/22 on two real-writer
  probes; must fix + add tests + re-run 22/22 on real-writer lot/serial states.

**Remaining accepted residuals / waivers (no decision left open):**
- W2 fresh-rebuild-only: no production copy / `audit.after`; legacy 0013 serial history not rewritten; legacy
  C-02b zeros / NULL fiscal periods / NULL document numbers report-only/flagged on a copied DB; 0040's dropped
  column values are irreversibly lost on a dirty upgrade (no preflight; documented).
- W5 accepted exceptions: C-02b pre-cutover legacy zeros, C-04 unbinned remainder, C-15 null legacy doc numbers,
  C-20 non-OPEN refs + unposted landed NULL, C-21 unpublished events, C-19 target-only events, C-14/C-16
  catalog-only test coverage, C-09/C-13 informational metrics, C-17 declared extension states.
- W4 family scope: append-only facts + listed ledger/costing/count/TO documents; `wip_transaction`,
  `assembly_build`, `assembly_unbuild`, procurement header families keep prior behaviour; maintenance GUC is an
  audited break-glass (no admin CLI / privilege gate).
- Scheduler: external cron/RQ topology; worker CLI is the observation evidence (no in-process scheduler).
- D-13 reporting follow-up (stock ledger remains posting-line-level); `build_model.py` frozen-generator residual;
  7 pre-existing unrelated integration failures.
- Minor carried/dirty-path notes: N2 reset on a *wrong-link* legacy row leaves the old legacy transaction flagged
  by C-12 (fresh rebuild unaffected); allocation ordering is by lot id while FEFO plan is expiry-ordered (plan
  correct; not claimed as allocation policy); `over_committed_balances` job metric shares B1's aggregate-row
  semantics (non-gating).

**Exit wording if B1 is fixed:** "Phase 3 closed on the approved fresh-rebuild path (user waived real-copy), all
22 C-01..C-21 gates pass on clean + real-writer tenants, with the documented W5 exceptions and W2/W4 residuals; no
NetSuite parity, no legacy data." **Do not use the current "22/22 real-writer" claim until C-06 is fixed.**

---

## 8. Findings index

- **B1 (BLOCKER, exit):** C-06 `policy_over_commitment` false positive for lot/serial-allocated commitments;
  `phase3_checks.py:1553-1583`; serial-only and lot real-writer probes → 21/22, exit 1; clean fixture masks it.
- **M1 (MINOR):** `guard_posted_document` POSTED→REVERSED branch (`0040:180-182`) lets same-statement field edits
  (e.g. memo) pass without the maintenance audit; bare status flip needs no reversal txn at DB level; restrict
  `v_changed` allowlist (`status, scope, updated_at, updated_by, version`) or document API-only enforcement.
- **M2 (MINOR):** no automated test for `cost_variance.fiscal_period_id` writer or the
  `cost_variance_fiscal_period` C-20 component (decision text overstates "C-20 gate tests"); I verified both by
  probe (real T-06 equal periods; NULL → 2 violations, correct → 0).
- **M3 (MINOR):** tightened C-06 policy has no negative or lot/serial real-writer test; clean fixture only checks
  the backordered shape; existing C-06 corruption hits bounds/projection. This is why B1 escaped.
- **M4 (MINOR):** F3 `availability_mismatch` compares a generated column to its own generation expression → always
  0 (vacuous); `over_committed_balances` uses the aggregate-row comparison (reports 1 on valid serial-only commit).
- **M5 (MINOR/accepted):** 0040 has no preflight/count for destructive column drops; dirty upgrade silently drops
  values; downgrade restores shapes not data (documented; user-authorized; fresh rebuild expected).
- **M6 (MINOR/accepted design):** `app.immutable_maintenance` is settable by any DB session (no role gate); audit
  rows are append-only (`platform.reject_mutation` not relaxed) and include reason/op/db_user/txid; no app path
  sets it. Trusted-DB-operator assumption.
- **M7 (MINOR):** W4's NetSuite citations are accurate but narrower than the repo guard (transfer quote = use-item-
  cost preference; void quote = GL-impact changes; repo freezes all fields and uses reversal txns rather than
  zeroing). Label this repo-stricter difference explicitly; no parity is claimed.
- **M8 (MINOR/docs):** pre-0040 workstream docs (`gates.md` C-06 "report-only", C-05 lot unowned; `fiscal-c02b.md`,
  `serial.md`) still describe the old state and `PHASE3-STATUS` links them; OPEN-DECISIONS/PHASE3-EXIT are
  authoritative — add a "historical/superseded by OPEN-DECISIONS" banner. Also the phrase "22/22 … committed
  real-writer tenants" overstates committed evidence (F6 covers C-19/C-21 only; B1 proves the gap).
- **M9 (MINOR/test hygiene):** `test_0040` asserts absent `ck_serial_specific_cost` (actual name
  `ck_serial_number_ck_serial_specific_cost`; vacuous); no dedicated C-10 `balance_value_projection` negative
  (F1 corrupts it but only C-02b is asserted); C-06 `policy_over_commitment` samples are empty on failure.

---

## 9. Hygiene / evidence

- Container `inv-openrev-pg-2026` (`postgres:17-alpine`, `127.0.0.1:55465`, DB `inventory_test`, `inventory`/`inventory`)
  plus my probe DBs `inv_p14_probe`, `inv_p14_mig`; removed after. Scratch under `/tmp` only
  (`/tmp/p14_w1_probe.py`, `p14_w4_probe.py`, `p14_c06_serial_probe.py`, `p14_cv_writer_test.py`, logs/JSON).
- `git rev-parse HEAD` = `8058075`; `git status --short` = 186 entries at start; **no commit/push**; no production
  DB; `inv-s0-gate` untouched; `audit.before.json` untouched. Only this file was written by me.
- Contract artifacts: `sha256sum -c` after the diff run → OK; `contract-runtime-diff.json` rewritten to the same
  current content and verified.
- Probe evidence files: `/tmp/p14-w1-allgates.json` (lot tenant: 21/22, C-06), `/tmp/p14-c6s-all.json` (serial
  tenant: 21/22, C-06), `/tmp/p14-w4.out` (W4 matrix), `/tmp/p14-baseline.json`, `/tmp/p14-suited.log`,
  `/tmp/p14-targeted.log`, `/tmp/p14-integration.log`.

**Bottom line:** the decision-owner's closure work is substantively complete and its NetSuite citations check out;
W1–W5/F/N/R/I-05 are implemented or honestly accepted, and the 0040 migration, oracle/baseline/contracts and full
suites reproduce. **One exit-blocking regression remains: the newly gated C-06 over-commit policy misreads
lot/serial allocations and fails valid real-writer tenants (21/22). Fix the key-level on-hand comparison, add the
lot/serial positive and genuine over-commit negative tests, re-run the gates on real-writer states, and Phase 3 can
close on the fresh-rebuild path with the documented residuals/waivers.**
