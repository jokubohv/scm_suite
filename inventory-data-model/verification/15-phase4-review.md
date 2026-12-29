# 15 — Phase 4 independent review: P4-1 D-07 group-average consolidation + P4-2 D-13 typed Stock Ledger / period summary

**Reviewer:** `p3-reviewer` (independent of `p4-coststore`/`p4-reporting`; author of reviews 11/11a/12/13/14/14a)
**Date:** 2026-12-25 (America/New_York)
**Repository:** `/Users/jokubo/Documents/hive/scm_suite`, `main` @ `8058075` + uncommitted Phase 0–4 tree
**Head:** `0041_group_average_consolidation` (41 revisions; single chain `0001`→`0041`)
**Scope:** P4-1 (D-07 group-average consolidation; `0041_group_average_consolidation`) and P4-2 (D-13 slice 1:
typed Stock Ledger rows + NetSuite-shaped period summary) per [`../phase4/PHASE4-PLAN.md`](../phase4/PHASE4-PLAN.md),
[`../phase4/PHASE4-STATUS.md`](../phase4/PHASE4-STATUS.md), [`../phase4/coststore.md`](../phase4/coststore.md),
[`../phase4/reporting.md`](../phase4/reporting.md); regression, Phase 3 release-readiness check, remaining D-13/Phase 4.
**Write scope:** this file only. No edits/fixes, no commit/push, no production DB; `inv-s0-gate` untouched.
Disposable container `inv-p4rev-pg-2026` (`postgres:17-alpine`, `127.0.0.1:55467`) + probe DBs
`inv_p15_probe`/`inv_p15_fresh`/temp migration DB; removed after. Scratch/probes under `/tmp` only.

---

## 0. Verdict

| Level | Count | Summary |
|---|---:|---|
| BLOCKER | **0** | No product/runtime defect found in P4-1 or P4-2. |
| **MAJOR** | **1 (test-only)** | **`app/tests/unit/tools/test_inventory_baseline_integration.py` was not updated for 0041**: it still asserts `installed_core_tables == 87` / `local_foreign_keys == 303` (lines 72, 77, 99, 100) while the correct 0041 values are **86 / 300**. With `INVENTORY_BASELINE_TEST_DSN` set (the documented way to run it) the unit suite is **893 passed + 1 failed** (combined migrations+contracts+unit: 1145 passed, 1 failed, 0 skipped), not "unit 894". This is a stale test-count regression from P4-1's baseline re-measure; fix the four numbers (and comment) — no product change. |
| MINOR | **2** | **M1** `phase4/reporting.md` §2.2's `as_of` example shows `+00:00`; the actual `StockLedgerSummaryPage` response serializes `as_of` as `…Z` (Pydantic datetime; valid ISO-8601 UTC, but the doc example and `posting_at`'s `+00:00` differ). **M2** `RELEASE-READINESS.md` (still the 0040-conditional record, as intended) lists C1 `ruff check app` / C2 `mypy app` as failing; both now pass at 0041 (`ruff check app`: All checks passed; `mypy app`: Success, 291 files). Refresh when a 0041 release-readiness record is written. |

**P4-1: PASS (product/implementation verified; one stale test count).** Mirror table really gone; 0041
fresh/downgrade/dirty/re-upgrade verified; derived `/group-average-balances` from canonical `item_cost` verified;
C-10 canonical group gate non-vacuous; oracle/baseline/model/validate/gates consistent.
**P4-2: PASS (implementation verified; no functional defect found).** Typed Stock Ledger rows, period-summary
arithmetic/mapping/dates/filters/cursor/scope/freshness/currency, filter fixes, catalogue and contract/runtime all
reproduce; one doc example nit (M1).
**After updating the four stale test numbers, all suites are green and P4-1/P4-2 can be accepted.** Phase 4 as a
whole is not complete: P4-3 (D-09 provenance), P4-4 (partition/volume), P4-5 (worksheet-vs-count audit) remain
planned; the D-13 follow-up items in §4 remain. Phase 3 release readiness stays **0040-conditional** and was not
regressed by 0041 (fresh 22/22 gates; oracle/baseline updated).

---

## 1. P4-1 — D-07 group-average consolidation

### 1.1 NetSuite reference — verified
Fetched `section_4345703444.html` ("Group Average Costing"): it states one average cost per item across multiple
locations within a location costing group; "First, create a location costing group record… assign one or more
locations to a location costing group"; "Individual items aren't assigned to a location costing group"; "The single
average cost is calculated by dividing the total inventory value across locations by the total quantity across all
locations"; "This calculated cost is synced within the group"; "If you assign an item to the group average costing
method, its locations must belong to a costing group for group calculations to apply. Otherwise, the item's costing
method is Average." The handoff's citation is accurate. "NetSuite has no separate group-average balance record" is
an inference from the page's model (the page describes no such record), labelled "reference data only; no parity
claimed" — acceptable.

### 1.2 Migration 0041 — own `inv_p15_mig` probe + committed tests
- Fresh `alembic upgrade head` → `0041_group_average_consolidation` (41 revs); `to_regclass('costing.group_average_balance')`
  is NULL; table absent from `information_schema`; `0011_costing` no longer compiles the mirror (17 tables), so
  0041's guarded `DROP TABLE IF EXISTS` is a no-op on fresh rebuild.
- **Downgrade to 0040** (`downgrade 0040_phase3_closure`): table restored with **14 columns**, the 10 expected
  constraint/index names (`pk_group_average_balance`, `uq_group_average_balance_tenant_id_id`, `uq_group_balance`,
  2 CHECKs, 3 FKs, `ix_group_average_balance_group`, `ix_group_balance_noncurrent`), RLS true, policies
  `system_tenant_read`/`tenant_isolation`, touch trigger `trg_group_average_balance_touch`, 0 rows.
- **Dirty 0040 shape**: seeded canonical `item_cost` group row (qty 30 / value 210 / avg 7, `GROUP_AVERAGE`,
  `location_id NULL`) + a mirror row (same numbers) → `upgrade head` drops the mirror table and row and **preserves**
  the canonical row (30 / 210 / 7); downgrade restores the empty mirror shape and canonical stays; re-upgrade drops
  the mirror again. My probe: `MIG-1..4` all pass; `test_0041_group_average_consolidation.py` 4 tests pass in the
  migrations suite (94 passed).
- Guarded/idempotent downgrade (`IF NOT EXISTS`, existence-checked FKs, `DROP TRIGGER/POLICY IF EXISTS`, role guard)
  is sound; no other relation depends on the mirror. Mirror values are derived and **not** restored (documented,
  fresh-rebuild path — accepted W2 residual).

### 1.3 Derived `/group-average-balances` — own probe
Inserted into the probe tenant: one canonical `(GROUP_AVERAGE, location_id NULL, group G)` `item_cost` row
(qty 30 / value 210 / avg 7, status CURRENT) and one out-of-group `AVERAGE` row at a location (qty 5 / value 50).
`CostingService.group_average_balances(...)`:
- `item_id` filter → **1** item; `group_id=G` → **1** item (avg `7.000000000000`, qty 30, value 210, status CURRENT,
  `last_cost_ledger_seq` 3); unknown group → **0**; the out-of-group AVERAGE/fallback row is **excluded**.
- Row carries `item_id`, `location_costing_group_id`, `qty_on_hand`, `value_base`, `avg_cost`,
  `last_cost_ledger_seq`, `status`; `id`/`tenant_id`/audit/version are null (optional DTO fields; `GroupAverageBalanceOut`
  has 14 fields; `model_validate` accepts the derived row). This is the intentional derived-read behaviour
  ("same DTO/fields", audit fields nullable) — clients must key on `(item, group)`, not the removed mirror `id`.
- `sync_group_average_balance` and `group_average_projection_drift` are gone from the repository;
  `CostingService.reconciliation()` keys are `['as_of','checked_positions','drift_count','policy_version']` — no
  `group_average_drift_count`.
- Route path/scope/params unchanged (`GET /api/v1/group-average-balances`, `COST_READ`, `item_id`/`group_id`);
  committed costing suite (31 tests) covers HTTP read, in-group arithmetic/shared average, out-of-group fallback,
  in-transit settings and worksheet prohibition — all pass in my full-integration run.

### 1.4 C-10 gate (no mirror; canonical) — non-vacuous (own probe)
`tools/phase3_checks.py` C-10 now has six gating components: `balance_value_projection`,
`item_cost_vs_cost_ledger_entries`, **`group_average_canonical_cost`**, `group_cost_qty_vs_ledger_balances`,
`layer_projection_vs_item_cost`, `cost_method_and_group_fallback_grain`; there is **no**
`group_average_mirror_vs_canonical` component and no `group_average_balance` SQL.
- On my canonical group row: `group_average_canonical_cost` violations 0, `{canonical_group_cost_objects:1,
  avg_cost_mismatches:0, zero_qty_value_rows:0}`.
- Corrupting canonical `item_cost.avg_cost` 7 → 999: component violations **1**, metrics `avg_cost_mismatches:1`,
  sample `{expected_avg_cost:'7', stored_avg_cost:'999', qty_on_hand:'30', value_base:'210', problem:
  'group_average_avg_cost_differs_from_value_over_qty'}` → non-vacuous.
- qty 0 / value 0 → 0 violations; a qty 0 / value 5 update is rejected by the DB trigger
  (`item_cost value must be zero when qty_on_hand is zero (DM-COST-01)`), so the gate's `zero_qty_value_rows`
  branch is defensive (unreachable without disabling the trigger). C-17 no longer audits the retired mirror state.
- Committed negative `test_c10_group_average_canonical_cost_detected` passes in the phase3 suite; the old
  mirror-drift negative was replaced by canonical `avg_cost` and qty corruption cases (no vacuous test).

### 1.5 Counts / model / no dangling references
- Oracle: **287 tables / 865 FKs / 827 unique-PK / 559 checks / 1,258 indexes / 48 costing + 3 default partitions**
  (0040: 288/868/830/561/1263 → exactly one table, 3 FKs, 3 unique/PK, 2 checks, 5 indexes removed).
- Baseline strict: **86/86** core tables, 57/57 partitions, 43/43 migration-only, **300/300** installed FKs
  (257 metadata + 43 migration-only), **35/35 probes ok**, 0 errors; RLS **86 with / 0 without**, 172 policies.
- `validate_model.py`: **PASS 51/51**, coverage **86/86**; chain 41 ending 0041; parallel plan migrations=41;
  feature sets validate 16/16. Model handoff counts (51 entities / 69 relationships / 112 edges / 99 pairs) are
  reflected in the validated pack (51 checks, 86 tables, `fk_edges` 112/99).
- Runtime API route present; contract surface for `/group-average-balances` unchanged (P4-1 adds no contract
  change). Grep for `group_average_balance`/`sync_group_average_balance`/`group_average_drift_count` finds only
  comments, historical docs (labelled), migration/downgrade constants, and tests asserting absence/retirement — no
  runtime query, no config entry, no contract schema.
- Residual (recorded): fresh-rebuild only, no mirror-value migration; C-10 still excludes `cost_variance`/period
  (C-20/C-21) and does not claim NetSuite parity; frozen 43-row migration-only FK appendix remains a follow-up.
  `phase3/PHASE3-EXIT.md`/`RELEASE-READINESS.md`/`gates.md` body stay at 0040 with P4-1 addenda (historical).

---

## 2. P4-2 — D-13 typed Stock Ledger + period summary

### 2.1 NetSuite reference — verified
Fetched `section_4521145431.html` ("Viewing the Stock Ledger"): all 20 column names are present (Beginning Inv Qty
On-Hand, Beginning Average Cost, Beginning Inv On-Hand Value, Receipts, Other Inv Inputs, Total Input Quantity, Value
of Inputs, Last Receipt Date, Sales, Other Inv Outputs, Total Output Quantity, Value of Outputs, Last Sales Date,
Ending Inv Qty On-Hand, Ending Average Cost, Ending Inv On-Hand Value, Location/Description/Class/Department/
Subsidiary); quotes verified: quantities in **stock units**, values in **primary currency** (OneWorld: subsidiary
primary currency); Receipts = item receipts/standalone bills/assembly builds/work order completions; Other Inv
Inputs = customer returns/positive adjustments/positive transfers/positive worksheet adjustments; Sales = cash
sales/standalone invoices/item fulfillments; Other Inv Outputs = assembly unbuilds/work order issues/negative
adjustments/negative transfers/negative worksheet adjustments; beginning average = beginning value / beginning qty
("can be different from the item cost recorded for the item"); ending qty = beginning qty + (total input − total
output), ending value analogous, ending average = ending value / ending qty; last receipt/sales = most current
transaction between From and To, blank if outside. The handoff's formulas and labels are accurate; the page is not
explicit about the From-boundary convention and the repo labels its choice (`beginning < date_from`, flows
inclusive) as repo-defined — acceptable. Deliberate differences (no GL, no FX/Multi-Book, no cash-sale/standalone
invoice documents, consigned included by default, in-transit excluded, value-only capitalisation basis, TO/transfer
legs and reversals mapped as Other Inputs/Outputs, average = period value/qty not item_cost.avg_cost) are labelled
in `reporting.md` §4.2 — no parity claim.

### 2.2 Typed Stock Ledger rows — own HTTP probe (fresh 0041, real `LedgerService` postings)
Set up a tenant with `LedgerService` postings on a probe DB (opening receipt 10/100 + opening T-24 revaluation +5;
Nov receipts/adjustment/fulfilment/other output/value-only classes/TO-agnostic moves; L2 receipt with class/dept/
sub) and called the mounted reporting router:
- `v_stock_ledger` has **37** columns = `StockLedgerRow` fields; a full response row has all 37 keys; decimal fields
  (`qty_base`, `value_base`, …) are fixed 12-dp strings (e.g. `"0.000000000000"` pattern, no scientific notation);
  `posting_at` ends `+00:00`; `transaction_date` is `YYYY-MM-DD`; `item_id` canonical UUID string.
- `fields=item_id,location_id,qty_base,posting_at,transaction_date` → response row has **exactly** those keys (no
  null padding); unknown field → 422 `REPORT_FIELD_NOT_ALLOWED`.
- Cursor over the stock ledger (limit 2, following `next_cursor`) reproduced all 16 line ids in order, no
  duplicates; `ReportPage` remains for the other 20 reports (unchanged).
- Filters: `transaction_type=T-01` → 5 rows; `source_doc_type=P15SRC` → 1; `date_from/date_to` Nov → 13;
  `class_ref=P15-CLASS-A` → 1. These are the pre-existing `transaction_type`/`source_doc_type`/date binds that
  previously failed/were dropped — now working (see §2.4).
- `reporting.read`-only principal → **403 FORBIDDEN_SCOPE** on both `/reports/stock-ledger` and the summary;
  `reporting.cost.view` required as before.

### 2.3 Period summary — own independent arithmetic probe
Same tenant; full period `2026-11-01..2026-11-30`, L1 expected vs **observed** (all match):
beginning 10 / 105 / 10.5 (opening receipt 10/100 + opening T-24 +5; opening is strictly before `date_from`);
receipts qty 8 (11-01 +5/60 and 11-30 +3/27; **last receipt 2026-11-30**); other inputs 2 (11-10 adjustment 2/18);
total input 10; **value of inputs 111** (87 receipts + 18 adjustment + 6 T-24 reval; excluded T-04 COST_ONLY +50,
T-06 VARIANCE +30, T-25 COGS_ADJUST +20, T-28 DROP_SHIP +10 **not** counted); sales 4 (11-15 fulfilment −4/−40;
**last sales 2026-11-15**); other outputs 1 (11-20 adjustment −1/−8); total output 5; **value of outputs 50**
(40 sales + 8 adjustment + 2 T-26 LANDED_COST −2); ending qty **15** / value **166** / avg **11.066666666667**
(= 166/15; the IN_TRANSIT +2/20 line and 12-01 receipt 7/70 are excluded; identities hold exactly with Decimal).
- L2 row: beginning 0; receipts 1/10; ending 1/10/10; class P15-CLASS-A, dept P15-DEPT, sub P15-SUB retained.
- **Narrow window 11-05..11-10**: L1 beginning 15 / 165 / 11.0; only 11-10 adjustment in period → other inputs 2 /
  value inputs 18; receipts 0; ending 17 / 183 / 10.764705882353; last receipt/sales both null (receipts on 11-01
  and 11-30, sale on 11-15 are outside); L2 receipt on 11-05 is in-period (receipts 1; last receipt 11-05).
- **Equal-day 11-15..11-15**: beginning 17 / 183; sales 4 / value outputs 40; ending 13 / 143 / 11.0; last sales
  11-15; last receipt null — confirms inclusive bounds and beginning/flow split.
- Filters: class A → only L2; class B → 0; location L2 → L2 only; `ownership=OWNED` → both; `ownership=CONSIGNED`
  → 0. Cursor limit 1 over 2 grains: first page has `next_cursor`, second page ends it, union = 2 distinct grains.
- Errors: missing `date_to` → 422 `VALIDATION_ERROR`; reversed range → 422 `REPORT_DATE_RANGE_INVALID`; bad
  ownership → 422 `REPORT_FILTER_INVALID`; malformed cursor → 400 `REPORT_CURSOR_INVALID`; summary export →
  404. `as_of` present (UTC, `…Z` — see M1); `currency_code` = `USD` (tenant base); `freshness.view_name` =
  `v_stock_ledger`, `materialized=false`, `max_staleness_seconds=0`.
- **Data scope**: inserting `platform.user_data_scope` LOCATION=L1 for the user → summary 1 row (L1) and stock-ledger
  15 rows (L1 only); CLASS=P15-CLASS-A → summary 1 row (L2, class A) and stock-ledger 1 row. This exercises the fixed
  `:scope_*` placeholder and uuid→text location cast; tenant isolation from the committed test also passes.
- Committed integration tests (`test_stock_ledger_reporting.py`, 9 tests) pass: typed rows/filters/paging/scope;
  positive fixture (incl. assembly build/unbuild, WIP completion, KIT_FULFILLMENT, count variance, worksheet,
  receipts on both bounds); TO T-10/T-11 IN_TRANSIT exclusion + reversal mapping; value-only classes; zero/negative
  qty/value; dimension grain + cursor; consigned ownership mapping; data scope/tenant isolation; validation/unknown
  report. Pure mapping/SQL/DTO tests (`test_reporting_period_summary.py`, 13) pass; reporting suites 47 passed (+1
  known ATB pre-existing failure).

### 2.4 Pre-existing reporting filter fixes — verified
- Date filters now bind `date`/`datetime` values (my stock-ledger Nov date filter returned 13 rows without DB
  error); timestamp/bool coercion covered by unit tests.
- Data scope: `:scope_*` placeholders + `CAST(location_id AS text)` verified by the LOCATION/CLASS probe above.
- `transaction_type` and `source_doc_type` (declared but previously dropped) now filter (5 and 1 rows above).
- Cursor values for date/timestamp/int/numeric order keys are coerced; unit tests cover V-04/V-18/V-11..13 style
  keys; stock-ledger's own uuid/uuid cursor passes my paging check.

### 2.5 Route / contract / catalogue — verified
- New route `GET /api/v1/reports/stock-ledger-summary`: runtime **985 paths / 1,263 ops**, aggregate **995 paths /
  1,274 ops**; contract diff `ok: true`, `live_operations=1263`, aggregate 1274, mounted-not-declared = [],
  implemented-declared-not-mounted = []; `export_runtime_openapi --check` current; generate `--check` written [];
  lint PASS; `app/tests/contracts` **158 passed**.
- Runtime summary operation carries `x-required-scopes: ["reporting.cost.view"]`; stock-ledger 200 is
  `$ref StockLedgerPage`; summary 200 `StockLedgerSummaryPage` (typed); fragment path exists with
  `fs15_get_api_v1_reports_stock-ledger-summary`, `x-implemented: true`; operation registered in catalogue
  `ENDPOINTS`/`ROUTE_SCOPES`.
- Catalogue: `items` = 21 views / `total` 21 (unchanged); additive `derived` = 1 entry
  `{path:/api/v1/reports/stock-ledger-summary, slug:stock-ledger-summary, scope:reporting.cost.view,
  required_filters:[date_from,date_to], exportable:false}`; `REPORT_SLUGS` remains the 21 view slugs (setdefault keeps
  `stock-ledger`), `REPORT_ALIASES` unchanged → `GET /reports/stock-ledger-summary/export` returns 404 (verified);
  unknown report/route 404 as before.
- **Naming/route judgment (reviewer):** flat sibling `/reports/stock-ledger-summary` is consistent with the existing
  flat `/reports/*` endpoint family and avoids the export-route clash; field names (`beginning_value`/`ending_value`,
  `*_qty` vs `*_qty_on_hand`, `derived`) are clear enough and the mixed suffix is documented. No rename required
  before regen; moving to a nested `/reports/stock-ledger/period-summary` would be a gratuitous churn. Accept.

---

## 3. Regression, suites, static gates

| Check (my runs, head 0041, own container unless noted) | Result |
|---|---|
| `pytest app/tests/migrations app/tests/contracts app/tests/unit` (all DSNs incl. `INVENTORY_BASELINE_TEST_DSN`) | **1145 passed, 1 failed, 0 skipped** (94 + 158 + 894 = 1146) — the failure is the stale baseline-integration test (§0/§3.1) |
| `app/tests/migrations` alone | **94 passed** (includes 4 × 0041, fresh oracle/metadata reconciliation) |
| `app/tests/contracts` | **158 passed** |
| `app/tests/unit` (all DSNs) | **893 passed, 1 failed** — `test_inventory_baseline_integration.py::test_baseline_cli_against_migrated_database` |
| `app/tests/integration` (`-n 4 --dist loadfile`, all DSNs) | **561 passed, 7 failed, 4 skipped** (572 collected) — exactly the 7 known pre-existing failures (platform_admin 1, outbox_jobs 2, finance_reference 2, reporting ATB 1, attachments 1); +9 vs review 14a (the new Stock Ledger tests) |
| `app/tests/integration/reporting` + `app/modules/reporting/tests` + `app/tests/unit/reporting` + `invariants/test_reporting_readonly.py` | **47 passed, 1 failed** — only the known `test_v21_projects_latest_fs09_atb_event` (outbox partition, pre-existing) |
| `app/tests/invariants` | **135 passed, 1 skipped** (pre-existing platform-roles skip) |
| `python3 -m ruff check app` | **All checks passed** (release-readiness C1 no longer reproduces) |
| `python3 -m mypy app` | **Success: no issues found in 291 source files** (C2 no longer reproduces) |
| Fresh `alembic upgrade head` → 0041 + `tools/phase3_checks.py` | **22/22 PASS**, exit 0, `not_evaluated=[]`, read-only enforced; C-10 six components incl. canonical group cost, no mirror |
| Oracle / baseline / validate / chain / manifests | 287/865/827/559/1258; 86/57/43/300 + 35/35 probes, RLS 86/0/172; validate 51/51 coverage 86/86; chain 41; parallel 41; features 16/16 valid |
| Contracts | export current; generate fresh; lint 0/0; diff `ok:true`; hashes unchanged after diff; runtime 985/1263, aggregate 995/1274 |

### 3.1 The one failure — exact defect
`app/tests/unit/tools/test_inventory_baseline_integration.py` (optional DB integration test, runs when
`INVENTORY_BASELINE_TEST_DSN` is set):
- line 72 `assert diffs["core_tables"]["installed_core_tables"] == 87` → actual **86**
- line 77 `assert diffs["fk_totals"]["installed"] == 303` → actual **300**
- line 99 `assert report["installed"]["summary"]["core_tables"] == 87` → actual **86**
- line 100 `assert ...["local_foreign_keys"] == 303` → actual **300**
The baseline CLI output itself is correct (87→86, 300; all other assertions in that test hold: schema/read-only/
alembic/model match/diff statuses/partitions 57/migration-only 43/probes 35 incl. CNT-01..04 ok & 0/row-counts
disabled/RLS 0 without). Changing only those four constants in a `/tmp` copy made every remaining assertion hold.
The comment at line 76 (`303`) and no other hardcoded 87/303 assertions were found elsewhere in tests.
Root cause: P4-1 updated `tools/inventory_baseline.py` TARGETS and `app/tests/unit/tools/test_inventory_baseline.py`
but missed this second file. Impact: **test-only**; default unit run without `INVENTORY_BASELINE_TEST_DSN` skips it
(which is why a 889+5-skip run can look green), but the full-DSN suite — the configuration used by reviews
13/14/14a — is red and the claim "unit 894 passed" is not reproducible at 0041. **Fix: 86/300 in lines 72,77,99,100.**

### 3.2 No test weakening
P4-1 replaced the mirror-drift negative with **stronger** canonical negatives (`avg_cost` corruption and
group-qty-vs-ledger corruption), and the committed 0041 tests exercise fresh/downgrade/dirty/re-upgrade; counts and
expectations were updated for head/count changes (0033/0034/0035–0040, phase2 exit gates, baseline). P4-2 adds 13
pure + 9 integration tests (independent hard-coded expectations, real `LedgerService` postings, negatives for
negative/zero values, scope/tenant, filters, cursor, errors); count-only updates in
`test_fs15_readmodel_contracts`/`test_phase1_contract_hardening`/`test_mcp` were for the new operation (approved) and
the other 20 reports' contract remains `ReportPage`. Existing reporting tests still pass (47 incl. reporting
readonly); `test_available_to_build_passthrough` failure is the known pre-existing outbox-partition issue, untouched.
The only regression is the missed test-count file above. Skips are pre-existing environment skips
(`invariants` platform roles; 4 integration skips unchanged from review 14a).

### 3.3 Phase 3 release readiness / not regressed
`RELEASE-READINESS.md` remains the 0040-conditional record (not rewritten by P4; P4-1/P4-2 addenda only). At 0041
Phase 3 functional evidence is not regressed: fresh 22/22 gates, oracle/baseline refreshed and matching, Phase 3
migrations 0040/0041 chain intact, phase3 tests 23 pass inside the 561-pass integration run, contracts 158,
`validate_model` 51/51. C1/C2 (ruff/mypy) now pass at 0041 — so the 0040 release record's two static blockers are
resolved (M2: refresh when a 0041 readiness record is authored). C3 (commit/PR/CI), PG16/UAT/ops sign-off remain
release-manager/user items; nothing in P4-1/P4-2 regressed them. Release readiness verdict stays **CONDITIONAL GO —
fresh-rebuild path**, not a Phase 4 close.

---

## 4. Remaining D-13 / Phase 4 items (recorded; not blockers)
- **D-13 remaining:** the other 20 view reports remain dynamic `ReportPage`/`dict` rows (only Stock Ledger typed);
  no Revenue / Revenue Detail reports; no period-summary export (`exportable:false`; `/reports/stock-ledger-summary/export`
  → 404); summary is request-time aggregation over `v_stock_ledger` (no new view/table, no benchmark/EXPLAIN —
  materialise if history/volume grows); role-level data scopes and `include_descendants` still not honoured
  (user-level `user_data_scope` only — pre-existing); `ownership` enum includes `IN_TRANSIT` (returns no on-hand
  rows); accounting definitions (no GL: beginning/ending are ledger value truth incl. capitalising value-only
  classes, excluding COST_ONLY/VARIANCE/COGS_ADJUST/DROP_SHIP) are repo definitions, not a GL balance; no
  Multi-Book/FX/per-subsidiary primary currency; TO/consigned/reversal/build mappings are repo mappings labelled
  against the NetSuite page; consigned stock included by default; `as_of` is computation time, not close date.
- **P4-1 remaining:** fresh-rebuild only, mirror rows not migrated; frozen 43-row migration-only FK appendix;
  C-10 excludes `cost_variance`/period; model/`fk_edges` counts validated at 0041; `build_model.py` regenerates
  cleanly now (dev-tool residual otherwise closed).
- **Phase 4 backlog:** P4-3 D-09 provenance registry/`DocumentLink`, P4-4 partition/volume, P4-5 worksheet-vs-count
  usage audit remain planned; generic stock-document model remains no-go.
- **Notes (not findings):** derived `/group-average-balances` rows have null mirror `id`/tenant/audit/version (DTO
  optional; key on item+group) — documented; 0040/phase3 historical docs keep 0040 counts (labelled historical,
  with P4-1 addenda); `RELEASE-READINESS.md` must be refreshed for 0041 wording (M2).

---

## 5. Findings index / hygiene

- **MAJOR-1 (test-only):** stale 0041 counts in `app/tests/unit/tools/test_inventory_baseline_integration.py`
  (`87→86`, `303→300` at lines 72,77,99,100) → unit 893 pass/1 fail under `INVENTORY_BASELINE_TEST_DSN`;
  combined 1145/1 fail. Fix four numbers; no product change.
- **MINOR-1:** `phase4/reporting.md` §2.2 `as_of` example `+00:00` vs actual response `…Z` (Pydantic datetime).
  Valid ISO-8601 UTC; align doc example or use `TimestampString` if exact string parity with `posting_at` matters.
- **MINOR-2:** `RELEASE-READINESS.md` (0040) lists ruff/mypy as failing; at 0041 both pass (`ruff check app`,
  `mypy app` 291 files). Refresh when 0041 release readiness is recorded.
- Hygiene: container `inv-p4rev-pg-2026` + probe DBs removed; scratch in `/tmp` only; `HEAD` `8058075`;
  `git status --short` 201 entries before/after (report inside untracked tree); **no commit/push**, no production DB,
  `inv-s0-gate`/`audit.before.json` untouched; contract hashes verified unchanged after diff run; only this file
  written by me.

**Bottom line:** P4-1 and P4-2 are correctly implemented and independently reproduce: the group-average mirror is
gone with a sound reversible 0041 and a derived canonical API; C-10 gates canonical group cost non-vacuously; the
Stock Ledger is typed and the period summary's arithmetic/mapping/dates/filters/cursor/scope/currency match the
documented NetSuite-shaped design, with the pre-existing reporting filter defects genuinely fixed; contracts/runtime
are fresh (985/1263; 995/1274) and the full integration run is 561/7 known/4 skip. **One test-maintenance regression
must be fixed before calling the unit suite green: update the four stale baseline counts in
`test_inventory_baseline_integration.py` (87→86, 303→300).** After that, P4-1/P4-2 can close; Phase 4 remains
incomplete on P4-3..P4-5 and the recorded D-13 follow-ups; Phase 3 release readiness stays 0040-conditional.
