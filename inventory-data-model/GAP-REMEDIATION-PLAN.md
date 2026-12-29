# Inventory missing-data and reorganisation plan — Revision 2 (amended after review 06)

**Status:** revision 2 after independent verification + second pre-implementation review 06 — 2026-12-23 (plan only; no database writes, no migrations)
**Baseline:** `main` @ `8058075`, Alembic head `0032_currency_global_writes`, runtime OpenAPI 983 paths / 1,261 ops
**Supersedes:** Revision 1 (2026-12-22). Where Revision 1 and this document disagree, this document and the evidence in
[`verification/03-gap-plan.md`](verification/03-gap-plan.md) win.
**Companions:** [`INVENTORY-DATA-MODEL.md`](INVENTORY-DATA-MODEL.md) · [`API-REVIEW.md`](API-REVIEW.md) · [`verification/03-gap-plan.md`](verification/03-gap-plan.md) · [`verification/02-schema-model.md`](verification/02-schema-model.md) · [`verification/04-netsuite.md`](verification/04-netsuite.md)

> An independent gap audit (667 lines, static, no database available) found **7 blockers** in Revision 1's proposed
> fixes. All are corrected here. The overall direction is unchanged and still recommended: **measure → freeze unsafe
> writes → harden the API → structural integrity on cleaned data → fix missing writers and rebuild derived data →
> selective reorganisation**. Do not execute Revision 1's SQL sketch, I-02, import-repair or backfill steps; use §1–§4
> of this revision.

---

## 0. Revision 2 — the seven blockers that changed this plan

| Blocker (audit ref) | What was wrong in Revision 1 | Correction now in this plan |
|---|---|---|
| **G-01** costing/consignment uniqueness | Said 3 costing docs were "not unique". They are `UNIQUE NULLS NOT DISTINCT (tenant_id, posted_transaction_id)`, which allows **one unposted document per tenant**; consignment transfer has the same defect. | I-02: **drop those 4 over-unique constraints and replace with partial unique indexes `WHERE posted_transaction_id IS NOT NULL`** (0031 pattern) before adding ledger partial uniques. Verify installed DB first. |
| **G-02** C-03 grain | C-03/SQL used line grain; balances are written from **details** with `qty_class` from the line. | C-03 uses detail truth + line `qty_class`, excludes value-only/zero qty; corrected SQL in §2.2. |
| **G-03** C-02 value | Compared `SUM(detail.value_base)` to line value; costed receipts leave detail value 0 and value-only placeholder details are skipped. | C-02 split: **C-02a qty gate** on physical lines; **C-02b value is reported, not gated**, until detail value allocation/backfill is implemented. |
| **G-04** line non-zero CHECK | Plain `qty_base <> 0` would reject every value-only posting. | I-04: `CHECK (qty_base <> 0 OR movement_type IN (value-only set))`; test T-04/26/27 etc. |
| **G-05** migrations compile live metadata | Adding columns/checks/FKs to old metadata can break fresh upgrade/double apply; 43 migration-only FKs could be lost. | Phase 2 requires an **installed-catalog snapshot** (`pg_constraint`, `pg_indexes`, `pg_trigger`, partitions, Alembic rev), guarded idempotent ALTERs, fresh + dirty upgrade tests, and an explicit expected-installed-FK set (218 metadata + 43 migration-only = **261**; 51 targets). |
| **G-06** import repair | No link from import row to draft adjustment; retry is the same `post_import` that skips FAILED rows and overwrites `success_count`. | R-01 repair is **evidence-based and may leave rows in review**, not auto-match; add `import_batch_id` link in rebuild; R-08 rewritten. |
| **G-07** backfill vs append-only | Proposed UPDATE of immutable count snapshots and DELETE of transaction details. | No UPDATE/DELETE on append-only tables. Add snapshot fields as nullable/target or use an audited DBA exception; never delete details — record a historical exception or design uniqueness for new rows. |

Other major audit findings are folded in below: group-average is broken, not just duplicated (G-08); allocation writer
is missing and reallocate is a no-op (G-09); commitment formula/over-release (G-10); counts lack `qty_class` and read
IN_TRANSIT (G-11); C-04/C-05 grain (G-12); serial projection/bin gaps (G-13); transfer-order stage/state/C-18
incoherence (G-14); C-12/C-13/C-18 edge cases (G-15); existing reconcile jobs/tests are weaker than assumed (G-16);
existing flags do not implement Phase 0 freeze (G-17); Phase 2 gate was impossible before Phase 3 (G-18); RACI and
decision ownership gaps (G-19); more unowned projections (G-20); installed-schema drift extends beyond balance (G-21).
The full evidence is in [`verification/03-gap-plan.md`](verification/03-gap-plan.md); this plan is the execution view.

**Second independent review (`verification/06-data-model-flow-review.md`, 2026-12-23)** found 0 BLOCKER and added:
manufacturing/WIP breakage (M-22), the absent fiscal-period gate (M-23), CostVersion activation/supersede (M-24),
and checks C-19..C-21. It also widened the Phase 0 baseline/freeze to manufacturing/WIP, WMS/quality T-29/T-30 and
bootstrap distribution, and corrected DATA-FLOWS to F-01..F-22. Its flow MAJORs are applied; see the file for
evidence.

---

## 1. What is missing or broken

### 1.1 Missing data, fields and links

| # | Missing / broken item | Evidence (as built) | Required work | Priority |
|---|---|---|---|---|
| M-01 | UoM/currency on quantity reads; `CountSnapshot.uom_id` absent | `CountLineOut` omits DB `uom_id`; `inventory_count_snapshot` has no `uom_id`; `BalanceOut`/`AvailabilityOut` have no UoM/currency | Add target `CountSnapshot.uom_id` (see §3); add base UoM + valuation currency to read DTOs; UoM on every quantity read. No UPDATE of old snapshots without the §3 exception. | P1 |
| M-02 | Commitment fields accepted but not stored | `CommitmentCreate.expires_at` / `source_ref` accepted, absent from DB/DTO | Add columns + expose, or remove from DTO; no accepted-and-ignored fields | P2 |
| M-03 | Cost journal insertion time | `cost_ledger_entry` has no `created_at` | Add nullable `created_at` default now for new rows; do not fabricate old timestamps | P2 |
| M-04 | Source provenance and typed links | 27 free-text `source_doc_type` literals (26 UPPER_SNAKE + `quality.inspection`), bare `source_doc_id`, 26 `posted_transaction_id` columns, 12 `serial_ids[]`, 8 non-FK `lot_id`s; `platform.document_link` exists but is unused for ledger provenance (used by some boundary modules) | Adopt source registry + `DocumentLink`; backfill links from existing fields; validate; only then add FKs/unique links | P1 |
| M-05 | Document numbers | `document_number` nullable on all 8 ledger/costing docs that have it; unique on all 5 ledger docs, **not** on 3 costing headers; `count_number` and consignment transfer number are unique | Decide policy; backfill costing numbers via sequence (audit collisions); `NOT NULL` + per-type unique; preserve forever | P1 |
| M-06 | Detail identity, line non-zero rule | `inventory_transaction_detail` has no natural unique key; no line non-zero check; no detail/header sum constraint | Do **not** DELETE duplicates (immutable); measure duplicates; unique key only for future rows via trigger/partial solution or accepted historical exception. Add **`qty_base <> 0 OR movement_type IN (T-04,05,06,19,24–28)`** check. | P1 |
| M-07 | Count snapshot reconciliation fields | Snapshot has no `uom_id`; count line/snapshot lot/serial FKs absent; `ck_inventory_count_line_snapshot` is `snapshot_qty = snapshot_qty`; snapshot has no qty_class | Add target fields (`uom_id`, `qty_class` ON_HAND), fix tautology; add missing FKs after orphan check; snapshot revision identity is `snapshot_at`-based (see G-28) | P1 |
| M-08 | Unowned projection columns | `inventory_balance.value_base`/`qty_backordered` no writer; `inventory_balance_lot.qty_committed` never updated; `in_transit.value_base`/`expected_receipt_date` never written; `inventory_balance_lot.expiry_date` never written; `transfer_order_line.qty_closed` never written; `qty_on_order` writer uncalled; `in_transit_ownership` stored but unused | For each: **derive**, **assign one writer + reconcile**, or **retire from model/API**. No column that always reads placeholder. | P1 |
| M-09 | Costing method vocabulary / group average | Item master has 6 methods (no LOT) vs costing 7; **group-average is broken**: adapter never passes `location_costing_group_id`, `CostObject` rejects `GROUP_AVERAGE`, `group_average_balance` has no writer; fallback setting unused | Unify one 7-value enum; add M-20 fix for group resolution; after fix choose canonical store (ItemCost projection; group average projection) | P1 |
| M-10 | Commitments and allocations | Allocation table has no application writer; `reallocate` is a no-op; `released_at` never set; commitment has no history; over-release possible | Implement allocation writer/release/reallocate **or** explicitly retire allocations and serial COMMITTED state; fix release arithmetic (G-10); add tests | P1 |
| M-11 | Reporting gaps | No Inventory Revenue / Revenue Detail; `v_stock_ledger` is posting-line not period summary; valuation detail is layer-based; report catalogue has no export slug | Add/label reports; typed rows + freshness/as_of; add slug mapping | P2 |
| M-12 | Partitions / maintenance | Ledger tables not partitioned; costing 24 months 2026-01..2027-12; serial history 6 months from migration; no maintenance worker; partition keys leak into costing unique keys | Decide D-01; if partitioned, add owned maintenance + tests; if not, stop partition-driven unique compromises | P1 |
| M-13 | NetSuite catalogue coverage | Live 2026-12-23: 1,829 anchors excl. mobile vs 1,348 catalogued; per-area 1,335 overlap / 494 live-only / 13 catalogue-only; **distinct URL: 1,337 / 492 / 8**; WMS 7/8; Inventory Status 404 stale | Re-crawl/disposition; footnote both counting bases; update citations; separate research deliverable | P2 |
| M-14 | Transfer-order stage links | `transfer_order.posted_transaction_id` never written; T-10/T-11 only discoverable via `source_doc_id`; multiple T-11 receipts cannot be represented by one column | Design **link table** (one row per stage transaction, role FULFIL/RECEIPT, qty); do not add a single `receipt_transaction_id`; backfill from source docs where unambiguous; add C-18 | P1 |
| M-15 | Worksheet line ownership/UoM | `inventory_worksheet_line` has no `ownership` or `uom_id` | Add `uom_id` (backfill from item base UoM) and explicit ownership default OWNED, or document implicit OWNED and return UoM in DTO | P2 |
| M-16 | In-transit statuses never `RECEIVED` | `inventory_in_transit.status` always ends `PARTIALLY_RECEIVED`; `RECEIVED` never written; `receipt_status` same | Fix receipt completion to set `RECEIVED` when qty remaining 0, or remove state from model/acceptance; align C-09/C-18 | P2 |
| M-17 | Counts have no `qty_class`; read IN_TRANSIT as ON_HAND | `counts` has no qty_class; `load_positions` reads all balances incl. IN_TRANSIT; T-20 posts ON_HAND | Add `qty_class` to count line/snapshot/position key or restrict counts to ON_HAND; exclude IN_TRANSIT explicitly; test T-20 | P1 |
| M-18 | Serial projection gaps | `current_bin_id`, history `from_bin_id`/`to_bin_id` never written; `IN_TRANSIT` serial state never set; COMMITTED/RELEASED non-positional | Add bin tracking or drop bin columns from model; define projection checks on positioning events; state `IN_TRANSIT` handling | P2 |
| M-19 | Existing reconcile jobs/tests are weak | `ledger_reconcile_balances_job` omits qty_class and starts from balances; `test_balance_equals_sum_lines` line-grain; commitment test over-broad; count variance unit-only | Fix/replace these before adding C-xx; do not rely on current checks as gates | P1 |
| M-20 | Group-average resolution/wiring | `LedgerCostingAdapter._cost_object` never passes group; `CostObject` raises; `group_average_balance` no writer; `group_fallback_method` unused | Resolve group by location membership, pass it, persist `item_cost` per group; define ItemCost vs GroupAverageBalance; golden test in-group/out-of-group | P1 |
| M-21 | Import row→adjustment identity | No import/batch/row link on adjustment; `adjustment_source` stays MANUAL; create_adjustment ignores idempotency key | Add `import_batch_id`/row link and adjustment_source=IMPORT; design evidence-based repair; per-row idempotency persisted | P1 |
| M-22 | Manufacturing/WIP posting and commitments | T-19 WIP close cannot post (value-only validation rejects qty 1e-12 / generic WIP close sends qty); WO component commitments are never consumed or released (leak); T-15..T-18 emit no events; no gap item before review 06 | Fix both T-19 paths (`close_work_order` qty=0 + value; generic `/wip-transactions`), define/implement WO commitment consume/release or retire commit-on-release, emit or target-label events, add fixture (release→issue→complete→close); **Phase 3** | P1 |
| M-23 | Fiscal-period gate and backdating fields absent | `fiscal_period_id` exists on `inventory_transaction` and costing tables (`costing/tables.py:254,356,443`) but is never written/checked on any posting path; `is_backdated`/`backdated_original_date`/`period_shifted` never written; closed period does not block; INV-14 target only | Resolve period from transaction_date/tenant calendar; reject closed/locked period; write period/backdate fields; reversal/backdated tests; or explicitly defer to finance and remove target claim; **Phase 3** | P1 |
| M-24 | CostVersion activation / supersede | Activation creates `standard_cost` rows + emits `standard_cost.revalued` but **no T-24/cost_revaluation**; `ACTIVE→SUPERSEDED` unreachable because activation rejects while any ACTIVE exists; `SUPERSEDED` has no writer | Add standard-cost activation flow; allow atomic supersede (old ACTIVE→SUPERSEDED + new ACTIVE + T-24 when on-hand) or document single-version permanently; fix state machine; two-version + T-24 fixture; **Phase 3** | P1 |

### 1.2 False rows / states that must be repaired

| # | State that must not exist | Evidence | Repair path |
|---|---|---|---|
| R-01 | Import batch/rows `POSTED` with no posted ledger transaction | `post_import` creates DRAFT adjustments, then marks rows/batch POSTED without posting; row tx id stays NULL; no row→adjustment link exists | Freeze import posting. Enumerate batches by tenant/created_at/row/memo; matching is heuristic (batch window + memo + item/qty/date) and **must not auto-link ambiguously** — put ambiguous rows in review. Add `import_batch_id`/row link for the rebuild; no fabricated transactions. |
| R-02 | `POSTED` cost document without effect/`posted_transaction_id` | Revaluation/COGS transition only flips state + event; landed actual only via procurement bridge | Freeze these post paths and jobs; for each row, either re-post via one idempotent service or reset to pre-post with audit; landed source mapping must use `VENDOR_BILL`/`ITEM_RECEIPT` (bridge) not a self-link. |
| R-03 | Posted doc link wrong/duplicate | Only 11/26 carrying tables have uniqueness; five ledger docs lack it; no FK | Detect by family; verify source doc/amount/date; repair only unambiguous; else review. Costing headers already have over-unique (G-01) that must be fixed. |
| R-04 | Projections drifting from facts | Balances written from details; value/backordered etc unowned | Run revised §2 checks. Repair **read models from facts**, not facts from balances. |
| R-05 | Orphan candidate rows | No FKs on balances/commitments/in-transit; 43 migration-only FKs not in metadata | Measure installed orphans; fix by review; add `NOT VALID` FKs then validate; preserve existing 43 FKs on fresh build. |
| R-06 | Count status/value inconsistencies | `CANCELLED` only internal stale-DRAFT cleanup; CYCLE create mismatch; approval doesn't block zero/negative; zero-variance POSTED has NULL txn | Align enums/state machine; add cancel path or remove state; add approval guard; validate outcome exceptions explicitly. |
| R-07 | Rows outside partitions | Costing windows 2026-01..2027-12; serial history 6 months from migration; no maintenance | Add default partitions + maintenance; measure min/max for all 3 partitioned parents before any gate. |
| R-08 | Import retry misreported | Retry is same `post_import`; skips FAILED rows; `success_count` overwritten; PARTIAL→POSTED possible | Redesign retry: select FAILED/valid-unposted rows with same row keys; preserve counts; `success_count = actual posted total`; never label POSTED while INVALID rows exist. |

### 1.3 Missing constraints / integrity rules

| # | Missing / wrong rule | Evidence | Target | Priority |
|---|---|---|---|---|
| I-01 | Current-state FKs absent | balances/commitments/in-transit no item/location/status FKs; balance bin/lot missing item/location; detail→header; count lot/serial FKs absent | Add after orphan cleanup; include existing 43 migration FKs in expected installed set | P0/P1 |
| I-02 | Posted-link uniqueness wrong both ways | **4 tables (`cogs_adjustment`, `landed_cost`, `cost_revaluation`, `consignment_ownership_transfer`) are over-unique `UNIQUE NULLS NOT DISTINCT` → only one unposted doc/tenant**; 5 ledger docs + 6 procurement + 3 manufacturing + 1 costing line have no unique; 11 tables have unique; no FKs | First drop/replace the 4 over-unique constraints with **partial unique indexes `(tenant_id, posted_transaction_id) WHERE posted_transaction_id IS NOT NULL`** (0031 pattern); add partial unique for 5 ledger docs; then validate links. | P0 |
| I-03 | Immutability/provenance partial | No immutable-after-posting trigger on ledger docs; only 3 fact tables revoke UPDATE/DELETE; `consignment_consumption` not append-only | Add triggers/grants **after** data repair; reversal is the only allowed transition; audited maintenance exception for repair | P1 |
| I-04 | CHECKs incomplete/wrong | 8 ledger document statuses no CHECK; no line non-zero check; `DOC_STATUSES` unused | Explicit allowed-state sets per table; add **line check allowing value-only** (`qty_base <> 0 OR movement_type IN (...)`) and T-20 etc; fix counts tautology | P1 |
| I-05 | Metadata ↔ DDL drift | 0010 hand-writes balances; qty_available generated vs plain; check/name mismatches; 20 revision files (0004–0028) compile live module metadata; 43 migration-only FKs not in metadata | Single DDL source; snapshot installed catalog; guarded idempotent migrations; expected-installed-FK snapshot; fresh + dirty upgrade tests | P1 |
| I-06 | Allocation identity / duplicate UQs | `inventory_commitment_allocation` no PK; duplicate serial UQs; unconditional `uq_commitment_source` conflicts with partial active-source | Add PK (after writer design); one active-source rule; dedupe indexes | P1 |
| I-07 | IDs/sequence | `ledger_sequence` INTEGER from `max()+1` under per-key lock; UUID4; document numbers missing | BIGINT per-tenant atomic sequence; UUIDv7; one generator; migration lock/lock-time plan | P1 |
| I-08 | Sum/detail invariants | No DB sum checks; detail id missing; value allocation missing | C-01/C-02a/C-02b; add detail unique only for new rows or exception; enforce via posting tests | P1 |
| I-09 | Deferred FKs / worksheet guards | item-master delayed FKs partly never closed; no worksheet/group-average/LIFO/FIFO/inactive/1000-line guards; only assembly/WMS status/T-20 consigned | Add only after policy decisions; do not claim guards exist | P2 |
| I-10 | Report/schema contract | `v_stock_ledger` wrong semantics vs NetSuite; report catalogue no slug; `ReportPage` untyped | Rename/specify views; typed report DTOs; freshness/as_of; apply M-04 docs | P2 |
| I-11 | Count qty_class / UoM / revision identity | No qty_class; snapshot UoM absent; revision arbitrary (`snapshot_at`); consigned count cannot post T-20 | Add qty_class/UOM target; exclude IN_TRANSIT; define revision key or accept current key; D-15 | P1 |
| I-12 | Transfer-order links/state | Stage links absent; `posted_transaction_id` never set; close/receive guards absent; receipts never RECEIVED; `qty_closed` unused | M-14 link table; fix state machines; C-18 after; do not use a single receipt txn | P1 |

---

## 2. Corrected reconciliation suite (C-01..C-21)

Run on a **seeded fixture** first (see §2.3) then full data. All checks are read-only. **Revision 1's C-02/C-03/C-04/
C-05/C-06/C-07/C-08/C-09/C-10/C-12/C-13/C-18 must not be used as written.** The corrected intent:

| Check | Correct rule / pass condition |
|---|---|
| C-01 header totals | `inventory_transaction.total_qty_base/value_base` = sum lines (null-safe); 0 mismatches. Valid as written. Per tenant. |
| **C-02a qty detail** | For physical lines (`qty_base <> 0`), ensure every line has detail(s) and `SUM(detail.qty_base) = line.qty_base` per line. No value comparison. A fallback from lines only when **no detail row exists at all** is a separate exception, not silent pass. |
| **C-02b value detail** | **Report only, not a gate** until detail value is allocated/backfilled. Costing overwrites line `value_base` but leaves detail `value_base` 0; value-only placeholder detail is skipped. Flag known projection gap; never present as pass. |
| C-03 balance quantity | Truth = `SUM(detail.qty_base)` joined to line for `qty_class`, excluding `qty_base = 0`; compare full key incl. qty_class; missing non-zero balances = 0. Use SQL below (detail grain). |
| C-04 bin conservation | Compare `inventory_balance_bin` to detail truth for `bin_id IS NOT NULL` at `(tenant,item,location,bin,status,ownership,lot,serial)`; separately assert `SUM(bin) <= balance.qty_on_hand`; unbinned remainder = ON_HAND detail sum with `bin_id IS NULL`; equality only if `bin_required_on_txn` is enforced (it is not today). |
| C-05 lot projection | `qty_on_hand` only; aggregate `inventory_balance` across **both qty_class and serial_id**, compare to `inventory_balance_lot`. **Do not gate `qty_committed`** (lot writer never sets it; balance commit only for lot/serial NULL). `expiry_date` unowned (M-08). |
| C-06 commitments | **Target:** `balance.qty_committed(k) = Σ (qty_committed − qty_fulfilled − released_qty)` over commitments at the key with status ACTIVE or PARTIALLY_FULFILLED; FULFILLED/RELEASED contribute 0 (outstanding reservations only). Bounds: `released_qty <= qty_committed`; `qty_fulfilled + released_qty + qty_backordered <= qty_committed`; `qty_committed <= qty_on_hand` (policy-dependent). **As built:** fulfilment increments `qty_fulfilled` only and balance is mutated separately; the current oracle is `Σ(qty_committed − released_qty)` over status <> RELEASED. Phase 0 reports both; Phase 3 must make the target zero and fix `release_commitment` to use remaining qty (repeated release currently over-releases). `qty_backordered`/`qty_on_order` unowned (M-08). |
| C-07 allocation | **N/A until allocation writer exists.** Then active allocation sum per commitment ≤ committed and per-serial active uniqueness (DB indexes already exist). Do not report 0 violations as assurance while there are zero rows/no writer (M-10/G-09). |
| C-08 serial | Per-serial aggregate `SUM(qty_on_hand) <= 1` (not per-row only); projection state/location/status/ownership is derived from the latest **positioning** history event; bin excluded until `current_bin_id`/history bins are actually written; scope to serials referenced by ledger history or state <> UNKNOWN; handle COMMITTED/RELEASED as allocation events; IN_TRANSIT state never set (M-18). |
| C-09 in-transit | Do not just re-check the DB trigger formula. (a) TO line `qty_fulfilled`/`qty_received` vs T-10/T-11 legs filtered to `IN_TRANSIT`/on-hand and source doc/line (unfiltered sums are zero); (b) `inventory_in_transit.qty_in_transit` vs TO line; (c) destination `qty_class=IN_TRANSIT` balances grouped to item/to_location/status/ownership/lot vs in-transit; (d) record closed-with-in-transit and qty 0/PARTIALLY_RECEIVED; (e) `value_base`/expected date unowned. T-11 may repeat per order. |
| C-10 cost | Decision-dependent until D-07 + group-average fix (M-20) + in-transit policy. Define cost-object grain, whether IN_TRANSIT is included, and GroupAverageBalance vs ItemCost. Do not gate before then. |
| C-11 posting links | Family-specific: 5 ledger docs need partial unique; 3 costing headers + consignment transfer are currently over-unique (G-01) and must be replaced; count partial unique but zero-variance POSTED legitimately NULL txn; landed bridge source is VENDOR_BILL/ITEM_RECEIPT; revaluations/COGS create no txn today; TO excluded until M-14. |
| C-12 imports | POSTED import row has `inventory_transaction_id` → real txn (currently no writer → flags all); batch invariant: POSTED ⇒ all rows POSTED and success_count=count; PARTIAL ⇒ mix; INVALID rows must not allow POSTED; other import types (COUNT/ITEM/PRICE/OPENING_SERIAL) currently all become adjustments — define expected mapping or fail; add `inventory_transaction.import_batch_id` (`inventory_ledger.tables.py:103` exists, unused). |
| C-13 counts | `variance_qty` is generated → not a check. Use: line.snapshot_qty = latest snapshot for position (call `assert_snapshot_consistency`, currently never called); T-20 lines = approved variance per key; snapshot revision semantics (no revision column; `snapshot_at` key, `recalculated_from_id` arbitrary); zero-variance POSTED count may have NULL txn; approve guard; `qty_class` ON_HAND + snapshot UoM non-empty; `load_positions` exclude IN_TRANSIT. |
| C-14 orphans | Only missing FKs: balances/commitments/in-transit/bin/lot → item/location/status; detail→header; in-transit item/location; count lot/serial. Existing line→status/uom and detail→line already exist — verify remain. Include existing 43 migration FKs; run against installed catalogs. |
| C-15 identity | Null/duplicate document numbers only **after** M-05 backfill; define allowed ownership/qty_class sets from one enum; balance/commitment/in-transit currently lack CHECKs; introduce checks after data repair. |
| C-16 partitions | Check **min and max** for each of 3 partitioned parents, month coverage and rows outside partitions: cost_ledger_entry.effective_date, cost_layer_consumption.created_at, serial_number_history.occurred_at; record migration month for serial window. |
| C-17 legal state | Explicit per-table allowed sets (from state machines + writers); “reachable” = engine-declared vs delivered is stated separately; TO fields/CANCELLED/import states need fixes first; do not call a state illegal until its allowed set is agreed. |
| C-18 TO stage links | Only after M-14: stage links resolve; `fulfilment_status='FULFILLED'`/`qty_fulfilled>0` ⇒ T-10; `qty_received>0`/`receipt_status='PARTIALLY_RECEIVED'` ⇒ T-11(s); multiple T-11 rows supported. Do **not** require `status='CLOSED' ⇒ T-10` (close has no guard); do not require `RECEIVED` (never written until M-16). Before links exist, report as review queue. |
| C-19 manufacturing/WIP | After M-22: (a) WIP close produces a T-19 **value-only** txn (qty 0, residual value) through both `close_work_order` and `/wip-transactions/{id}/post`; (b) released WO component commitments reconcile (`qty_committed − qty_fulfilled − released_qty` per component, no leak after close/void); (c) events are as specified (or explicitly target-only); fixture release→issue→complete→close. As built: fails (T-19 rejects; commitments leak; T-15..T-18 emit no events). |
| C-20 fiscal period | After M-23: every posted row has `fiscal_period_id` consistent with transaction_date/calendar; posting/reversal in a closed period rejected; `is_backdated`/`backdated_original_date`/`period_shifted` consistent; one backdated + one reversal fixture. As built: all NULL/false → baseline fail. |
| C-21 cost version | After M-24: exactly one ACTIVE version per scope; activating a newer version atomically moves prior ACTIVE→SUPERSEDED and posts T-24 for on-hand (or the documented single-version rule); activation event consumed; two-version + T-24 fixture. As built: fails (supersede unreachable; no T-24). |


### 2.1 Corrected C-03 SQL (detail truth)

```sql
WITH truth AS (
  SELECT l.tenant_id, l.item_id, l.location_id, d.inventory_status_id, d.ownership,
         l.qty_class, d.lot_id, d.serial_id,
         SUM(d.qty_base) AS qty
  FROM inventory_ledger.inventory_transaction_line l
  JOIN inventory_ledger.inventory_transaction_detail d
    ON d.tenant_id = l.tenant_id AND d.inventory_transaction_line_id = l.id
  WHERE l.qty_base <> 0                 -- excludes value-only lines / qty-0 placeholders
  GROUP BY 1,2,3,4,5,6,7,8
)
SELECT b.tenant_id, b.id AS balance_id, b.qty_on_hand, truth.qty
FROM inventory_ledger.inventory_balance b
FULL JOIN truth
  USING (tenant_id, item_id, location_id, inventory_status_id,
         ownership, qty_class, lot_id, serial_id)
WHERE (b.id IS NULL AND COALESCE(truth.qty, 0) <> 0)
   OR (b.id IS NOT NULL AND b.qty_on_hand IS DISTINCT FROM COALESCE(truth.qty, 0));
```

Legacy physical lines with no detail should be handled only as a separately reported exception (the service always
writes details; blind fallback can mask a writer bug). The nightly job and `test_balance_equals_sum_lines` must be
fixed to the same grain or retired; do not run the old checks as gates.

### 2.2 Other corrected rules

- **Line non-zero:** use `CHECK (qty_base <> 0 OR movement_type IN ('COST_ONLY','VARIANCE','REVALUATION','COGS_ADJUST','LANDED_COST','DROP_SHIP'))` — the six normalised `VALUE_ONLY_MOVEMENT_TYPE` classes for T-04/05/06/19/24–28. Never plain `qty_base <> 0`.
- **Over-unique NULLS NOT DISTINCT:** replace four constraints with partial indexes **before** adding five ledger
  partial uniques. Do not add new unique constraints on nullable posted links without `WHERE ... IS NOT NULL`.
- **C-02b value** stays a reported metric until detail value allocation is implemented or deliberately accepted as a
  known gap.

### 2.3 Required seed fixtures before any "zero"

Every check must pass on a fixture containing: (1) lot+serial receipt with detail-level dimensions; (2) value-only
vendor bill; (3) zero-variance count POSTED with NULL txn; (4) partially fulfilled commitment; (5) TO with two
partial receipts; (6) zero-qty on-hand position; (7) value-only line with placeholder detail; (8) group-average item
once M-20 is fixed. Until the fixture suite proves no false positives, `0 mismatches` is not a gate.

---

## 3. Backfill rules compatible with append-only tables

- **Never UPDATE/DELETE `inventory_transaction_detail`, `inventory_count_snapshot`, `serial_number_history`** under
  current triggers/grants (G-07). "Dedupe details" is dropped.
- For `inventory_count_snapshot.uom_id` and `qty_class` (target): add nullable columns; populate values for new rows at
  write time; historical rows either stay NULL with an explicit historical exception **or** use a DBA-owned, audited
  maintenance window that disables only the named trigger, records before/after row counts/hashes, and restores it.
  Do not derive from the *current* item base UoM if it may have changed since the count.
- For `inventory_count_snapshot` duplicates: prefer a unique index for new rows/trigger guard or accept legacy
  duplicates as a recorded exception; do not delete.
- For document numbers, stage links, cost objects: backfill only from unambiguous evidence; ambiguous rows go to
  review. No auto-minting. **Historical `inventory_transaction_detail.value_base` (0 for costed receipts) is a recorded
  exception:** do not UPDATE immutable details; C-02b stays report-only, value is allocated for **new** rows in posting,
  or a DBA-owned audited window is used only if a backfill is explicitly approved.
- For over-unique constraints: drop constraint and create partial index in the same guarded migration (0031 style);
  verify installed catalog first; note that restoring the old constraint is impossible once multiple NULL/unposted
  docs exist (rollback caveat).
- For BIGINT/sequence changes: schedule rewrite/lock window; verify no transaction spans the rewrite; keep UUID output.
- For new tables/links: RLS policies + grants + tenant FKs from the first migration; security owner signs off.

---

## 4. Phased plan (revised gates and work)

### Phase 0 — Installed baseline and effective freeze (1–2 days; no production writes)

1. **Installed-schema baseline** on target DB: Alembic head, `pg_constraint`, `pg_indexes`, `pg_trigger`, partition
   bounds, row counts, RLS/grants; compare to expected 86 metadata parents + 54 partitions + 43 migration-only FKs.
   Include the review-06 unwritten ledger columns in the baseline: `fiscal_period_id`, `is_backdated`,
   `backdated_original_date`, `period_shifted`, plus WIP T-19 failure rows and WO commitment drift.
2. Snapshot/backup; run the **corrected** §2 checks and store `audit.before.json`; no data changed.
3. **Freeze via explicit kill switches** — existing flags are insufficient (G-17): no ledger feature flag is enforced;
   costing's flag blocks all costing routes including reads and does not stop job handlers or procurement's landed
   bridge; counts has no per-action CYCLE switch. Add/verify narrow switches for `imports.post`, `costing.revaluation.post`,
   `costing.cogs_adjustment.post`, direct `landed-costs/{id}/post`, and the job handlers that call broken paths
   (`ledger.import.process`, `costing.cogs.true_up`, `costing.landedcost.allocate`, `costing.standards.revalue`), while
   keeping read endpoints open for measurement. **Widen the baseline/freeze scope beyond import/costing to all posting
   families:** manufacturing/WIP (T-15..T-19, WO release/issue/complete/close), WMS/quality task postings (T-29/T-30:
   putaway, replenishment, status-change, hold/release), bootstrap distribution (T-09) and CostVersion activation.
   Code/config change + named owner; return explicit 409/503, never silent.
4. Classify rows per §1.2; open review queues including WIP close failures, WO commitment drift, NULL period fields
   and cost versions without T-24; do not auto-match ambiguous imports or reset statuses yet.
5. Name DBA/data-repair, release/rollback and finance owners; freeze table names.

**Exit:** installed baseline + `audit.before` exist; kill switches verified; affected rows enumerated; repairs staged;
no production mutation.

### Phase 1 — API contract hardening (0.5–1 week; no schema migration)

- Remove/deprecate 277 aliases; one canonical path per operation; 990 documented reachable ops after cleanup.
- Contract: fill 99 placeholder bodies (88 mounted), 31 missing request bodies; security on 110 ops + define
  `SuperAdminToken`; resolve `GET /reports/stock-ledger` cost-scope mismatch; `Problem` schema; `/mcp`; OpenAPI
  scope/x metadata; runtime vs contract freshness gate.
- Idempotency on all model-mandated commands; If-Match consistent; standardize 412/428; paging incl. balances/
  commitments/counts; typed master DTOs; UoM/currency on quantity reads; `CYCLE`/cancel; drop or implement ignored
  fields; report catalogue slug + typed report rows.
- Fix reachability docs; update stale `HEADLESS-READINESS.md`/`MCP.md`; mention hidden admin aliases.

**Exit:** contract/runtime diff clean; generated-SDK smoke; no duplicate shapes; query/headers enforced; DTO/types
checked; no change to DB data.

### Phase 2 — Migration safety and structural integrity (1–2 weeks; additive + guarded)

**Order matters:** fix schema/backfill mechanics and data cleaning **before** enforcing constraints; do **not** add
immutability triggers before repair/backfill.

1. **One DDL source + installed oracle:** fix metadata/0010 balance drift and other metadata↔migration deltas;
   preserve existing 43 migration-only FKs; generate/guard migrations with `IF NOT EXISTS`/conditional drops;
   upgrade fresh + copy dbs; record installed vs expected.
2. **Data cleaning before each constraint:** orphan resolution → `NOT VALID` FK → validate; duplicate measurement →
   future-row unique/exception; illegal state cleanup; no destructive deletes on facts.
3. **Uniqueness fixes:** replace four over-unique `NULLS NOT DISTINCT` posted constraints with partial unique indexes;
   add partial uniques for five ledger docs; other unguarded families; allocation PK/active-source rule after writer
   design (can defer PK to Phase 3 if writer changes shape).
4. **Fields and constraints:** snapshot `uom_id`/`qty_class` target additions, worksheet UoM/ownership, doc numbers,
   source links; line check with value-only exception; status CHECKs from explicit sets; count tautology; immutability
   triggers after repair (audited exception for status resets/reversals).
5. **Partitions:** add default partitions + maintenance for three parents **before** enabling traffic; record min/max.
   (No need to partition ledger yet — D-01.)
6. **Test gates:** fresh upgrade + dirty upgrade from `0032`; schema snapshot test; existing invariant tests audited/
   fixed (G-16) or marked superseded.

**Exit (structural, not all-zero):** migrations apply to fresh + copy; installed expected schema/FKs match; C-01,
C-02a, C-14 orphans and C-16 partition bounds pass on test fixtures; schema/metadata tests green. **Do not claim
C-03..C-13/C-18..C-21 zero here** — writer repairs are Phase 3. Do not enable posted-immutability before the Phase 3
status/link corrections are complete; sequence repairs first or use the audited maintenance exception.

### Phase 3 — Missing writers, data repair and rebuild (1–2 weeks)

| Workstream | Scope | Exit evidence |
|---|---|---|
| Imports | R-01/R-08; add row→adjustment/`import_batch_id`; evidence-only repair; per-row idempotency; define all import types | POSTED batch ↔ rows ↔ real txns; retry safe; no INVALID row under POSTED; C-12 |
| Value documents | Revaluation/COGS/landed actual through one posting service; fix bridge/source mapping; repair or reset POSTED w/o effect | One cost ledger + txn per value doc; C-11 family checks; C-10 where applicable |
| Group average + cost objects | M-20: resolve group via location membership, pass group id, write item_cost per group; decide ItemCost vs GroupAverageBalance; method enum; tests | Golden group posting, fallback/refusal test; C-10 zero under D-07 |
| Commitments/allocations | M-10/G-09/G-10: allocation writer/release/reallocate or retire; fix over-release; derive balance.qty_committed; backordered/on-order owners | C-06/C-07 zero; release test; no negative availability |
| Counts | M-17/M-07/D-15: qty_class ON_HAND, exclude IN_TRANSIT; snapshot UoM; approval zero/negative guard; snapshot revision semantics; zero-variance exception; count plan CYCLE/cancel; consigned scope | C-13 zero; count acceptance tests |
| Transfers | M-14/M-16/G-14: stage-link table (one per T-10/T-11), fix close/receive guards, receipt completion RECEIVED, in-transit ownership applied, release commitments on close/cancel, `qty_closed` | C-18/C-09 zero; TO fixture with two partial receipts |
| Serial/projections | M-18/M-08/G-20: serial bins or drop columns; IN_TRANSIT state; assign owner for each projection (or retire); detail value allocation C-02b; fix nightly reconcile job and invariant tests | C-02b reported; C-03..C-10 zero; one writer per projection documented |
| Existing jobs/tests | G-16/G-26: fix `ledger_reconcile_balances_job` (detail grain, qty_class, full join), `test_balance_equals_sum_lines`, `test_commitment_le_onhand`, etc. | CI tests assert correct logic; scheduled job observed |
| Manufacturing/WIP | **M-22**: T-19 close value-only (0 qty + residual value) via both paths; consume/release WO component commitments; emit or target-label assembly/WIP events; fixture release→issue→complete→close | C-19 zero; WO commitment and T-19/event fixture |
| Fiscal period gate | **M-23**: resolve and write `fiscal_period_id`, reject closed/locked period, backdate flags, reversal period; or explicitly defer finance boundary and remove claims | C-20 zero; backdated/reversal tests |
| Standard cost versions | **M-24**: allow atomic supersede of prior ACTIVE version + new ACTIVE + T-24 when on-hand; or document single version; correct machine; two-version fixture | C-21 zero; T-24/version fixture |

**Exit:** **all checks in §2 (C-01..C-21, with explained exceptions) zero** on seeded fixtures and full copy; no
POSTED row without real txn; no orphan/unowned projection; golden flows pass; scheduled job executes; Phase 1/2
gates still green.

### Phase 4 — Selective reorganisation (optional; after Phase 3)

Only after the above and written decisions:

- Adopt source-document registry + `DocumentLink` everywhere; remove legacy free-text `source_doc_type` after
  compatibility window.
- Consolidate `GroupAverageBalance` into ItemCost (or chosen canonical store); remove duplicate.
- Decide in-transit authority (`qty_class` ledger vs `InventoryInTransit` per-TO row); derive the other.
- Unify `InventoryWorksheet` vs count policy; retire unused path only after usage audit.
- Consider a generic stock-document model only if a generic UI/API or more document types justify the churn; keep
  explicit tables now.
- Repartition/unpartition ledger or cost journals per D-01 after volume evidence; rename reports/add missing; add
  item-master deferred FKs/policy guards.

**Exit:** signed decision per item; migration reversible; UAT; no break without deprecation window.

---

## 5. Decision → phase matrix and ownership (proposed)

| Decision | Blocked work / phase | Recommended outcome (default) |
|---|---|---|
| D-01 partitioning | Phase 2/4 | Decide; add maintenance or stop partition-driven unique compromises |
| D-02 in-transit authority | Phase 3 (C-09) | Ledger `qty_class=IN_TRANSIT` is quantity fact; `InventoryInTransit` derived per-TO |
| D-03 commitment source | Phase 3 (C-06) | Commitment + allocations source; balance derived |
| D-04 TO partial lines | Phase 3 (TO) | Explicit tested extension or enforce whole-line |
| D-05 count variance | Phase 3 (C-13) | One atomic T-20 for owned non-zero variance; zero variance no txn |
| D-06 bin allocations | Phase 3 | Optional hint only; no availability/cost authority |
| D-07 canonical cost store | Phase 3 (C-10) | ItemCost projection + journal/layers facts; group projection derived |
| D-08 costing methods | Phase 2/3 | One 7-value enum incl. LOT |
| D-09 provenance | Phase 2 | Source registry + DocumentLink; partial unique posted links |
| D-10 imports | Phase 3 | Orchestration over per-row commands; no fake POSTED |
| D-11 consignment seam | Phase 3/4 | Ownership dimension; procurement boundary; append-only/derived consumption |
| D-12 counts create/cancel/negative | Phase 3 | CYCLE valid; cancel path; approval guard |
| D-13 reporting contract | Phase 2/4 | Typed rows + freshness/as_of + slug; views internal |
| D-14 IDs/sequences/DDL | Phase 2 | UUIDv7 + BIGINT sequence; one schema source |
| D-15 consigned counts | Phase 3 (C-13) | Exclude CONSIGNED from count scope; T-23 if ever required |

**RACI additions required before execution (G-19):**

| Area | Accountable | Responsible | Consulted | Informed |
|---|---|---|---|---|
| Model/invariants/decision log | Inventory architecture owner | Data engineer | Ledger/costing/counts leads | Product |
| Ledger/posting/transfers/adjustments | Ledger owner | Backend engineer | Costing/counts | QA/product |
| Costing/valuation (incl. revaluations/landed) | Costing owner | Backend engineer | Finance, procurement | Product |
| Counts | Counts owner | Backend engineer | WMS/operations | Product |
| API/contract | API owner | Backend engineer | domain owners | integration clients |
| Data migration/**backfill execution** | DBA/data engineering lead | Data engineer | domain owners | Change manager |
| **Release/change window + rollback** | Release manager | Platform/infra | DBA, QA | Product |
| **Finance sign-off on valuation corrections** | Finance controller (or delegate) | Costing owner | External accountant | Product |
| Reconcile evidence/QA | QA lead | QA + data engineer | domain owners | product |
| Security/RLS for new tables | Security/platform owner | Platform engineer | DBA | Product |
| Scheduler/jobs/partitions | Platform owner | Platform engineer | DB/infra | operations |

Every D-01..D-15 needs a named decision owner and deadline at Phase 0; decisions D-02/03/04/05/07/12/15 gate Phase 3
work. Non-destructive Phase 1 API and Phase 2 structural work can proceed while a decision is open. Acceptance
condition “no unresolved decision blocks a shipped change” applies per change, with the dependency recorded here.

---

## 6. What to keep; what not to do

**Keep:** tenant-first composite keys/RLS; immutable txn→line→detail ledger; derived balances with watermarks;
generated non-negative availability; lot/serial identity; count snapshot/recounts + explicit state machines; cost
journal/layers per cost object; ownership dimension; explicit document tables per workflow; the measure→freeze→
enforce→backfill→reorg order; not guessing links/backfills.

**Do not:** merge/rename tables or drop duplicate stores before zero-drift and decisions; run Revision 1 SQL or
constraints unchanged; add `qty_base<>0` alone; add `UNIQUE` on nullable `posted_transaction_id` without partial
predicate; update/delete append-only facts; auto-generate missing import transactions or match ambiguous imports;
treat counts' engine allow-list as delivered capability; claim `qty_on_order`/backordered/allocation writers exist;
copy NetSuite's exact count/transfer/worksheet/consignment rules without testing; treat the NetSuite brief as sole
authority for landed cost (still partially verified).

---

## 7. Acceptance for “model and data reconciled”

1. **Model** — `validate_model.py` passes (51/51); 86/86 tables mapped; 70 principal relationships + 114-edge FK
   appendix (43 migration-only FKs, 101 entity pairs); 26 invariants with owner/enforcement; 16 state machines with
   as-built vs target notes; all 26 have a concrete test/gate reference recorded in the Phase 0/1 backlog.
2. **Baseline** — installed-schema snapshot + `audit.before` exist; after-repair `audit.after` has **all corrected
   §2 checks zero** (or explicit signed exceptions), on seeded fixtures and all tenants.
3. **Truth** — no POSTED doc without a real txn; no falsely POSTED import row; no orphan FK candidate; no
   unreconciled balance/cost/serial/lot/in-transit; every projection has one writer or is derived.
4. **Contract** — runtime/contract diff clean; 0 duplicate shapes; idempotency/If-Match/pagination/UoM/currency/
   lifecycle fixed; 99 placeholders + 31 missing bodies + 110 security gaps + stock-ledger scope resolved.
5. **Safety** — immutability triggers after repair; reversal tests; RLS on new tables; backup/restore and rollback
   rehearsal; over-unique constraints removed with documented irreversibility.
6. **Operations** — scheduler dispatches jobs it claims; partition maintenance runs; reconciliation report produces
   and alerts; existing weak reconcile jobs/tests fixed or retired.
7. **Decisions** — D-01..D-15 have owner/status; dependency matrix respected; no unresolved decision blocks a shipped
   change; deferred items have a named owner and date.
8. **Reference** — NetSuite live delta dispositioned, or model explicitly pinned to earlier snapshot; reference
   addendum and counting-basis caveat included.

---

## 8. Immediate next 48 hours

1. Approve Option A and the Revision 2 corrections; assign DBA/data, release/rollback, finance and decision owners.
2. Take installed-schema snapshot + backup; run corrected §2 baseline on a copy; produce `audit.before`.
3. Add the narrow kill switches (or schedule the code change) before any further inventory writes; keep reads open.
4. Create tickets for Phase 1 API fixes and Phase 2 schema work; do not begin Phase 3 writes until Phase 2 tests and
   the fixture suite exist.
5. Hold the D-01..D-15 decision meeting; start with D-01/D-07/D-08/D-15 and `GET /reports/stock-ledger` scope.

**Not in this plan:** product feature prioritisation, UI work, new manufacturing/WMS/quality capability, replacing
SCM Suite, or a big-bang schema rewrite. This is the data-model remediation plan only.
