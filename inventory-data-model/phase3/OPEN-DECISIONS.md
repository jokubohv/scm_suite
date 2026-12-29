# Phase 3 open decisions — binding closure record (task-38)

**Decision owner:** `p3-decision-owner` (user-authorized to delete/change legacy code, model/API fields, migrations, tests and docs)
**Date:** 2026-12-25 (America/New_York) · **Repository:** `/Users/jokubo/Documents/hive/scm_suite`, `main` @ `8058075` + uncommitted Phase 0/1/2/3 tree
**Migration head after this record:** `0040_phase3_closure` (40 revisions; no commit/push; no production DB; disposable Postgres only; `inv-s0-gate` untouched)
**Supersedes:** the "Phase 3 acceptance framing" in [DECISIONS.md](DECISIONS.md) and every open item in review 13 §7.2. **No Phase 4 work was started.**
**Review-14 follow-up (task-40, 2026-12-25):** independent [review 14](../verification/14-open-decisions-review.md) returned CHANGES REQUIRED
(1 BLOCKER / 0 MAJOR / 9 MINOR). **B1 is fixed** in `tools/phase3_checks.py` C-06 `policy_over_commitment` (stock-key ON_HAND = aggregate+lot+serial
rows) and in the worker `over_committed_balances` (M4); M1 (reversal field allowlist), M2 (cost-variance period test), M3 (C-06 negative + lot/serial
real-writer tests), M4 (honest generated-column note), M7 (repo-stricter labelling), M8 (stale docs/banners + precise evidence wording) and M9
(test hygiene) are addressed below (§8a). M5/M6 are recorded accepted residuals. Migration head unchanged: `0040_phase3_closure` (0040 amended
in place before commit: trigger body only — catalog/oracle unchanged).

This file is the **authoritative disposition** of every open Phase 3 item: W1–W5, D-01/D-13/D-14, F1–F6, N1–N3, R1 and I-05. Each section records the decision, the Oracle NetSuite evidence (URL + what the page says), what changed in code/migrations/tests, and the residual. NetSuite is cited as reference data only; where the repo deliberately differs the difference is labelled, and no NetSuite parity is claimed.

**External sources consulted for this record (Oracle NetSuite SCM/help):**

| Topic | Oracle URL |
|---|---|
| SCM root set (Supply Chain Management) | https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/set_N1734902.html |
| Inventory Transfer Orders | https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/section_N2308766.html |
| In-Transit Ownership (EXW/DAP) | https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/section_4813066512.html |
| Bin Management | https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/section_N2270284.html |
| Working with an Inventory Count | https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/section_N2299731.html |
| Reviewing Negative Inventory | https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/section_N2268458.html |
| Costing Methods | https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/section_N2191818.html |
| Costing Methods → Standard / Group Average (linked from above) | https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/section_N2199708.html · https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/section_4345703444.html |
| Lot Numbered Items | https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/section_N2235684.html |
| Serial Numbered Items | https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/section_N2230290.html |
| Voiding, Deleting, or Closing Transactions | https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/section_N563543.html |
| Set Auto-Generated Numbers | https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/section_N252198.html |
| Assessing Stock Levels | https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/section_N2262573.html |
| Handling Backorders | https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/section_N2263962.html |
| Reallocating Items | https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/section_N2263567.html |
| Inventory Allocation and Commitment Based on Status | https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/section_1517948058.html |

Local synthesis used as a secondary map only: [`../research/netsuite-reference.md`](../research/netsuite-reference.md). Prior decisions D-02..D-15 remain in [DECISIONS.md](DECISIONS.md); this file only changes the open items.

---

## 1. Decision summary

| ID | Open item | Decision | Implemented? |
|---|---|---|---|
| **W1-a** | `inventory_balance.value_base` unowned | **Own it**: derived detail-truth projection `Σ detail.value_base` of physical units at the balance key, single writer, gated by C-10 | ✅ code + gate + test |
| **W1-b** | `inventory_balance_lot.qty_committed` | **Retire** (drop column + API field); commitment is derived at the balance key from `inventory_commitment`; lot-grain committed is derived from active allocations where needed | ✅ migration 0040 + code |
| **W1-c** | `inventory_balance_lot.expiry_date` | **Retire column; derive from lot master** (`traceability.lot.expiry_date`) in `by-lot` API; V-17 already read lot master | ✅ migration 0040 + API |
| **W1-d** | `serial_number.customer_ref` / `serial_number_history.customer_ref` | **Retire** (drop both); customer↔serial is a sales/fulfillment fact, not a serial-master field; repo has no customer master; no writer | ✅ migration 0040 + API |
| **W1-e** | `serial_number.specific_cost` | **Retire**; repo's SPECIFIC/LOT costing is implemented by identity cost layers per cost object, not a serial-master cost field (documented deviation) | ✅ migration 0040 + API |
| **W1-f** | `cost_variance.fiscal_period_id` | **Assign one writer**: T-06 landed-cost absorption variance copies the variance transaction's fiscal period; **gate** in C-20 | ✅ procurement + C-20 gate |
| **W1-g** | `cost_ledger_entry.period_shifted` | **Assign one writer**: copy the posting transaction's `period_shifted` (F2); **gate** in C-20 | ✅ costing + C-20 gate |
| **W1-h** | `transfer_order.posted_transaction_id` | **Retire** (drop column + partial unique index + API field); D-09/M-14 stage links are the provenance authority | ✅ migration 0040 + code |
| **W1-i** | `transfer_order_line.qty_committed` | **Retire** (drop column + API field); `inventory_commitment` is the source; the column was stamped once at approval and never released | ✅ migration 0040 + code |
| **W2** | legacy repair / full-copy | **Fresh-rebuild-only policy** (data disposable), recorded; no production copy claimed; legacy rows are not backfilled; dead/obsolete probes and claims retired | ✅ docs + baseline probes |
| **W3** | scheduled job observation + F3/M4 | **External scheduler drives seeded jobs; observed run = real worker CLI**, committed as a test on a rebuilt DB; **F3 fixed**: `over_committed_balances` is key-level (aggregate committed vs total ON_HAND across aggregate+lot+serial rows — B1/M4); `availability_mismatch` is a generated-column shape invariant (honest M4 note) | ✅ code + tests |
| **W4** | posted immutability | **Immutable-after-posting, reversal-only + audited maintenance exception**: append-only facts; posted docs only `POSTED → REVERSED` and that transition may only change reversal audit/scope columns (`status,scope,updated_at,updated_by,version` — M1); DELETE denied; costs/variance/counts/TO guarded; override via `app.immutable_maintenance` writes `platform.audit_event` | ✅ migration 0040 + tests |
| **W5** | report-only gate exceptions | Decided per item (§6); two exceptions **closed** (lot unowned columns, cost-variance period), one **tightened** (over-commit without backorder is now gated **at the stock key — B1 fixed**), the rest **accepted with rationale** | ✅ gates/tests/docs |
| **D-01** | partitioning | Keep as built: no ledger partitioning; 3 DEFAULT + monthly maintenance for costing/serial; **F3** job observes. *Phase 4 P4-4a (0043) adds DEFAULT + monthly maintenance for the other 3 partitioned parents (audit_event, outbox_event, demand_history) and seeds real handlers — no ledger repartition.* | ✅ unchanged, re-confirmed; P4-4a closed at 0043 |
| **D-13** | reporting contract | Not a Phase 3 blocker; keep typed read models as built; full period-summary Stock Ledger / typed rows remain a post-Phase-3 reporting follow-up | ✅ recorded |
| **D-14** | IDs/sequences/DDL | Keep UUID4 + per-tenant `ledger_sequence`; one DDL authority = oracle/baseline at head 0040; no ID rewrite | ✅ recorded |
| **F1** | C-02b skips zero-value physical lines | **Fixed**: gate predicate no longer excludes `line.value_base = 0`; regression test added | ✅ |
| **F2** | cost-entry `period_shifted` always false | **Fixed** (same as W1-g) | ✅ |
| **F3** | `availability_mismatch` false positive | **Fixed** (same as W3) | ✅ |
| **F4** | stale runner docstring | **Fixed**: top docstring + C-05/C-10/C-11/C-20/C-18 specs updated | ✅ |
| **F5** | stale status docs | **Fixed/retired**: PHASE3-STATUS, PHASE3-EXIT, baseline residual 2, counts residual 3, DECISIONS framing | ✅ |
| **F6** | C-19/C-21 fixture-only evidence | **Fixed/expanded**: committed real-writer test drives WIP (**22/22**) + cost-version (**22/22**; initial item_cost + matching IN cost-ledger entry seeded, versions/T-24 real writers) on a fresh head DB; `test_real_writer_gate_matrix.py` adds serial-only, lot, transfer-order and import real-writer tenants at **22/22** | ✅ |
| **N1** | validate-after-failure PARTIAL/error_count | **Fixed**: `validate_import` no longer flips FAILED rows to VALID; counts stay C-12-consistent | ✅ + test |
| **N2** | weak "linked" predicate | **Fixed at runtime**: reset now requires the full row→T-07→POSTED IMPORT adjustment→row chain; 0038 preflight stays pre-DDL (cannot see added columns) | ✅ + test |
| **N3** | replay POST bumps version/re-emits event | **Fixed**: pure replay is a no-op (no batch update, no duplicate event) | ✅ + test |
| **R1** | under-restock backorder fulfilment over-allocates | **Fixed**: after fulfilment, an over-allocated stock key is rebuilt in priority order (only when allocations > on-hand) | ✅ + test |
| **I-05** | metadata↔DDL drift | **Closed for Phase 3 fields** at 0040 (oracle regenerated; metadata == installed; baseline strict); frozen Phase-2 appendix / `build_model.py` generator remains an accepted dev-tool residual | ✅ recorded |

---

## 2. W1 — unowned / legacy projection fields

### W1-a `inventory_balance.value_base` — OWN (derived detail-truth projection)

**NetSuite.** NetSuite tracks per-location quantity *and value* (Inventory Asset / Inventory in Transit); value is a costing result, not an independent quantity fact: "the cost shown on the transaction that brings the item into inventory" ([Costing Methods](https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/section_N2191818.html)); transfers move value from Inventory Asset to Inventory in Transit and never post COGS ([Inventory Transfer Orders](https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/section_N2308766.html)); bins do **not** carry cost ("item costing is not calculated per bin", [Bin Management](https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/section_N2270284.html)).

**Decision.** `inventory_balance.value_base` is an **owned, derived projection**: the value of the physical units at that balance key = `Σ detail.value_base` over physical lines, analogous to `qty_on_hand = Σ detail.qty_base`. The single writer is `LedgerService._apply_balance_deltas` (`app/modules/inventory_ledger/service.py`), in the same transaction as the line/detail insert; reversals and transfers flow through the same path. Costing facts (`costing.item_cost`, `cost_ledger_entry`, `cost_layer`; the repo-only `group_average_balance` mirror was later removed by P4-1/0041) remain the **canonical valuation store** (D-07); `balance.value_base` is not an independent valuation authority and does not include value-only postings (T-24/T-26/etc.), which are valuation facts in costing. Gate **C-10 `balance_value_projection`** checks `balance.value_base = Σ detail.value_base` at the full `(tenant,item,location,status,ownership,qty_class,lot,serial)` key on physical lines (`qty_base <> 0`).

**Implementation.** `service.py::_apply_balance_deltas` value deltas → balance INSERT/ON CONFLICT; no schema change. **Tests/evidence:** `tools/phase3_checks.py::check_c10` + `test_phase3_gates.py::test_clean_fixture_all_gates_pass` (C-10 balance value 0 mismatches); `test_lot_balance_probe.py::test_balance_value_is_owned_and_by_lot_expiry_comes_from_lot_master` (real receipt value 20 for 5×4).

**Residual.** Value-only revaluations/landed costs change `item_cost`/cost journal, not the quantity-position balance value; that is by design (D-07) and documented in the C-10 note. No cross-check `Σ balance.value = item_cost.value` is gated (costing grains, group/in-transit policy make that a separate design question).

### W1-b `inventory_balance_lot.qty_committed` — RETIRE

**NetSuite.** "Using either bins feature, item costing is not calculated per bin. Only on-hand quantity is tracked per bin. Available, committed, backordered, and ordered quantities are also not tracked per bin" ([Bin Management](https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/section_N2270284.html)). Committed quantity is an order/availability fact ("Quantity Committed: Quantity promised to customers on approved sales orders that are not yet fulfilled", [Assessing Stock Levels](https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/section_N2262573.html)); the repo's D-03 derives it at the `(item,location,status,ownership,qty_class)` balance key from `inventory_commitment` rows.

**Decision.** Retire the column: commitment is **not** a lot-grain projection. Where a lot-specific view is needed (`lot_committed`, `lot_positions`, FEFO), the repo derives the lot committed quantity from **active `inventory_commitment_allocation` rows that reference the lot** (`released_at IS NULL`, commitment ACTIVE/PARTIALLY_FULFILLED); unallocated/backordered demand has no lot identity and is not attributed to a lot. This is a documented repo difference from NetSuite's Inventory Detail, which can show availability by lot/serial at the attribute grain, but which also does not track committed per bin.

**Implementation.** migration `0040_phase3_closure`: drop `inventory_balance_lot.qty_committed` (+ `ck_balance_lot_committed`); metadata; `BalanceLotOut.qty_committed` removed; `LedgerService._apply_balance_deltas` insert column removed; FEFO/positions/committed read paths derive from allocations; reporting V-17 no longer projects it (`qty_available` removed with it); baseline probes PRJ-04/TO-02 retired. **Tests:** `test_numbered_api.py::test_numbered_validate_and_fefo_plan`, `test_phase3_gates.py::test_lot_mismatch_detected` (no `lot_unowned_columns`, `lot_master_expiry_source` present), `test_0040_phase3_closure.py`, C-05 gate.

**Residual.** FEFO/`lot_committed` only see allocation-attributed demand; a COMPLETE backorder has no lot and therefore does not reduce lot availability (same limitation the retired column had — it was always 0).

### W1-c `inventory_balance_lot.expiry_date` — DERIVE FROM LOT MASTER

**NetSuite.** "Lot numbered item records track the quantity of items and the specific cost for each lot ... On the lot number record, you can identify an expiration date and enter notes about the lot." ([Lot Numbered Items](https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/section_N2235684.html)). Expiry is a lot-master attribute, not a balance projection.

**Decision.** Drop `inventory_balance_lot.expiry_date` (+ `ix_balance_lot_expiry`); the API `GET /api/v1/inventory/balances/by-lot` joins `traceability.lot` and returns `lot.expiry_date`; the V-17 `v_lot_expiry` view already read `l.expiry_date` and now also drops `qty_committed`/`qty_available`; C-05 reports `lot_master_expiry_source` (report-only) instead of gating a duplicate column. The `BalanceLotOut.expiry_date` API field is retained (now canonical, derived).

**Implementation.** migration 0040 (drop column/index; recreate V-17); `service.py::balance_by_lot` join; `views.py` V-17; C-05. **Tests:** `test_lot_balance_probe.py::test_balance_value_is_owned_and_by_lot_expiry_comes_from_lot_master` (lot expiry `2028-12-31` from lot master, no `qty_committed` in the item), `test_phase3_gates.py` C-05 (lot master expiry metric = 1, clean fixture lot expiry set), `test_0040_phase3_closure.py`.

**Residual.** None functional; a copied DB whose lot master expiry is NULL will show NULL (same as before; the old column was never written).

### W1-d `serial_number.customer_ref` / `serial_number_history.customer_ref` — RETIRE

**NetSuite.** "Customer records show the serial numbers of items purchased by each customer to reference for returns or entering cases" ([Serial Numbered Items](https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/section_N2230290.html)). The customer↔serial relationship is a **sales/fulfillment** fact exposed through the customer record and transaction history, not a field the receipt writer fills in on the serial master.

**Decision.** Retire both `serial_number.customer_ref` and `serial_number_history.customer_ref`: the repo has no customer/sales master in scope, no writer populates them from ledger events, and a free-text field with no owner is a dead placeholder. Customer linkage remains on the sales/fulfillment document side (out of the inventory model's scope). The `customer_ref` filter/param on serial list/register and the `V-18` column are removed with the column.

**Implementation.** migration 0040; metadata (`traceability_numbered/tables.py`); `service.register_serial` / `repository.list_serials` / router `SerialRegister` + query params; reporting V-18; contracts regenerated. **Tests:** `test_0040_phase3_closure.py` (columns absent); existing serial/numbered suites pass.

**Residual.** No serial↔customer lookup in the repo (documented; customer master is outside this model).

### W1-e `serial_number.specific_cost` — RETIRE

**NetSuite.** Costing method **Specific** "uses the exact cost of a serial number you enter"; **Lot Numbered** tracks the specific cost per lot ([Costing Methods](https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/section_N2191818.html), [Lot Numbered Items](https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/section_N2235684.html)). NetSuite's *implementation* of specific cost is the identity costing; it is not a manually maintained serial-master field that the receipt writer fills.

**Decision.** Retire `serial_number.specific_cost`. The repo's SPECIFIC/LOT costing is implemented by **identity cost layers per cost object** (`costing.cost_layer` + `cost_layer_consumption`, D-08/D-07; see `test_costing_methods_golden.py::test_specific_cost_uses_identity_layer` and the dependency block for a SPECIFIC item without numbered inventory). A parallel serial-master cost field was never read by the cost engine and had no automatic writer. This is a deliberate structural difference (explicit cost layers vs NetSuite's internal identity costing), labelled as such.

**Implementation.** migration 0040 (`specific_cost` + `ck_serial_specific_cost` dropped); metadata; `SerialRegister.specific_cost` / `register_serial` param removed; contracts regenerated. **Tests:** `test_0040_phase3_closure.py`; costing invariants unchanged and pass.

**Residual.** A manual per-serial override cost is not supported; specific/lot costing derives cost from the cost layer linked to the serial/lot cost object.

### W1-f `cost_variance.fiscal_period_id` — WRITER + GATE

**NetSuite.** Standard costing generates purchase-price/production variances; both costing and period context matter ([Standard Costing](https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/section_N2199708.html) — "Purchase price variances are generated during the procurement process. Production quantity and cost variances are generated during the production process."). A variance belongs to the posting period of the transaction that generated it.

**Decision.** The **T-06 landed-cost absorption variance posting** (`ProcurementService._post_landed_cost_absorption_variance`) is the single writer: it reads `fiscal_period_id` from the just-posted `inventory_transaction` and writes it on each `cost_variance` row. C-20 now **gates** `cost_variance.fiscal_period_id`: non-null, resolvable, and equal to the linked transaction's period when a transaction exists (the old report-only residual is closed).

**Implementation.** `app/modules/procurement/service.py` (variance creation); `tools/phase3_checks.py::check_c20` (`cost_variance_fiscal_period` component gating; `variance_sql`/`variance_sample_sql`); `phase3_checks` C-20 spec. **Tests:** existing landed-cost true-up/bill-reversal suites + C-20 gate tests; `test_real_writer_gate_evidence` drives cost versions; C-20 gate passes on empty and real-writer data (cost_variance rows created by landed true-up tests now carry a period).

**Residual.** Any future variance writer must set `fiscal_period_id`; the C-20 gate will flag a NULL. Only `LANDED_COST_ABSORPTION` variance creation exists today (single caller).

### W1-g `cost_ledger_entry.period_shifted` (F2) — WRITER + GATE

**NetSuite.** Posting into the correct period matters; closed-period corrections are done via adjustments/reopening rather than editing posted transactions ([Costing Methods](https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/section_N2191818.html): "If there are closed periods ... you need to create an inventory adjustment ..."; [Voiding/Deleting](https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/section_N563543.html): after void "you can't make changes that have general ledger impact ... including changing the posting period"). The repo's M-23 rule shifts a CLOSED-period posting to the earliest later OPEN period and flags it `period_shifted`.

**Decision.** `cost_ledger_entry.period_shifted` is written from the posting transaction's `period_shifted` in both cost-journal paths: `LedgerCostingAdapter.value_line` (physical posting) and `record_value_document` (value-only T-19/T-24..T-28) → `CostingRepository.persist_value_result(period_shifted=...)`. C-20 now gates: `period_shifted ⇒ fiscal_period_id` non-null, and `cost_ledger_entry.period_shifted = inventory_transaction.period_shifted` for linked entries (F2 fixed and gated).

**Implementation.** `app/modules/costing/repository.py::persist_value_result`; `app/modules/inventory_ledger/costing.py::value_line` / `record_value_document`; `app/modules/inventory_ledger/service.py` passes `validated["period_shifted"]`; C-20 `cost_sql`/`cost_sample_sql` flags `shifted_without_period` and `period_shifted_mismatch_with_transaction`. **Tests:** `test_fiscal_period_gate.py` shifted-posting case now exercises the cost-entry flag; C-20 gate tests pass.

**Residual.** A reversal/correction posted in an OPEN period is not `period_shifted` (R-06 already documented) — entries inherit that flag from their own transaction.

### W1-h `transfer_order.posted_transaction_id` — RETIRE

**NetSuite.** "Transfer orders you create and process are linked to any related item fulfillments and to item receipts" ([Inventory Transfer Orders](https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/section_N2308766.html)) — multiple stage transactions per order; one column cannot represent multiple T-11 receipts. The repo's D-09/M-14 stage-link table (one row per line+role) is the provenance authority.

**Decision.** Retire the column, its partial unique index and the `TransferOrderOut.posted_transaction_id` field. `transfer_order_stage_link` remains the only provenance authority; C-11's posted-link union and partial-unique-index expectation (now 9) exclude transfer orders; C-18 notes updated. `TO baseline probe TO-02` retired.

**Implementation.** migration 0040 (drop unique index + column); metadata (transfer_order now lists only document_number/status/transaction_date/memo explicitly, not `_common_doc()`); API schema; `phase3_checks.py` C-11; baseline probes; tests. **Tests:** `test_transfer_order_flow.py` asserts the field is absent; `test_phase3_c06_c07_c09_c18.py`; `test_0033`/`test_0034` updated for the retired link (0033 skips the retired table on fresh builds so old migrations still run on live metadata); `test_0040_phase3_closure.py`.

**Residual.** None; stage links + immutable ledger keep full provenance. (A copied pre-0040 DB loses only the never-written column.)

### W1-i `transfer_order_line.qty_committed` — RETIRE

**NetSuite.** "When a transfer order is approved ... Items are committed out of the source location's inventory"; "Only available stock can be committed to transfer orders" ([Inventory Transfer Orders](https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/section_N2308766.html)). The repo's source of commitment is `inventory_commitment` (D-03), not a line column.

**Decision.** Retire the column and `TransferOrderLineOut.qty_committed`. The approve writer no longer stamps it; outstanding transfer-order commitments are the `inventory_commitment` rows (released on close/cancel, consumed on fulfilment). **Implementation:** migration 0040; `documents.py::approve_transfer_order`; metadata; API schema; other code/tests updated (`qty_committed` assertions now check the commitment row or that the API field is absent). **Tests:** `test_transfer_order_flow.py`, `test_phase3_c06_c07_c09_c18.py`, `test_0040_phase3_closure.py`. **Residual:** none.

### Other placeholders checked (no change)

`inventory_in_transit.value_base` / `expected_receipt_date` are written by the T-10 fulfilment writer (W1 review list); `inventory_balance.qty_on_order`, `qty_backordered`, `qty_committed` are derived by the transfer/commitment writers; `transfer_order_line.qty_closed` is written on close/cancel. No other always-placeholder column was found in the review-13 W1 list.

---

## 3. W2 — legacy data repair / full-copy policy

**Decision: fresh-rebuild-only.** The user has stated SCM data is disposable and waived a real production copy. Phase 3 closes on the **fresh rebuild path**:

- No production copy, no `audit.after` on a restored copy, and no claim that legacy production rows were repaired. Legacy 0013 serial history is **not** rewritten to the 0039/0013 bin/IN_TRANSIT shape; legacy C-02b all-zero detail rows and legacy NULL fiscal periods are not backfilled (append-only facts; C-02b/C-20 report them as legacy exceptions/flag them); M-05 document-number backfill is not performed.
- The `0040` retirements are **irreversible for existing values** on a dirty upgrade (the dropped columns are unowned placeholders; a copied DB would lose those values). Downgrade restores the column shapes but not the dropped data. Fresh rebuild is the supported path.
- Targeted repair code is retained where it is part of the delivered writer contract, not as a full-copy claim: import legacy fake-POSTED rows are reset and re-posted for real (D-10/R-01, with the N2 tightening), and 0037/0038 preflights remain (dirty-upgrade guards). No vague "repair/backfill" claim remains in the exit record.
- Baseline probes that only existed to observe retired placeholder columns (`PRJ-04`, `PRJ-05`, `TO-02`) were retired; `PRJ-03` now describes the owned balance value; probe total 38 → **35**.

**Evidence:** `PHASE3-STATUS.md`, `PHASE3-EXIT.md`, baseline run `35 total, 35 ok`; migration 0040 docstring/downgrade note. **Residual:** no legacy data remediation; legacy rows remain as flagged by C-02b/C-20/C-15 reports. Not a NetSuite concept (data migration is internal).

---

## 4. W3 — scheduled job observation + F3

**NetSuite.** NetSuite's scheduler (Scheduled Scripts / suite scheduler) is an execution platform; the repo's design is **external scheduler/RQ cron + worker registry** (`platform.jobs.scheduler` is a documented no-op: "external scheduler/RQ cron drives due jobs; this worker executes resolved job names"). NetSuite does not define this deployment topology.

**Decision.** (a) Keep the external-scheduler design: the seeded cron metadata for `ledger.reconcile_balances` is `15 2 * * *` / 1800s (migration 0008); the worker executes the handler by name; documented in `deployment/HEADLESS-READINESS.md` §4.5 with the concrete command `python -m app.worker --job ledger.reconcile_balances --tenant <tenant_uuid>`. (b) **Observed run** on a rebuilt DB: committed integration test executes the real worker CLI against a fresh head DB + seeded clean tenant and asserts non-vacuous, clean results. (c) **F3 fixed / M4** in `ledger_reconcile_balances_job`: `qty_available` is a **generated column** (`ALWAYS AS GREATEST(qty_on_hand - qty_committed, 0)`), so `availability_mismatch` comparing it to that same expression is a **schema-shape invariant (always 0 on a healthy DB), not evidence of correct over-commit** — the handler docstring and OPEN-DECISIONS now say so. The meaningful signal is `over_committed_balances`, now **key-level** (B1/M4): aggregate-row `qty_committed` compared with total `SUM(qty_on_hand)` across aggregate+lot+serial ON_HAND rows at `(item,location,status,ownership)`; over-commit with a backordered commitment is policy-allowed (non-gating), over-commit without one is a C-06 gate failure.

**Implementation.** `app/core/jobs/handlers.py::ledger_reconcile_balances_job`; tests `app/tests/integration/phase3/test_worker_reconcile_balances_evidence.py`, `test_reconcile_balances_job.py::test_reconcile_job_availability_is_policy_aware_for_over_commit`, `test_worker.py` key set. **Evidence (worker CLI, fresh DB + clean fixture):** status `succeeded`; `balances >= 5`, `detail_balance_mismatch=0`, `missing_balances=0`, `mismatched_balances=0`, `negative_balances=0`, `availability_mismatch=0` (schema invariant), `over_committed_balances >= 1` on the COMPLETE-backorder clean fixture. A serial-only commitment (1 on-hand serial, committed 1) now reports `over_committed_balances=0` and passes C-06 (review-14 B1).

**Residual.** No in-process scheduler was added (external dispatch remains a deployment concern); the worker run is the "job executes/observed" evidence. A future scheduler daemon is outside Phase 3.

---

## 5. W4 — posted immutability (I-03) — implemented

**NetSuite.**
- **Voiding/deleting:** "Voiding a transaction sets its total and all its line items to 0 but doesn't remove it from the system. This is the preferred way to cancel an existing transaction because the audit trail is preserved. **After you void a transaction, you can't make changes that have general ledger impact to the original transaction, including changing the posting period.**" "You can't delete a transaction if: The transaction is linked to other transactions ... The transaction is in a closed accounting period." "NetSuite does not retain the details of a deleted transaction. However, the audit trail includes a record that the transaction was deleted." ([Voiding, Deleting, or Closing Transactions](https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/section_N563543.html)).
- **Transfers:** "After the transfer order is approved, this setting cannot be changed" ([Inventory Transfer Orders](https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/section_N2308766.html)). **Counts:** "you cannot edit quantities or results of a count in Completed/Pending Approval status" and "The count is final and the status becomes Approved" ([Working with an Inventory Count](https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/section_N2299731.html)).

**Decision.** Immutable-after-posting with a **reversal-only transition** and a single **audited maintenance exception**:

1. **Append-only facts** (`inventory_transaction`, `_line`, `_detail`, `cost_ledger_entry`, `cost_layer_consumption`, `serial_number_history`, `inventory_count_snapshot`, `inventory_count_recount`, and every other table already bound to a schema `reject_mutation()`): UPDATE/DELETE remain errors ("append-only table …"), **except** inside a transaction that sets `SET LOCAL app.immutable_maintenance = '<reason>'`. Every override writes a `platform.audit_event` row (`action='immutability.maintenance_override'`, `resource_type=<schema>.<table>`, `resource_id=<row id>`, `diff={operation, reason, db_user, txid}`, `actor_type='SYSTEM'`, `source='SYSTEM'`). No API exposes the GUC; it is a DB-operator/DBA repair path only.
2. **Posted ledger/costing documents** (`inventory_adjustment`, `inventory_worksheet`, `inventory_transfer`, `inventory_distribution`, `costing.cogs_adjustment`, `costing.landed_cost`, `costing.cost_revaluation`, `consigned.consignment_ownership_transfer`): once posted (`posted_transaction_id IS NOT NULL` or status in POSTED/REVERSED/VOID/CLOSED), the only allowed UPDATE is `POSTED → REVERSED` (the existing `/reverse` endpoints: compensating ledger transaction + document status). DELETE is denied; terminal rows are frozen; any other change needs the audited maintenance exception. Consignment transfer additionally allows the documented link-completion key `vendor_bill_id` while staying POSTED.
3. **`costing.cost_variance`**: immutable fact; only `OPEN → CLOSED` (status + `detail`) is allowed; DELETE denied.
4. **`counts.inventory_count`**: replaces the old POSTED-only UPDATE guard; posted rows are frozen, DELETE denied, terminal rows frozen (same maintenance exception).
5. **`transfer_order` / `transfer_order_line`** (multi-stage workflow documents, not single-post documents): identity/quantity fields (`from/to_location_id`, `in_transit_ownership`, `transfer_price`, line item/qty_requested/bins/lots/serials, …) are frozen once the order leaves DRAFT/PENDING_APPROVAL; only lifecycle/status/qty_fulfilled/qty_in_transit/qty_received/qty_closed/is_closed/closed_at may change afterwards; terminal orders/lines are frozen; non-DRAFT orders/lines cannot be deleted. The ledger facts and stage links remain the posting authority.
6. **Reversals tested:** the existing reversal suites (`test_transfer_order_flow` reverses, adjustment/worksheet/transfer reverse endpoints, cost revaluation/cogs/landed reverse, consignment reverse) run with the guards enabled; the new migration test directly asserts blocked/terminal/allowed transitions and the audit row.

**Implementation.** migration `0040_phase3_closure` (`platform.log_immutability_override`, replaced `reject_mutation` in six schemas, `guard_posted_document`, `guard_transfer_order`, `guard_transfer_order_line`, `guard_cost_variance`; triggers listed above); `test_0040_phase3_closure.py` (fresh-head blocked/allowed/audited transitions + downgrade). **Evidence:** `test_0040_phase3_closure.py` (3 tests) passes; full migration/integration suites pass under the guards (only the maintenance-probe GUC is used in the 0035 migration check loop and the C-11 gate-corruption probe).

**M1 (fixed):** the `POSTED → REVERSED` branch now enforces the same changed-key allowlist as other posted edits: `status, scope, updated_at, updated_by, version` (plus trigger args such as `vendor_bill_id`). `cost_revaluation` may still write `scope` (reversal_transaction_id) on reversal; a same-statement business-field edit (e.g. `memo`) is rejected and needs the audited maintenance exception. `test_0040_phase3_closure.py` asserts both (silent `memo` edit rejected; plain reversal + scope change allowed; terminal rows frozen).
**M7 (repo-stricter, labelled):** the NetSuite quotes are narrower than the repo guard. The "After the transfer order is approved, this setting cannot be changed" statement is about the *Use Item Cost as Transfer Cost* setting (Entering a Transfer Order); the repo freezes **all** identity/quantity fields of the TO/line after approval. The void quote is about changes with **GL impact**; the repo freezes **all** columns of a posted document and uses a **compensating reversal transaction** (voiding a document is not offered as a zeroing edit). The repo is deliberately **stricter** than the cited NetSuite rules; no parity is claimed.
**M5/M6 (accepted residuals):** 0040 has no preflight/count for the destructive drops (a dirty 0039 DB silently loses the seven retired placeholder columns; downgrade restores shapes, not values; user-authorized, fresh rebuild expected). `app.immutable_maintenance` is an ordinary session GUC with **no role/privilege gate** — a trusted-DB-operator break-glass; every override writes an append-only `platform.audit_event` row (reason/op/db_user/txid) and no application path sets the GUC.
**Residual / accepted alternative:** the maintenance exception is a session GUC, not a dedicated audited CLI (the audit row is the durable record). Value-only reassignments and standard-cost activation update `item_cost`/layers/cost versions, which are **mutable projections by design** (they are not posted ledger documents); only `cost_ledger_entry` facts are append-only. `transfer_order` is deliberately a guarded workflow document rather than a single-`POSTED` document (multi-stage receipts). No other posted-document family (`wip_transaction`, `assembly_build`, `assembly_unbuild`, procurement headers) was put under this guard in 0040 — they keep their existing append-only/status behaviour; noted as a follow-up if a uniform guard is wanted.

---

## 6. W5 — report-only gate exceptions, decided one by one

| Gate exception | Decision | Rationale / change |
|---|---|---|
| C-02b legacy all-zero details | **Accept as report-only legacy exception** (cutoff env `PHASE3_C02B_LEGACY_CUTOFF`) | Append-only details cannot be backfilled; fresh rebuild has zero legacy rows. **F1 fixed** so the gate now covers every physical line incl. `value_base = 0`. |
| C-04 unbinned remainder | **Accept as report-only** | NetSuite does not require bins on positive adjustments/purchases (Bin Putaway later) and only requires bins on sales/invoices/negative adjustments; repo `bin_required_on_txn` is unenforced. Gate still checks bin-vs-detail and `SUM(bin) <= balance`. |
| C-05 lot `qty_committed` / `expiry_date` | **Closed — no longer an exception** | 0040 retires `qty_committed`, derives expiry from the lot master; C-05 gates qty only and reports `lot_master_expiry_source` (report-only). |
| C-06 policy over-commit | **Tightened: allowed only with a backordered commitment; over-commit without backorder is now GATED at the stock key (B1 fixed)** | NetSuite: "Quantity Available is never tracked as a negative quantity ... You cannot commit items in an underwater state" and backordered = committed with no stock; COMPLETE mode backs the over-commit with `qty_backordered`. **B1:** `qty_committed` is on the ON_HAND aggregate row while lot/serial stock's on-hand is on lot/serial rows — the gate compares aggregate `qty_committed` with total `SUM(qty_on_hand)` across aggregate+lot+serial rows at the stock key (`key_onhand` CTE). `policy_over_commitment` gating=True; violations = `over_committed_without_backorder`; samples list violating rows with `key_qty_on_hand`. Clean fixture passes; serial-only/lot real-writer tenants pass 22/22; a genuine no-backorder over-commit fails. |
| C-15 null/blank document numbers (M-05) | **Accept as report-only** (no backfill) | NetSuite: "Auto-generated numbers are always enabled for transaction and document types" ([Set Auto-Generated Numbers](https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/section_N252198.html)). The repo assigns numbers on create/posting for its writable docs; legacy NULLs are not fabricated/backfilled (W2 fresh rebuild, append-only/identity risk); no writer intentionally posts an unnumbered doc in the fresh path. Duplicates remain gated. |
| C-20 non-OPEN period refs | **Accept as report-only** | Row-state audit cannot prove a period was OPEN at posting time; finance may close a period after posting; rejection at posting is covered by fiscal tests. |
| C-20 `cost_variance.fiscal_period_id` NULL | **Closed — now gated** | W1-f writer + `cost_variance_fiscal_period` gating component. |
| C-20 unposted landed costs with NULL period | **Accept as report-only** | DRAFT/APPROVED landed costs have no period until POST by design. |
| C-20 cost-entry `period_shifted` | **Closed — now gated** | W1-g/F2. |
| C-21 unpublished events | **Accept as report-only** | Outbox relay timing; event presence/identity is gated, `published_at` is relay state. |
| C-19 target-only events | **Accept as declared** | Events not emitted by a delivered writer stay target-only (documented in `manufacturing.md`); C-19 requires the delivered close/T-19/commitment/event set, not every declared event. |
| C-14/C-16 catalog-only | **Accept as residual** | C-14 is validated by oracle + migration tests (43 migration-only + 257 metadata FK declarations / 300 installed core FKs; orphan scan); C-16 by oracle/baseline partition assertions and migration/unit probes (at 0043: 6 parents, 92 partitions, 6 DEFAULT; minimum+contiguous-extension policy). Latest P4-4a tests include positive DEFAULT-row failure and extension acceptance; no per-gate arbitrary-DDL corruption test is added beyond task-54's probes. |
| C-09/C-13 informational metrics; C-17 extension states | **Accept as informational/declared** | C-09 holder interpretation is documented (D-02); C-13 informational metrics are not gates; C-17 explicitly allows declared/delivered extension states (e.g. count CANCELLED). |

---

## 7. D-01 / D-13 / D-14

- **D-01 partitioning:** keep as built — the ledger is not partitioned; `cost_ledger_entry`/`cost_layer_consumption` have 48 monthly partitions + DEFAULT; `serial_number_history` has 6 months + DEFAULT; monthly maintenance via `tools/ensure_partitions.py` + the 0036 functions. No NetSuite authority (internal design). **No change.**
- **D-13 reporting:** NetSuite Stock Ledger is a period-summary report ([Viewing the Stock Ledger](https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/section_4521145431.html)); the repo's `v_stock_ledger` remains posting-line-level and reports/read models remain typed read models as built. **Decision:** not a Phase 3 blocker; full period-summary/typed-row/freshness work is recorded as a post-Phase-3 reporting follow-up (D-13 unchanged; no parity claim). No code change.
- **D-14 IDs/sequences/DDL:** keep UUID4 ids + per-tenant `ledger_sequence` (integer, lock-protected); one DDL authority is the oracle + baseline at head `0040_phase3_closure`; no rewrite to BIGINT/UUIDv7. Internal, no NetSuite authority. **No change.**

---

## 8. Review-13 minors, carried N1–N3 / R1 and I-05

### F1 — C-02b runner skipped zero-value physical lines (fixed)
The C-02b predicate dropped `AND l.value_base <> 0`: every physical line (`qty_base <> 0`) is now compared, including `line.value_base = 0` lines; the legacy exemption still only applies to pre-cutover all-zero rows. A new C-02b case (`line.value_base = 0` + `detail.value_base = 5`) is in `test_phase3_gates.py::test_c02b_new_row_gate_and_legacy_zero_exception` (now FAIL, 1 new-row violation). **Test/evidence:** C-02b gate tests (17 + new case) pass.

### F2 — cost entry `period_shifted` (fixed, see W1-g)
Writer + C-20 gating + fiscal tests.

### F3 — reconcile job `availability_mismatch` (fixed, see W3)
Formula-aware; over-commit counted separately; tests in `test_reconcile_balances_job.py` and worker unit test.

### F4 — stale runner docstring/specs (fixed)
`tools/phase3_checks.py` top docstring now lists the 22 delivered gates, the report-only components and the 0040 retirements; CheckSpec texts for C-02b/C-05/C-06/C-10/C-11/C-18/C-20 updated. No functional stale text remains in the header.

### F5 — stale status docs (fixed/retired)
`PHASE3-STATUS.md` rewritten; `PHASE3-EXIT.md` added; `baseline.md` residual-2 FK accounting corrected (260 declared = 303 installed − 43 migration-only; 0 unlisted; the real residual is the frozen Phase-2 appendix/`build_model.py`); `counts.md` residual-3 re-scope marked resolved; `DECISIONS.md` acceptance framing superseded by this file; `STATUS.md`/`README.md` Phase-3 status updated. `baseline.md` numbers refreshed to head 0040 (oracle 561 checks / 1263 indexes; baseline probes 35).

### F6 — real-writer evidence for C-19/C-21 (committed)
`app/tests/integration/phase3/test_real_writer_gate_evidence.py`: on a fresh disposable DB migrated to head, drives the real WIP flow (`ManufacturingService` + real `PostingPort`: receipt → WO release → issue → complete → close → T-19) and the real cost-version flow (costing router: category → standard item → on-hand → V1/V2 activation → T-24), commits, then runs `tools/phase3_checks.py` for that tenant. Asserts C-19 PASS with `close_txns_checked >= 1` and C-21 PASS with `versions_checked >= 2`, `active_versions == 1`, `superseded_versions >= 1`, `revaluations_checked >= 1`, `standard_cost_revalued_events >= 2`. **Passes.** (C-14/C-16 catalog-only remains accepted, see W5.)

### N1 — validate-after-failure (fixed)
`LedgerDocuments.validate_import` now skips `FAILED` rows (as well as `POSTED`): a FAILED row stays FAILED until a retry actually posts; `error_count = INVALID + FAILED`; a PARTIAL batch no longer becomes `PARTIAL, error_count=0`. Regression: `test_imports_posting.py::test_validate_after_post_failure_keeps_failed_row_and_consistent_counts` (validate again → PARTIAL 1/1; retry after restock → POSTED 2/2; `_assert_c12` clean).

### N2 — weak "linked" predicate (fixed at runtime)
`_reset_unlinked_posted_rows` now requires the full C-12 chain: row → T-07 batch-linked txn sourced `INVENTORY_ADJUSTMENT` for the row's `entity_id` → POSTED IMPORT adjustment with `import_batch_id`/`import_batch_row_id`/`posted_transaction_id` → row. Anything weaker is reset to FAILED and re-posted for real. Regression: `test_imports_posting.py::test_reset_requires_full_c12_link_chain_not_just_same_batch_transaction`. **Residual accepted:** the 0038 upgrade preflight runs before the import-link columns exist and therefore can only check txn-exists + same batch; the runtime reset is the guard that enforces C-12 after upgrade.

### N3 — replay POST (fixed)
`post_import` computes `replayed` before writing; a pure replay performs no batch UPDATE (version/finished_at unchanged), emits no second `import.posted`, and returns the same counts with `replayed: true`. Regression: `test_imports_posting.py::test_replay_post_does_not_bump_version_or_emit_duplicate_event`.

### R1 — under-restock backorder fulfilment over-allocation (fixed)
After consuming commitments, `post_fulfillment` checks each affected stock key; if active allocations > on-hand it rebuilds allocations for that key in priority order (`reallocate`), so remaining commitments get `allocated = free stock`, `backordered = remainder`, and the balance re-derives. NetSuite basis: "The total Quantity Committed of all orders cannot exceed the Quantity On Hand" ([Reallocating Items](https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/section_N2263567.html)); "When committed orders are still open, you can change these commitments to fill other open orders ... use the Reallocate Items form" ([Handling Backorders](https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/section_N2263962.html)). Regression: `test_commitments_allocation.py::test_under_restock_backorder_fulfilment_reallocates_remaining_commitments` (5 on-hand; low 4; high COMPLETE 4 → 1/3; +1; fulfil high 4 → low 2 allocated / 2 backordered; balance 2/4/0/2; availability 2/4/2). **Residual:** allocation rebuild runs only when over-allocated (no churn in normal flows); public `reallocate` still available.

### I-05 — metadata ↔ DDL drift (closed for Phase 3 fields; dev-tool residual accepted)
- **Closed:** the oracle catalog is regenerated at head 0040 (`288 tables / 868 FKs / 830 unique-PK / 561 checks / 1263 indexes / 48 + 3 partitions`); `test_phase2_exit_gates` asserts every metadata table/column matches the installed catalog, metadata FKs ⊆ installed, and the only extras are the 44 migration-only FKs; baseline strict is green. The 0040 retirements are reflected in both metadata and DDL; the fresh-build issues from old migrations compiling live metadata were fixed by making 0033 skip `transfer_order` when its `posted_transaction_id` column is absent (the 0033/0034 historical tests adjusted for the retired link).
- **Accepted residual (dev tooling, not runtime schema):** the Phase-2 frozen `foreign_key_appendix` edge lists (cross_entity_edges 114) and the `build_model.py` generator (86-table literals; `validate()` still lists `transfer_order_stage_link` as unmapped) were **not** regenerated. This does not affect installed schema, oracle, baseline or runtime; a full model-pack regeneration is recorded as follow-up. `validate_model.py` passes 51/51 on the committed model pack (which was updated for head 0040).

---

## 8a. Review-14 follow-up (task-40, 2026-12-25)

Independent review 14 returned **CHANGES REQUIRED — 1 BLOCKER / 0 MAJOR / 9 MINOR**; its NetSuite citation audit was clean. All actionable findings are fixed; the exit-blocking gate bug is closed and the evidence re-run.

| Finding | Disposition | Implementation / evidence |
|---|---|---|
| **B1** C-06 `policy_over_commitment` false-positive on lot/serial allocations | **Fixed** | `check_c06` `policy_sql`/`policy_sample_sql`: `key_onhand` CTE = `SUM(qty_on_hand)` over ON_HAND rows at `(tenant,item,location,status,ownership)` across aggregate+lot+serial; aggregate-row `qty_committed` compared with that key total; `over_committed_without_backorder` gated; samples list violating rows (`qty_committed`, `key_qty_on_hand`, `backordered_commitments`). Worker `over_committed_balances` uses the same key-level definition (M4). |
| **M1** POSTED→REVERSED accepted same-statement field edits | **Fixed** | `guard_posted_document` reversal branch now requires changed keys ⊆ `{status, scope, updated_at, updated_by, version}` + trigger args; `memo` edit with `status='REVERSED'` is rejected (audited override required); plain reversal and `cost_revaluation` `scope` write allowed. Tests in `test_0040_phase3_closure.py`. |
| **M2** no committed `cost_variance.fiscal_period_id` test | **Fixed** | `test_landed_cost_true_up.py::test_actual_higher_posts_positive_t06_variance` asserts `variance.fiscal_period_id == txn.fiscal_period_id` (T-06); `test_phase3_gates.py::test_c20_cost_variance_fiscal_period_gate` inserts a NULL-period variance → C-20 FAIL (`null_period=1`, sample), a correctly-written row → C-20 PASS. |
| **M3** no C-06 negative / lot-serial real-writer test | **Fixed** | `test_phase3_gates.py::test_c06_policy_key_level_onhand_and_genuine_overcommit_negative` (genuine no-backorder over-commit → policy FAIL only + non-empty samples); `test_real_writer_gate_matrix.py` drives **real API** serial-only, lot, transfer-order and import tenants and asserts **22/22 gates PASS** (C-06 policy 0 over-committed positions on serial/lot). |
| **M4** `availability_mismatch` tautology + aggregate over-commit metric | **Fixed/decided** | Handler docstring/comment + this record state `qty_available` is a generated column (`GREATEST(on_hand − committed, 0)`), so `availability_mismatch` is a schema-shape invariant (expected 0; not evidence of over-commit correctness). `over_committed_balances` is now key-level (aggregate committed vs total ON_HAND across aggregate+lot+serial). Tests assert key-level values (serial-only ⇒ 0; COMPLETE backorder / under-restock ⇒ 1). |
| **M5** no preflight for destructive 0040 drops | **Accepted residual** | Data disposable / user-authorized; 0040 docstring + W2 + PHASE3-EXIT state that a dirty 0039 upgrade drops the seven placeholder columns irreversibly and downgrade restores shapes not values; fresh rebuild is the supported path. |
| **M6** maintenance GUC not privilege-gated | **Accepted design** | Trusted-DB-operator break-glass; no application path sets it; every override writes an append-only `platform.audit_event` row (reason/op/db_user/txid); `platform.reject_mutation` is not relaxed. |
| **M7** citation breadth vs repo guard | **Labelled** | W4 now states the repo is deliberately **stricter** than the cited NetSuite statements (freezes all identity/qty fields and all posted-document columns; uses compensating reversal transactions, not NetSuite's zeroing void); no parity claim. |
| **M8** stale workstream docs + overstated real-writer claim | **Fixed** | `gates.md` has a superseded banner and corrected C-05/C-06 rows; `fiscal-c02b.md`, `serial.md`, `counts.md`, `costing.md`, `manufacturing.md`, `imports.md`, `transfers-commitments.md`, `baseline.md` carry a Post-0040 banner. Evidence claims are now precise: 22/22 on clean fixture, fresh 0040 DB and real-writer tenants (WIP, cost-version, serial-only, lot, transfer-order, import); the cost-version tenant's initial item_cost + matching IN cost-ledger entry are seeded (versions/T-24 real-writer); W3 worker run. |
| **M9** test hygiene | **Fixed** | `test_0040` now checks the actual compiled constraint name `ck_serial_number_ck_serial_specific_cost` (metadata SQL text + DB fresh/downgrade); dedicated C-10 negative `test_c10_balance_value_projection_detects_balance_value_corruption`; C-06 policy samples populated on failure and asserted. |

**Re-verification after task-40 (fresh disposable Postgres 17, head `0040_phase3_closure`):** `phase3_checks` **22/22** on the clean fixture, empty DB and the real-writer tenants (serial-only, lot, transfer-order, import, WIP, cost-version); oracle/baseline/contracts unchanged (oracle 561/1263, 35/35 probes); migrations 90, contracts 158, unit 894, full integration **552 passed / 7 known pre-existing failed / 4 skipped**. See [PHASE3-EXIT.md](PHASE3-EXIT.md).

## 9. Verification evidence (fresh disposable Postgres 17, 2026-12-25)

Container `inv-p3dec-pg-2026` (`postgres:17-alpine`, `127.0.0.1:55464`, DB `inventory_test`, user/password `inventory`/`inventory`); removed afterwards (see final report). `ENV=test TEST_DB_PROFILE=url TEST_DATABASE_URL=postgresql+asyncpg://inventory:inventory@127.0.0.1:55464/inventory_test`; `PHASE3_CHECKS_TEST_DSN` / `INVENTORY_BASELINE_TEST_DSN` = `postgresql://inventory:inventory@127.0.0.1:55464/inventory_test`; `ALEMBIC_DATABASE_URL` for alembic. No production DB, no `inv-s0-gate`, no commit/push.

| Check | Result |
|---|---|
| Fresh `alembic upgrade head` | exit 0 → **`0040_phase3_closure`** (40 revisions) |
| `python tools/phase2_oracle.py --check inventory-data-model/phase2/expected-head-catalog.json` | **ORACLE MATCH** — 288 tables, 868 FKs, 830 unique/PK, **561 checks**, **1263 indexes**, 48 costing + 3 default partitions |
| `python tools/inventory_baseline.py --no-row-counts --strict` | exit 0 — core_tables 87/87, core_partitions 57/57, migration_fks 43/43, installed_fks 303/303; **probes 35 total, 35 ok, 0 error, 0 with rows**; RLS 87 with / 0 without |
| `python inventory-data-model/validate_model.py` | PASS 51/51; coverage 87/87 |
| `python tools/phase3_checks.py --dsn … --json` (fresh 0040, no tenant) | **22/22 gates PASS**, `not_evaluated=[]`, read-only enforced |
| Phase 3 gate integration tests (`PHASE3_CHECKS_TEST_DSN`) | **23 passed** (20 gate tests incl. B1/M2/M9 negatives + F6 real-writer (WIP + cost-version full 22/22) + W3 worker run + real-writer matrix) |
| Migration suite (`app/tests/migrations`) | **90 passed** (incl. new `test_0040_phase3_closure.py`, updated 0033/0034/0035/0036/0037/0038/0039/0001/phase2 exit gates) |
| Contracts (`app/tests/contracts`) + unit (`app/tests/unit`, with DSNs) | **158 passed** + **894 passed**; contract lint PASS errors=0 warnings=0; runtime 984/1262, aggregate 994/1273; builders + `generate --check` fresh; `tools/contract_runtime_diff.py` ok |
| Full `app/tests/integration` (all DSNs) | **552 passed, 7 failed, 4 skipped** (563 collected) — only the **7 known pre-existing unrelated failures** (platform_admin 1, outbox_jobs 2, finance_reference 2, reporting ATB 1, attachments 1); targeted suites are green apart from that same pre-existing reporting case |
| New W1/W4/F2/F3/F6/N1–N3/R1/B1/M evidence | `test_0040_phase3_closure.py` (3, incl. M1/M9), `test_real_writer_gate_evidence.py` (WIP + cost-version, both full 22/22), `test_real_writer_gate_matrix.py` (serial/lot/TO/import 22/22 each), `test_worker_reconcile_balances_evidence.py`, `test_reconcile_balances_job.py` (+1), `test_lot_balance_probe.py` (+1), `test_phase3_gates.py` (C-02b F1, C-05, C-06 B1 + genuine-overcommit negative, C-10 negative, C-20 cost-variance period, C-11), `test_imports_posting.py` (+3), `test_commitments_allocation.py` (+1), `test_landed_cost_true_up.py` (M2) — all pass |

Exact commands/results and final counts are recorded in [PHASE3-EXIT.md](PHASE3-EXIT.md).

---

## 10. Phase 3 exit disposition

**Phase 3 is CLOSED on the fresh-rebuild path** (user waived real-copy; SCM data disposable) **with these binding decisions implemented in migration `0040_phase3_closure`**:

- **W1 unowned projections:** all resolved — balance value owned (derived, gated), lot committed/expiry retired/derived, serial customer_ref/specific_cost retired, cost-variance period and cost-entry period_shifted owned and gated, legacy TO fields retired. No unowned Phase 3 projection remains in the review-13 list; no always-placeholder column is claimed as populated.
- **W2:** fresh-rebuild-only; no production-copy/legacy-repair claim. Legacy-flagged shapes remain documented exceptions (not silently passed).
- **W3:** seeded `ledger.reconcile_balances` job executed via the real worker CLI on a rebuilt DB and committed as evidence; F3 fixed and M4 honest (key-level `over_committed_balances`; `availability_mismatch` is a generated-column schema invariant). External scheduler remains the deployment mechanism (documented).
- **W4:** posted immutability implemented with reversal-only transitions (field allowlist on POSTED→REVERSED — M1) and an audited maintenance exception; append-only facts stay append-only; reversal tests pass; repo is deliberately stricter than the cited NetSuite rules (M7).
- **W5:** per-item decisions recorded; over-commit without backorder now gated **at the stock key across aggregate+lot+serial ON_HAND rows (review-14 B1 fixed)**; cost-variance period and cost-entry `period_shifted` now gated; remaining accepted exceptions are listed with rationale.
- **D-01/D-13/D-14:** decided as above (no change; D-13 reporting follow-up recorded).
- **F1–F6, N1–N3, R1:** all fixed (F5/F4 docs; F6 real-writer evidence committed — WIP + cost-version full 22/22 (cost-version initial item_cost + matching IN cost-ledger entry seeded), matrix serial/lot/TO/import 22/22; N2 runtime fix; R1 auto-reallocate). **Review-14 B1/M1–M4/M7–M9** fixed; **M5/M6** accepted residuals.
- **I-05:** closed for Phase 3 schema; dev-tool model-pack generator residual accepted.

**Residuals / accepted exceptions (do not overclaim):** fresh-rebuild-only (no legacy data remediation); C-02b legacy all-zero rows, C-04 unbinned remainder, C-15 null legacy doc numbers, C-20 non-OPEN-period references and unposted-landed NULL periods, C-21 unpublished events, C-19 target-only events, C-14/C-16 catalog-only tests, C-09/C-13 informational metrics/C-17 declared states; W4 does not guard every non-ledger document family (wip/build/unbuild/procurement headers keep prior behaviour); maintenance override is a session GUC with audit_event logging (no admin CLI); frozen Phase-2 FK appendix/`build_model.py` regeneration is a follow-up; D-13 reporting read-model follow-up. **Not a claim of NetSuite parity**, and it does not cover legacy data.
