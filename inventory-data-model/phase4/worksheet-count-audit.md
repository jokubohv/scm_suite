# Phase 4 — P4-5 worksheet vs count usage & policy audit

**Date:** 2026-12-27 (DB evidence 2026-12-28 UTC; P4-5a residual closure 2026-12-28; FS-05 post-closure follow-ups 2026-12-28) · **Head:** `0042_source_document_registry` at audit/P4-5a start; worksheet changes are migration-free and apply equally on current head `0043_partition_defaults` (P4-4a, owned by a concurrent workstream; no worksheet/count code touched)
**Scope:** P4-5 (InventoryWorksheet vs Inventory Count policy) — usage audit, NetSuite-referenced
semantics, as-built gaps, decision and residual. The original P4-5 audit made **no runtime/schema
changes**; **P4-5a high-severity worksheet guards were implemented 2026-12-28 (§10)** with **no
migration/head change**; **P4-5a remaining decisions were implemented/decided 2026-12-28 (§13)**,
also migration-free.
**Guardrails:** no commit/push; no production DB; disposable PostgreSQL 17.12 only (`p4-audit-pg`,
removed after runs); `inv-s0-gate` untouched.
**Related:** [PHASE4-PLAN.md](PHASE4-PLAN.md) P4-5, [PHASE3/DECISIONS.md](../phase3/DECISIONS.md)
D-05/D-07/D-12/D-15, [PHASE3/OPEN-DECISIONS.md](../phase3/OPEN-DECISIONS.md), GAP-REMEDIATION-PLAN
M-15/I-09/I-11/A-09, [ENTITY-CATALOGUE.md](../ENTITY-CATALOGUE.md) `InventoryWorksheet`/`InventoryCount`.

## 1. Decision

**Keep both `InventoryWorksheet` (T-08) and `Inventory Count` (T-20/T-23). Do not unify or retire
either path. No API break.** The plan's default ("usage audit first; keep both until evidence justifies
retiring one") is confirmed by the evidence:

- **Neither path is unused.** `InventoryWorksheet` has a live routed API (6 paths / 9 operations),
  three RBAC scopes, a seeded transaction type (`T-08`), a real posting path (T-08 / `WORKSHEET`),
  a costing guard (group-average), a currency-change blocker reference, reporting classification, and
  tests. `Inventory Count` is a full module (6 tables) with 36 paths / 42 operations in runtime OpenAPI
  (20 paths / 24 operations canonical, including WMS's cycle-count request), seven RBAC scopes, a seeded
  feature flag, three seeded jobs, WMS integration, approvals, 64 behaviour tests and reporting.
- **The two are semantically distinct in NetSuite and in the repo.** Worksheet = absolute quantity/value
  reset (T-08), not a count workflow. Count = physical-count workflow (snapshot → capture → complete →
  approve/reject) that generates incremental variance adjustments (T-20 owned / T-23 consigned). Merging
  them would erase that distinction and break two documented API surfaces without evidence.
- **No retro/retirement**: there is no evidence that worksheet is unused or superseded. The P4-5 audit
  found guard gaps (§5); **P4-5a (2026-12-28) implements the high-severity guards** — numbered/
  lot-serial lines and items, consigned/non-OWNED ownership, inactive items, the 1,000-line cap,
  `worksheet_type`, and post status — at create/PATCH/post and in the ledger T-08 posting path (§10).
  The remaining P4-5a decisions are now implemented or explicitly decided (§11, §13): snapshot
  drift returns `409 WORKSHEET_SNAPSHOT_DRIFT` with an optional tolerance setting; single-step post
  is retained (no approval route; `inventory.worksheet.approve` stays unused — documented residual);
  LIFO/FIFO worksheets **average cost and lose layer history** (NetSuite parity; implemented
  post-closure 2026-12-28 — see §13.3 and [fs05-postclosure-fixes.md](fs05-postclosure-fixes.md));
  T-07/T-20/T-23 and transfers keep normal layer costing. The pre-existing FS-05 multi-layer
  cost-entry uniqueness defect and the review 19 M1 5e-12 transfer/reversal drift were fixed
  2026-12-28, migration-free (see §13.3, [fs05-multilayer-fix.md](fs05-multilayer-fix.md),
  [fs05-postclosure-fixes.md](fs05-postclosure-fixes.md)); DB CHECK/trigger is deliberately deferred;
  DTO/catalogue wording is updated. None is a reason to retire the path.
- **Citation corrections:** §2 records the corrected Oracle pages. The `PHASE4-PLAN.md` P4-5 row now
  cites Inventory Adjustments (`section_N2259648`), Creating an Inventory Worksheet
  (`section_161981128590`) and Consigned Inventory Management (`article_94502112`). FS-04/DATA-MODEL
  wording still says "trigger" and describes the unimplemented drift/approval flow; see §11 item 8 for
  the doc follow-up (lead-owned).

## 2. NetSuite references (fetched 2026-12-27/28; reference data only)

| Topic | Oracle URL | What the page says (used for policy) |
|---|---|---|
| Inventory Adjustments | [section_N2259648](https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/section_N2259648.html) | Two forms: **Inventory Adjustment** is inclusive/incremental (adds 10 to previous); **Inventory Worksheet** is exclusive/absolute (resets count to 10 regardless of previous count). "For serialized or lot-numbered items, you can use the Inventory Adjustment form only." |
| Creating an Inventory Worksheet | [section_161981128590](https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/section_161981128590.html) | Transaction form. "You can't use them for lot-numbered, serialized, or inactive items." Up to **1,000 line items** per worksheet. LIFO/FIFO cost is averaged and costing history is lost. Worksheets post at start of transaction date; supports first/last in day; bin and inventory-detail handling. |
| Physical Inventory Worksheet (report) | [section_N2354418](https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/section_N2354418.html) | A **report** listing on-hand inventory for physical counting (name, description, preferred vendor, qty on hand) with lines to record counts; if discrepancies, adjust via Inventory Adjustments. It is **not** the Adjust Inventory Worksheet transaction form. |
| Inventory Count | [section_N2296970](https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/section_N2296970.html) | Manual vs calculated counts; Start snapshots on-hand; complete → approve/reject; approved count generates variances between snapshot and final count; Recalculate Snapshot preference; cannot approve a count resulting in zero or negative inventory. |
| Working with an Inventory Count | [section_N2299731](https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/section_N2299731.html) | Start snapshot by bin and serial; Count Detail for lot/serial/status; Complete → Completed/Pending Approval; Approve or Reject (reject returns to Started/recount; optional Recalculate Snapshot); "Two inventory adjustment transactions may be created ... one positive ... one negative"; review Adjusted Quantity/Variance Detail. |
| Consigned Inventory Management | [article_94502112](https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/article_94502112.html) | Consigned items cannot be added to **Inventory Worksheet** (also standalone Vendor Bill/VRA, Cash Refund, Credit Memo, Blanket PO, Inbound Shipment); no consigned↔non-consigned status change. |
| Consigned Inventory Counts | [section_0327125707](https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/section_0327125707.html) | Manual or calculated counts for vendor-consigned items are supported; specify the consigned inventory status to distinguish from non-consigned; approved count may generate one adjustment to increase or decrease on-hand. |
| Consigned Inventory Adjustments | [section_0218010438](https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/section_0218010438.html) | Inventory adjustments can update vendor-consigned on-hand qty/value; consigned statuses distinguish consigned quantities. |
| Group Average Costing | [section_4345703444](https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/section_4345703444.html) | Group-average items cannot use Inventory Adjustment Worksheets (also recorded in D-07; prior reference pass). |

**Citation corrections for PHASE4-PLAN / FS-04:**
1. The plan's P4-5 row cites `Inventory Adjustments` as `section_N2259748.html`; the live page is
   **`section_N2259648.html`** (the URL used in FS-04 and this audit).
2. The plan's P4-5 row cites "Inventory Worksheet" as `section_N2354418.html`; that page is the
   **Physical Inventory Worksheet report**. The Adjust Inventory Worksheet transaction form used for the
   absolute/inactive/1,000-line/lot-serial rules is **`section_161981128590.html`** ("Creating an
   Inventory Worksheet"). Cite both with those labels.

## 3. Usage audit (what actually exists and is exercised)

### 3.1 API / permissions / seed / jobs

| Surface | InventoryWorksheet (T-08) | Inventory Count (T-20/T-23) |
|---|---|---|
| Runtime OpenAPI paths / operations | **6 / 9**: `/inventory-worksheets` GET/POST/PATCH; `/{id}` GET/PATCH; `/{id}/post`, `/reverse`, `/submit`, `/void` (plus PATCH/bulk PATCH at router `:759-776`) | **36 / 42** incl. aliases + WMS: `count-plans` 11/14 (canonical 6/8); `inventory-counts` 23/26 (canonical 12/14); `items/{item_id}/next-count` 1/1; `warehouses/{id}/cycle-count-requests` 1/1 (WMS `request_cycle_count` → `CountsPort.create_count`, `wms/service.py:954-974`). **16 paths / 18 ops are `{id}`/`{plan_id}` alias duplicates**; canonical = 20 paths / 24 ops. |
| RBAC scopes (`design/permissions.json`) | 3: `inventory.worksheet.create/post/approve`. **`approve` has no route/handler** — only permission catalogue + SoD pair + FS-00 mapping (`FS-00.md:440`) | 7: `inventory.count.read/create/capture/approve/post/recount/plan.manage`; all seven used by counts routes (`counts/router.py:40-71`). |
| Seeded transaction types | `T-08` movement `WORKSHEET`, "Absolute inventory worksheet", `inventory.adjusted` | `T-20` movement `COUNT_VARIANCE`, "Approved count variance"; `T-23` movement `CONSIGNED_ADJUST`, "Consigned adjustment/count" |
| Feature flag / settings | none specific; no seeded `inventory.worksheet.require_approval` or `snapshot_tolerance` | `inventory.counts.enabled` seeded (writes gated; reads audit-safe); `counts.post_on_approve` defaults **true**; tolerance/auto-approve settings default off (`counts/service.py:100-160`) |
| Seeded jobs | **none** | 3: `counts.generate_cycle_counts`, `counts.snapshot.refresh`, `counts.stale.cleanup` (handler/command/sweep implemented) |
| Sample seed documents | none (only reference data: txn types/flags/settings) | none |
| Tests (behaviour) | 2 existing: `test_group_average_item_cannot_post_inventory_worksheet` (facade-level T-08 rejection), `test_patch_worksheets_item_and_collection` (PATCH/bulk PATCH only — no posting). Contract/migration/invariant tests cover surface/schema only. **No worksheet create→post integration test existed before this audit.** | 64 existing: integration `test_counts_api.py` 12, `test_counts_phase3.py` 19, `test_count_approvals.py` 8, `test_counts_route_surface.py` 3; unit 22 (approval mode 4, create cycle 3, engine 7, phase3 units 8). Plus phase-3 gates/C-13 etc. |
| Module / cross-module usage | `inventory_ledger` documents + router/schemas; `costing` group-average guard; `composition/tenant_configuration.py:25` (currency-change blocker lists `inventory_worksheet_line`). No other module posts or reads worksheet. | Own module (`app/modules/counts`, 6 tables: `count_plan`, `count_plan_filter`, `inventory_count`, `inventory_count_line`, `inventory_count_snapshot`, `inventory_count_recount`), `app/contracts/counts`, approvals, jobs, WMS cycle-count request, reporting, phase-3 gates. |

### 3.2 Code paths (as-built)
- **Worksheet** (`inventory_ledger.inventory_worksheet` + `_line`): create/list/get/submit/post/reverse/void
  routes (`inventory_ledger/router.py:305-348`), plus PATCH/bulk PATCH (`:759-776`). `create_worksheet`
  hardcodes `'ABSOLUTE'`, inserts `DRAFT`, snapshots only aggregate OWNED on-hand, stores
  `variance_qty = new_qty − system_qty` in application code (`documents.py:1212-1247`). `post_worksheet`
  re-reads live aggregate system qty, computes variance, builds `WORKSHEET` movements with
  `ownership: "OWNED"` hardcoded, posts `T-08`/`INVENTORY_WORKSHEET`, and sets `POSTED`
  (`documents.py:1259-1312`). Generic `submit_document` only does DRAFT→PENDING_APPROVAL
  (`:1095-1104`); no approve route; `void_document` rejects posted docs (`:1174-1188`);
  `reverse_document` reverses the posted txn (`:1190-1210`). 0040 posted-immutability trigger guards
  `inventory_worksheet` after posting (`guard_posted_document`).
- **Counts**: `CountsService` (`counts/service.py`) implements plans/generation, create manual/calculated/
  cycle, Start snapshot (with `snapshot_uom`/`qty_class=ON_HAND`), line capture/blind shaping, recount,
  submit/approve/reject/recalc, `post_variance` (`:873-969`) splitting OWNED→one T-20 and CONSIGNED→T-23
  in one savepoint, zero-variance → POSTED with NULL txn, approval `_assert_positive_result`
  (`:784-855`), and serial qty guard/group-average prohibition (`counts/engine.py:419-469`).
  `counts/inventory_count` has one `posted_transaction_id` (partial unique; primary T-20 if present else
  T-23) and D-09 `document_link` edges to both txns.
- **Imports**: adjustment-based (T-07), not worksheet. No module invokes worksheet posting besides its
  own router/facade; the facade still exposes `post_worksheet` (T-08) for callers/contract tests.

## 4. Semantics: NetSuite vs repo behaviour

| Aspect | NetSuite | Repo as-built (0042) |
|---|---|---|
| Worksheet qty meaning | **Absolute** (`new_qty` resets stock to value on worksheet date; exclusive of previous count) | **Absolute target**: `new_qty`; posting posts Δ = `new_qty − live system qty` as T-08. Verified: receipt 10 → worksheet `new_qty=15` → on-hand 15, T-08 `WORKSHEET` +5. |
| Worksheet system snapshot | Uses balance at worksheet date / Order in Day options | `system_qty` captured at create; **P4-5a residual (§13.1):** post re-reads live on-hand under the header lock and rejects when `|live − stored system_qty|` exceeds the tolerance with `409 WORKSHEET_SNAPSHOT_DRIFT`; no T-08 is written and the document state is unchanged. Tolerance comes from optional tenant setting `inventory.worksheet.snapshot_tolerance`/`worksheet.snapshot_tolerance` (FS-04 default `0.000000000001`; unseeded; invalid/negative falls back to default). Accepted within-tolerance drift aligns stored `system_qty`/`variance_qty` to the posted basis. POSTED+transaction replays before the drift check. A stale DRAFT refreshes via PATCH lines; no `/refresh` route (void/recreate otherwise). |
| Worksheet zero variance | Not a count; no "no variance" gate described | Posting raises `422 VALIDATION_FAILED` "worksheet has no variance to post". |
| Worksheet lot/serial | Prohibited; use Inventory Adjustment only | **P4-5a fixed:** create/PATCH/post and every non-reversal ledger T-08 reject lot/serial lines and lot/serial-numbered item types (`422 PROHIBITED_WORKSHEET_ITEM`; §10). Pre-hardening, API accepted `lot_id`/`serial_id` and a lot line with `new_qty=7` against 5 posted **+7 → 12** (historical audit evidence §6). |
| Worksheet consigned | Prohibited (vendor-consigned items cannot be added to Inventory Worksheet) | **P4-5a fixed:** explicit `CONSIGNED`/non-`OWNED` ownership is rejected at create/PATCH/post (`422 PROHIBITED_WORKSHEET_ITEM`), and a direct-SQL `CONSIGNED` row is re-validated at post so it cannot be misposted; post writes `OWNED` only. `ownership` is accepted on input for validation only (hidden from OpenAPI) and still omitted from `WorksheetLineOut` (§11.7). |
| Worksheet group-average | Prohibited | **Unchanged in P4-5a:** guard exists **only at posting** for `movement_type=WORKSHEET` in costing (`inventory_ledger/costing.py` → `assert_group_worksheet_allowed`); create succeeds first; post raises `409 COSTING_ERROR`; no DB trigger. Existing test passes. |
| Worksheet inactive / 1,000 lines / LIFO-FIFO averaging | Inactive excluded; ≤1,000 lines; LIFO/FIFO cost averaged | **P4-5a:** inactive items are rejected (create/PATCH/post + ledger T-08; `reason=INACTIVE_ITEM`) and >1,000 lines are rejected (`422 WORKSHEET_LINE_LIMIT_EXCEEDED`; 1,000 accepted; create/PATCH/post + ledger). **Post-closure (2026-12-28, review 20):** LIFO/FIFO averaging is **implemented** (NetSuite parity; §13.3, [fs05-postclosure-fixes.md](fs05-postclosure-fixes.md)): T-08 `WORKSHEET` on a FIFO/LIFO cost object computes `avg = q12(value_base/qty_on_hand)` (fallbacks when on-hand ≤ 0: `avg_cost`, `last_purchase_price`, caller `unit_cost`, 0 with `estimated=true`), values the absolute target at `avg`, fully consumes and exhausts all open layers (history lost), creates one new layer at `avg` when target > 0, and posts one aggregate OUT (target < current) or IN (target > current) cost entry with `layer_id=NULL`; T-07/T-20/T-23/transfers keep normal layer costing. The FS-05 multi-layer outbound uniqueness fix and review 19 M1 zero-drift fix remain in place. |
| Worksheet approval / lifecycle | Not a count; document form saved directly (can be approval-configured) | **P4-5a:** create emits only `ABSOLUTE`; PATCH/post reject other values (`422 INVALID_WORKSHEET_TYPE`). Post status guard added: allowed from DRAFT/PENDING_APPROVAL/APPROVED (single-step DRAFT post preserved); VOID/REVERSED rejected `409 INVALID_STATE_TRANSITION`; POSTED+transaction replays; a reversed worksheet cannot be re-posted. **P4-5a residual decision (§13.2): single-step post retained**; `submit` is informational (PENDING_APPROVAL does not gate post); **no `/approve` endpoint / `require_approval` flow**; `inventory.worksheet.approve` scope + SoD pair remain unused/orphaned and are recorded as residual. |
| Count meaning | Physical count vs **snapshot**; approved count generates variance adjustments (up to one positive, one negative) | Start snapshots ON_HAND positions (bins/lot/serial/status/ownership; IN_TRANSIT excluded); capture counted qty; variance = counted − snapshot; one signed **T-20** `COUNT_VARIANCE` for owned non-zero lines; zero-variance count → `POSTED` with NULL txn; approval guards zero/negative result; reject/recalc/recount supported; D-15 override: CONSIGNED positions included and post **T-23** (never T-20), mixed counts post T-20 + T-23 in one savepoint. |
| Count lot/serial | Supported (Advanced Bin/Numbered Inventory Management); Count Detail per lot/serial/status | Count positions include lot/serial granularity; serial line `counted_qty ∈ {0,1}`; snapshot carries `uom_id`/`qty_class=ON_HAND`. |
| Count consigned | Supported via consigned inventory status; may generate adjustment | D-15: CONSIGNED positions in scope, separate from OWNED; post via T-23 consigned adjustment path. NetSuite status-based distinction maps to repo ownership dimension + status (documented repo extension). |
| Count group-average | Group-average items cannot use worksheets; repo extends to counts | Posting guard rejects group-average items for both T-20 and T-23 (`409 PROHIBITED_COUNT_TYPE`, `reason=GROUP_AVERAGE_WORKSHEET_PROHIBITED`); **P4-5a residual:** real-Postgres tests added for owned approve auto-post, explicit `/post`, and consigned T-23 (§13.6). |

## 5. Gaps / limitations (exact; no silent fixes)

### 5.1 Worksheet hardening gaps (P4-5a decision required)

**P4-5a status (2026-12-28):** the bullets below are the pre-hardening audit evidence; see §10-§11 for
the implemented guards and exact remaining decisions.

| Gap (below) | P4-5a status |
|---|---|
| 1 Numbered prohibition | **FIXED** at create/PATCH/post + ledger T-08 (§10) |
| 2 Consigned exclusion implicit | **FIXED** — CONSIGNED/non-OWNED rejected at create/PATCH/post + ledger; direct-SQL row re-validated at post (§10) |
| 3 Snapshot drift guard | **FIXED (§13.1)** — `409 WORKSHEET_SNAPSHOT_DRIFT` on drift > tolerance; replay-safe; DRAFT refreshes via PATCH |
| 4 Approval / SoD | **DECIDED (§13.2)** — single-step post retained; no approve route/require-approval; unused `inventory.worksheet.approve` scope + SoD pair recorded residual |
| 5 Schema/doc drift | **PARTIAL / DECIDED** — `worksheet_type` validated; no DB CHECK/trigger (deliberate deferral §13.4); `variance_qty` still app-computed; DTO descriptions/catalogue updated (§13.5), `WorksheetLineOut` still omits ownership/uom_id |
| 6 Unenforced NetSuite restrictions | **Inactive + 1,000-line cap FIXED**; LIFO/FIFO worksheet averaging **IMPLEMENTED 2026-12-28** (NetSuite parity; §13.3, [fs05-postclosure-fixes.md](fs05-postclosure-fixes.md)); FS-05 multi-layer cost-entry limitation **FIXED 2026-12-28** (§13.3, [fs05-multilayer-fix.md](fs05-multilayer-fix.md)) |
| 7 Catalogue M-15 wording | **FIXED (§13.5)** — `ENTITY-CATALOGUE.md` updated: ownership/uom_id columns exist (0035), DTO omission documented; FS-04/DATA-MODEL wording still lead-owned |

1. **Numbered prohibition missing (High if worksheet kept):** NetSuite and FS-04/DATA-MODEL say lot/serial
   use incremental adjustments only; as-built allows and mis-posts lot/serial worksheets (aggregate-only
   snapshot; delta posted onto lot balance → not absolute). No trigger/check; no item tracking flag in
   item master to key a guard on; could be enforced on line `lot_id`/`serial_id` + item type if policy
   decided.
2. **Consigned exclusion only implicit (Medium):** no `ownership`/`uom_id` in `WorksheetLineIn`/`Out`
   (`app/api/schemas/inventory.py:390-477`), writer omits both columns, post hardcodes OWNED and ignores
   line ownership. No `409/422` explicit guard; DB CK allows `CONSIGNED` on the line. `uom_id` exists
   (0035) but is never populated or returned; quantity reads lack UoM (INV-13).
3. **Snapshot drift guard absent (Medium):** FS-04 §5.14 (`feature-sets/FS-04.md:607-611`: engine
   recomputes, rejects drift > `inventory.worksheet.snapshot_tolerance` with `409 WORKSHEET_SNAPSHOT_DRIFT`)
   and FS-04 table rows (`:157-158`, `:205`) are **not implemented**; no tolerance setting exists.
   Actual behaviour: silent re-base at post; stored `system_qty`/`variance_qty` remain stale.
4. **Approval/SoD:** no approve route; `inventory.worksheet.approve` permission and SoD pair
   (`permissions.json:3303-3304`) are orphaned; `post` has no status guard; `inventory.worksheet.require_approval`
   not implemented/seeded. FS-04 claims DRAFT→PENDING_APPROVAL→APPROVED→POSTED; actual is create DRAFT →
   optional submit → direct post.
5. **Schema/doc drift:** `inventory_worksheet_line.variance_qty` is a plain stored column
   (`is_generated=NEVER` in installed catalog; `tables.py:764-800`) computed in app code, not
   `GENERATED STORED` as FS-04 `:158` claims. No DB trigger/CHECK for numbered/consigned/inactive/
   group-average/1,000-line prohibitions — only status CK, `new_qty >= 0`, ownership CK. `worksheet_type`
   has no CHECK; PATCH can set arbitrary values; post ignores it.
6. **Unenforced NetSuite restrictions (historical audit finding):** inactive-item exclusion, 1,000-line limit, LIFO/FIFO averaging
   on worksheet — originally not implemented. **Current:** inactive + 1,000-line fixed in P4-5a; LIFO/FIFO
   worksheet averaging implemented post-closure 2026-12-28 (NetSuite parity; §13.3); FS-05 multi-layer fix in place.
7. **Catalogue drift:** `ENTITY-CATALOGUE.md:638-639,649` says worksheet line has "no ownership column"
   and "no uom_id column" (M-15); migration 0035 added both columns (`ck_ws_line_ownership` installed,
   `uom_id` FK installed), but API/writer neither expose nor populate them. Update catalogue wording.

### 5.2 Count gaps / notes
1. Group-average count prohibition is implemented in engine (`assert_postable_lines` /
   `assert_postable_consigned_lines`) but has **no integration/unit test** covering the count path
   (worksheet facade test exists). Recommend adding one in P4-5a.
2. **Duplicate alias routes:** `count-plans/{id}` vs `/{plan_id}`, `inventory-counts/{id}` vs
   `/{count_id}` duplicate 16 paths / 18 operations; alias paths inflate OpenAPI/runtime counts. Not a
   semantic blocker; API hygiene item (same alias pattern exists elsewhere; record for later cleanup, do
   not break aliases now).
3. Consigned count T-23 is linked from count (`document_link` / header primary txn selection) and uses
   the count's variance account; no separate consignment domain artifact/finance intent for count T-23
   (pre-existing D-15/review-11 note). Counts have no sample seed documents.
4. Draft/post lifecycle: post is auto on approve by default (`counts.post_on_approve=true`); explicit
   `/post` remains a retry/standalone path; zero-variance POSTED with NULL txn is deliberate D-05.
5. Counts are snapshot-variance based (not absolute stored target); the "absolute" effect comes from
   `counted_qty` vs snapshot and the one T-20 signed delta; NetSuite may create up to two adjustments
   (positive and negative) — repo deliberately simplifies to one signed T-20 (+ separate T-23 for
   consigned) per D-05/D-15; label as extension.

## 6. Evidence (disposable PostgreSQL 17.12; head 0042)

**Pre-hardening audit evidence (historical):** the results below were recorded at head 0042 **before**
the P4-5a guards. The lot probe is kept as the bug record; after P4-5a the test asserts rejection (§10).
Counts/oracle/baseline remain unchanged (no migration).

Fresh DB `inventory_test` (alembic upgrade head), new audit test module
`app/tests/integration/phase4/test_phase4_worksheet_count_policy.py`:
**6 passed**; combined run with existing counts + worksheet route suites:
`app/tests/integration/counts` + `test_residual_contract_routes.py` + new audit tests → **58 passed**.
The audit test pins (all on real HTTP/service paths with real ledger postings):

| Probe | Result (pinned in test) |
|---|---|
| Receipt 10 → worksheet create `new_qty=15` | 201; `worksheet_type=ABSOLUTE`; stored `system_qty=10`, `new_qty=15`, `variance_qty=5`; post 200; on-hand **15**; one T-08 `INVENTORY_WORKSHEET` `WORKSHEET` line qty +5, ownership OWNED |
| Worksheet created at system 10 (`new_qty=15`); receipt +3 (live 13); post | post 200; on-hand **15** (absolute target still holds); T-08 qty **+2** (re-based on live 13); stored line `system_qty` still 10, `variance_qty` still 5 → **no drift rejection, stale snapshot** |
| Receipt 10; worksheet `new_qty=10`; post | **422 `VALIDATION_FAILED`** "worksheet has no variance to post"; no T-08 txn; on-hand unchanged 10 |
| Receipt 10; Manual count (items+locations), Start, capture counted 7, submit, approve | snapshot line qty 10, ownership OWNED; submit → PENDING_REVIEW; approve auto-posts → **POSTED**, one **T-20** `INVENTORY_COUNT` `COUNT_VARIANCE` qty **−3**, on-hand **7** |
| Receipt 10; count counted 10 → submit → approve | POSTED with **NULL** `posted_transaction_id`; zero T-20 txns; on-hand 10 (D-05 zero-variance exception) |
| Receipt 5 with lot detail; worksheet line with `lot_id`, `new_qty=7`; post | **Pre-P4-5a:** create 201; line `system_qty=0`, `variance_qty=7` (aggregate-only snapshot); post 200; lot on-hand **12** (5+7), T-08 `WORKSHEET` lot qty +7 → not absolute. **P4-5a:** create and post now reject `422 PROHIBITED_WORKSHEET_ITEM` (`LOT_SERIAL_LINE`); lot on-hand stays 5, no worksheet/T-08 (§10). |

Catalog facts (installed DB):
- `inventory_worksheet`: 15 columns; constraints = PK, tenant FK, `uq_inventory_worksheet_number`,
  `uq_inventory_worksheet_tenant_id_id`, `ck_inventory_worksheet_ck_ws_status` only; `worksheet_type`
  default `'ABSOLUTE'`, **no CHECK**.
- `inventory_worksheet_line`: 20 columns including `uom_id` (nullable) and `ownership` (NOT NULL default
  `'OWNED'`); `variance_qty` `is_generated=NEVER` (plain column); constraints `ck_ws_new_qty`,
  `ck_inventory_worksheet_line_ck_ws_line_ownership`, unique `(tenant, header, line_number)` + FKs
  (item/location/status/bin/lot/serial/uom/reason); triggers only touch + posted guard on the header.
  **No numbered/consigned/inactive/group-average trigger/CHECK.**
- Counts tables: `inventory_count_line.variance_qty` is `GENERATED (counted_qty − snapshot_qty)` stored;
  `inventory_count_snapshot.snapshot_qty`, `uom_id`, `qty_class` (`ck_snapshot_qty_class = 'ON_HAND'`),
  `ownership`; serial qty check `serial_id IS NULL OR counted_qty IS NULL OR counted_qty <= 1`.
- Usage counts: runtime OpenAPI 985 paths / 1,263 ops; worksheet 6/9; counts core 35/41 (canonical
  19/23) + WMS cycle-count 1/1 = 36/42 (canonical 20/24); permissions 3 vs 7; seeded jobs 0 vs 3;
  existing behaviour tests 2 vs 64.

## 7. Residual & future decision (P4-5a)

**Status after P4-5a (2026-12-28):** the high-severity worksheet guards in item 1 are implemented and the
citation fixes in item 3 are recorded (§10-§11); the remaining decisions/residual are enumerated in
§11. The original recommendation is retained as the P4-5 audit record.

**No unify/retire now; no API break; no runtime edits in P4-5.** Recommended follow-up P4-5a (signed
decision needed):
1. **Decide worksheet guard policy:**
   - Enforce T-08 prohibitions (lot/serial lines, consigned ownership, inactive items, 1,000-line cap,
     group-average at create) with explicit errors/triggers, **or** document them as deliberate
     relaxations with a deferred owner/deadline. Numbered lot/serial is the highest-risk gap because the
     current path silently mis-posts absolute targets.
   - Decide snapshot-drift policy: implement `409 WORKSHEET_SNAPSHOT_DRIFT` + tolerance setting (and
     refresh/return to APPROVED), or adopt/record silent re-base and update FS-04/DATA-MODEL/API docs.
   - Decide worksheet approval flow: implement `/approve` + SoD/require-approval setting and status guard
     on post, or explicitly document single-step posting and remove/retire the unused
     `inventory.worksheet.approve` scope/SoD mapping in a deprecation window (do not break permissions
     silently).
   - Reconcile schema/docs: `variance_qty` generated vs app-computed; ownership/uom columns vs DTOs;
     `worksheet_type` validation/use; catalogue M-15 wording (columns now exist).
2. **Counts follow-up:** add group-average count posting test (engine guard currently untested on the
   count path); record count T-23 consignment-domain/finance-intent gap; alias-route cleanup as separate
   API hygiene (deprecation window; do not break).
3. **Citation/doc fixes:** update plan P4-5 links (`N2259748` → `N2259648`; `N2354418` = Physical
   Inventory Worksheet report vs `161981128590` = Creating an Inventory Worksheet); note these are
   distinct pages.
4. **Seed/demo:** neither path has sample documents; if UAT wants worksheet/count demonstration data,
   add fixtures without changing policy.

## 8. Recommended PHASE4-PLAN / PHASE4-STATUS update (lead-owned)

**Status:** applied as the P4-5/P4-5a addendum in [PHASE4-STATUS.md](PHASE4-STATUS.md) and the
corrected P4-5 row in [PHASE4-PLAN.md](PHASE4-PLAN.md); P4-4/partition records were not changed.

- **Plan P4-5 row status:** `Decision recorded in worksheet-count-audit.md: keep both InventoryWorksheet
  (T-08 absolute) and Inventory Count (T-20/T-23 snapshot variance); no unify/retire; usage audit
  confirms both are live and used. Residual P4-5a: worksheet guard hardening (numbered/consigned/
  inactive/1,000-line/snapshot drift/approval), doc/citation fixes, count group-average test.`
- **Status:** add P4-5 delivered note: decision + usage evidence + 6 new audit integration tests
  (`app/tests/integration/phase4/test_phase4_worksheet_count_policy.py`); record exact gaps in §5 and
  P4-5a residual; no runtime/API changes.
- **Plan citation hygiene:** correct NetSuite URLs in P4-5 row (see §2).
- **Phase 4 completion:** P4-4/P4-5 audits are now recorded; Phase 4 still has P4-3b reporting/provenance
  follow-ups + these residual P4-4a/P4-5a items; do not claim Phase 4 complete solely from these audits.

## 9. Files / hygiene

- Added audit doc: `inventory-data-model/phase4/worksheet-count-audit.md`.
- Added test: `app/tests/integration/phase4/test_phase4_worksheet_count_policy.py` (6 tests).
- No runtime, migration, contract, design or schema files changed by this audit.
- Disposable container `p4-audit-pg` removed; `inv-s0-gate` and other agents' containers untouched; no
  production DB; no commit/push.

## 10. P4-5a hardening — implemented (2026-12-28; head stays `0042`, no migration)

**Decision:** implement the high-severity worksheet guards as **service/API + ledger T-08 validation**
(no schema/migration, no API break, no new route). The same guards apply at create, pre-post PATCH
(including bulk PATCH), post, and every **non-reversal** T-08 ledger posting, so raw-SQL rows and the
generic posting route cannot bypass the document checks. Existing owned, non-numbered absolute
worksheet flow and the group-average posting guard are unchanged. NetSuite pages re-fetched
2026-12-28 (reference only):

* [Inventory Adjustments](https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/section_N2259648.html) — "For serialized or lot-numbered items, you can use the Inventory Adjustment form only."
* [Creating an Inventory Worksheet](https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/section_161981128590.html) — "You can't use them for lot-numbered, serialized, or inactive items." Up to 1,000 line items.
* [Consigned Inventory Management](https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/article_94502112.html) — vendor-consigned items cannot be added to an Inventory Worksheet.

### 10.1 Guards and error codes

| Case | Enforcement point(s) | Result | `details` (first entry) |
|---|---|---|---|
| Line supplies `lot_id` and/or `serial_id` | create, PATCH lines, post, ledger T-08 (line + detail rows) | `422 PROHIBITED_WORKSHEET_ITEM` | `reason=LOT_SERIAL_LINE`, `field`, `value`, `line_number`, `item_id`, `source` |
| Item type is numbered (`item_type_definition.requires_numbering`, e.g. `LOT_NUMBERED`/`SERIALIZED`) even without lot/serial on the line | create, PATCH lines, post, ledger T-08 | `422 PROHIBITED_WORKSHEET_ITEM` | `reason=NUMBERED_ITEM_TYPE`, `item_type_code`, `item_number`, `line_number`, `item_id` |
| Explicit `CONSIGNED` ownership | create, PATCH lines, post, ledger T-08 | `422 PROHIBITED_WORKSHEET_ITEM` | `reason=CONSIGNED_OWNERSHIP`, `ownership=CONSIGNED`, `line_number` |
| Other non-`OWNED` ownership (e.g. `IN_TRANSIT`, blank) | create, PATCH lines, post, ledger T-08 | `422 PROHIBITED_WORKSHEET_ITEM` | `reason=NON_OWNED_OWNERSHIP`, `ownership` |
| Item is inactive (`item.is_active=false`) | create, PATCH lines, post, ledger T-08 | `422 PROHIBITED_WORKSHEET_ITEM` | `reason=INACTIVE_ITEM`, `item_number`, `line_number` |
| `worksheet_type` not `ABSOLUTE` | create (default/validation), PATCH header, post header | `422 INVALID_WORKSHEET_TYPE` | `field=worksheet_type`, `value`, `allowed=["ABSOLUTE"]` |
| More than 1,000 lines | create, PATCH lines, post, ledger T-08 | `422 WORKSHEET_LINE_LIMIT_EXCEEDED` | `lines`, `max_lines=1000` |
| Post from `VOID` / `REVERSED` / other non-pre-post state | post | `409 INVALID_STATE_TRANSITION` | existing shared code; `POSTED` + transaction still replays; a reversed worksheet cannot be re-posted |

Implementation notes:

- `app/modules/inventory_ledger/worksheet_rules.py` (new) centralises `normalise_worksheet_type`,
  `assert_worksheet_line_limit`, `line_payload_violation` and
  `assert_worksheet_line_allowed` / `assert_worksheet_movements_allowed`.
- `app/modules/inventory_ledger/errors.py` adds `ProhibitedWorksheetItem` (`PROHIBITED_WORKSHEET_ITEM`),
  `InvalidWorksheetType` (`INVALID_WORKSHEET_TYPE`) and `WorksheetLineLimitExceeded`
  (`WORKSHEET_LINE_LIMIT_EXCEEDED`), all `http_status=422` (additive error codes; FS-04's named token
  `PROHIBITED_WORKSHEET_ITEM` is now the stable code — see §11.8).
- `LedgerDocuments.create_worksheet` validates type + lines **before** inserting the header/lines;
  rows are inserted with explicit `ownership='OWNED'`, `lot_id=NULL`, `serial_id=NULL`.
  `_validated_worksheet_lines` runs before the PATCH `DELETE`, so a rejected PATCH leaves the original
  lines intact even on a caller-managed transaction; bulk PATCH uses the same `update_document` path.
- `LedgerDocuments.post_worksheet` re-reads the header/lines from the DB and re-validates type, line
  cap, ownership, lot/serial, item numbering and active flag before building any movements; only
  `POSTED` with a posted transaction replays (status guard applies to `VOID`/`REVERSED`).
- `LedgerService.post` calls `assert_worksheet_movements_allowed` for every `posting_type='T-08'`
  without `reversal_of_transaction_id`; reversals of existing T-08 rows remain allowed (repair path).
  This covers `PostingPort.post_worksheet` and `POST /api/v1/inventory-transactions`.
- `WorksheetLineIn.ownership` and `WorksheetCreate.worksheet_type` are accepted for validation but
  declared `SkipJsonSchema`, so the v1 request/response contract and runtime OpenAPI are **unchanged**
  (`tools/export_runtime_openapi.py --check` passes; contracts 159 passed). Omitted/null ownership
  means `OWNED`; omitted/null create type defaults to `ABSOLUTE`.
- No schema change: no CHECK/trigger added, head stays `0042_source_document_registry` (42 revisions).
  Direct-SQL invalid DRAFT rows can still be inserted, but post/ledger re-validation refuses them
  (`422`), so they cannot be silently misposted (§11.6).

### 10.2 Test evidence (disposable PostgreSQL 17.12; `postgres:17-alpine` container `inv-p4-harden-pg`, `127.0.0.1:55490`)

Fresh `alembic upgrade head` → `0042_source_document_registry`.

| Command | Result |
|---|---|
| `pytest app/tests/integration/phase4/test_phase4_worksheet_count_policy.py -o addopts='' -q` | **18 passed** (5 unchanged audit tests + 13 P4-5a tests; the pre-hardening lot-mispost assertion was replaced by rejection) |
| `pytest app/tests/integration/counts app/tests/integration/inventory_ledger app/tests/integration/costing/test_group_average.py app/tests/integration/phase4/test_phase4_worksheet_count_policy.py -o addopts='' -q` | **153 passed** (65.6s) |
| `pytest app/tests/unit/inventory_ledger app/tests/unit/costing app/tests/unit/tools/test_phase3_checks.py -o addopts='' -q` | **59 passed** (includes 3 new pure `test_worksheet_rules.py` tests) |
| `pytest app/tests/contracts -o addopts='' -q` | **159 passed**; `python3 tools/export_runtime_openapi.py --check` → current |
| `pytest app/tests/migrations -o addopts='-q -n 4 --dist loadfile'` | **98 passed** (head/manifests unchanged) |
| `pytest app/tests/integration -o addopts='-q -n 4 --dist loadfile'` | **618 passed, 1 failed** — the only failure is an unrelated UTC/local date-boundary assertion in `costing/test_cost_versions.py` (`effective_from` 2026-12-28 UTC vs `date.today()` 2026-12-27 local); no worksheet/P4-5a path is involved |
| `python3 tools/phase2_oracle.py --dsn ... --check inventory-data-model/phase2/expected-head-catalog.json` | `ORACLE MATCH: 288 tables, 865 FKs, 828 unique/PK, 561 checks, 1260 indexes, 48 costing partitions, 3 default partitions` |
| `python3 -m app.migrations.chain_guard --manifest design/feature-sets.json --require-complete` | exit 0 (42 revisions, one linear head `0042`) |
| `python3 inventory-data-model/validate_model.py` | PASS — 52/52 checks |

Post-hardening probes pinned in `test_phase4_worksheet_count_policy.py` (real HTTP/service/ledger
paths):

| Probe | Result |
|---|---|
| Receipt 5 with lot detail → worksheet create with `lot_id`, `new_qty=7` | `422 PROHIBITED_WORKSHEET_ITEM` (`LOT_SERIAL_LINE`, `field=lot_id`); no worksheet/T-08; lot on-hand stays **5** (pre-hardening mispost was +7 → 12) |
| Worksheet create with `serial_id` | `422 PROHIBITED_WORKSHEET_ITEM` (`LOT_SERIAL_LINE`, `field=serial_id`); nothing persisted |
| `LOT_NUMBERED` / `SERIALIZED` item line without `lot_id`/`serial_id` | create `422` (`NUMBERED_ITEM_TYPE`, matching `item_type_code`); PATCH to numbered item `422`, original owned line preserved |
| Explicit `ownership: CONSIGNED` / `IN_TRANSIT` on create; PATCH lines with either; explicit `OWNED` | create `422` (`CONSIGNED_OWNERSHIP` / `NON_OWNED_OWNERSHIP`); `OWNED` create `201` stored `OWNED`; PATCH `422`, original line preserved; no worksheet/T-08 for rejected creates |
| Direct-SQL row `ownership='CONSIGNED'` (owned stock 10) → post | `422` (`CONSIGNED_OWNERSHIP`); no T-08; owned on-hand stays **10**; header remains `DRAFT` |
| `worksheet_type='INCREMENTAL'` on create/PATCH; direct-SQL header with it → post | `422 INVALID_WORKSHEET_TYPE` (`allowed=["ABSOLUTE"]`); PATCH leaves header + memo unchanged; post leaves no T-08 and on-hand 10; header `DRAFT` |
| Direct-SQL row with `lot_id`, `serial_id`, or numbered item type → post | `422` (`LOT_SERIAL_LINE` / `NUMBERED_ITEM_TYPE`), no T-08, header `DRAFT` |
| Inactive item at create; active at create then deactivated before post | `422 PROHIBITED_WORKSHEET_ITEM` (`INACTIVE_ITEM`); no T-08; on-hand unchanged |
| 1,001 lines at create/PATCH; 1,000 lines at create; direct-SQL 1,001-line draft → post | 1,001 rejected `422 WORKSHEET_LINE_LIMIT_EXCEEDED` (`lines=1001`, `max_lines=1000`); 1,000 created `201` (boundary); PATCH rejection preserves original line; raw post rejected, no T-08 |
| Owned receipt 10 → create `new_qty=12` → PATCH `new_qty=20` (`OWNED`) → post | PATCH `200` (`system_qty=10`, `variance=10`); post `200`; on-hand **20**; one T-08 `WORKSHEET` +10 `OWNED` |
| Owned worksheet post → reverse → post again | reverse `200` (T-08 reversal; on-hand back to 10); re-post `409 INVALID_STATE_TRANSITION`; T-08 count unchanged at 2 |
| Owned worksheet void → post | `409 INVALID_STATE_TRANSITION`; no T-08; on-hand unchanged |
| `PostingPort.post_worksheet` with lot line / lot detail / `CONSIGNED` / numbered item / inactive item | each raises `ProhibitedWorksheetItem` `422` with the matching reason; zero T-08; generic `POST /api/v1/inventory-transactions` T-08 `CONSIGNED` → `422 PROHIBITED_WORKSHEET_ITEM` |
| Group-average worksheet prohibition (existing `test_group_average_item_cannot_post_inventory_worksheet`) | **passes unchanged** — create still allowed; post raises `COSTING_ERROR` `409`; no T-08; zero-capability guard untouched |

## 11. P4-5a decisions and remaining residual

**P4-5a residual closure 2026-12-28:** all remaining items below are now implemented or explicitly
decided; §13 records the implementation, citations, tests and residual. No migration was added
(head `0042` at start; concurrent P4-4a `0043_partition_defaults` is owned by another workstream and
does not touch worksheet/count code).

1. **Snapshot-drift tolerance / `409 WORKSHEET_SNAPSHOT_DRIFT` — IMPLEMENTED (§13.1).** Post locks
   the header, re-reads live owned `ON_HAND` aggregate on-hand and raises `409 WORKSHEET_SNAPSHOT_DRIFT`
   when `|live − stored system_qty| > tolerance`; no T-08 is written and state is unchanged. Tolerance
   is read opportunistically from optional tenant setting
   `inventory.worksheet.snapshot_tolerance` / `worksheet.snapshot_tolerance` (FS-04 default
   `0.000000000001`, unseeded; invalid/negative falls back to default). `POSTED`+transaction replays
   before the drift check. Accepted within-tolerance drift aligns stored `system_qty`/`variance_qty`
   to the posted basis. Refresh a stale `DRAFT` via PATCH lines; else void/recreate. Residual: no
   `/refresh` route, FS-04's "returns to `APPROVED` for a refresh" wording is not matched literally.
2. **DRAFT-post / approval — single-step posting retained; status guard added (§13.2).** Create →
   `DRAFT`; optional `submit` → `PENDING_APPROVAL`; `post` is allowed from
   `DRAFT`/`PENDING_APPROVAL`/`APPROVED` under the unchanged `inventory.worksheet.post` scope; no
   `/approve` route and no `inventory.worksheet.require_approval` setting;
   `inventory.worksheet.approve` scope + SoD mapping remain orphaned. `VOID`/`REVERSED`/other states
   are rejected `409`; `POSTED` + transaction replays; re-post after reverse is rejected. **Residual:**
   implement approvals/SoD (route/scope/contract change) or retire the unused scope + SoD pair in a
   deprecation window, and align FS-04 lifecycle wording.
3. **Inactive items — implemented.** Rejected at create/PATCH/post and ledger T-08
   (`PROHIBITED_WORKSHEET_ITEM`, `reason=INACTIVE_ITEM`); post re-checks so deactivation after draft
   creation is caught.
4. **1,000-line cap — implemented.** Enforced at create/PATCH/post and ledger T-08
   (`WORKSHEET_LINE_LIMIT_EXCEEDED`); 1,000 lines is accepted. Note NetSuite words this as "up to 1,000"
   / "should not create ... more than 1000"; the repo enforces it hard.
5. **LIFO/FIFO cost averaging on worksheet — IMPLEMENTED post-closure 2026-12-28 (user-directed; §13.3).** Per NetSuite *Creating an Inventory Worksheet*, T-08 `WORKSHEET` on a FIFO/LIFO cost object averages current on-hand cost and loses costing history: all open layers are exhausted and one new layer at the average is created (target > 0); one aggregate IN/OUT cost entry carries the net qty/value delta. T-07 adjustments, T-20/T-23 counts and transfers keep normal layer costing. **Resolved:** FS-05 multi-layer outbound cost-entry uniqueness defect (fixed 2026-12-28, migration-free; §13.3, [fs05-multilayer-fix.md](fs05-multilayer-fix.md)) and review 19 M1 5e-12 transfer/reversal drift (fixed post-closure; [fs05-postclosure-fixes.md](fs05-postclosure-fixes.md)).
6. **DB CHECK/trigger — DECIDED: not added; no migration (§13.4).** Service guards plus post + ledger
   T-08 re-validation ensure a direct-SQL invalid DRAFT row cannot post (`422`, header left `DRAFT`/no
   T-08). Proposed future migration (after `0043`): `CHECK (worksheet_type='ABSOLUTE')` on the header,
   `CHECK (lot_id IS NULL AND serial_id IS NULL AND ownership='OWNED')` on lines, plus triggers for
   item numbering/inactive/1,000-line limits, preceded by a preflight scan of invalid rows.
7. **DTO / catalogue drift — catalogue FIXED; DTO descriptions added; column exposure still open
   (§13.5).** `ENTITY-CATALOGUE.md` now records that `ownership`/`uom_id` columns exist (0035),
   `ownership` is implicit `OWNED` and `uom_id` unpopulated/omitted, `worksheet_type=ABSOLUTE`,
   1,000-line cap, lot/serial/inactive/consigned exclusions, drift guard and single-step post.
   `WorksheetLineOut` still omits `ownership`/`uom_id`; `variance_qty` is still a plain app-computed
   column (not `GENERATED STORED`). Valid worksheet lines are always `OWNED`, so no wrong state is
   exposed. Residual: expose columns in a later additive DTO slice; decide whether to convert
   `variance_qty` to generated (migration).
8. **Doc/citation follow-up — audit/catalogue done; FS-04/design docs lead-owned.** This audit and
   `ENTITY-CATALOGUE.md` now describe the as-built codes/guards. Recommended lead wording is in
   §13.8: FS-04 §5.14/table/§11 still say "trigger", `422 POLICY_VIOLATION`, drift "returns to
   APPROVED for a refresh", approval flow/`require_approval=true`, and `variance_qty GENERATED`;
   `design/DATA-MODEL.md` and `inventory-data-model/INVENTORY-DATA-MODEL.md` still carry older
   research/design wording ("trigger", "worksheet restrictions ... only design text", LIFO/FIFO
   averaged, 1,000-line limit). Rebase those (lead-owned) to the as-built facts in §13.
9. **Counts follow-up — group-average tests ADDED (§13.6); other items unchanged.** Group-average
   count posting is now covered on real Postgres for owned T-20 approve auto-post, explicit `/post`,
   and consigned T-23. Count T-23 consignment/finance intent, count alias-route cleanup and P4-4a
   partition/volume remain separate residuals; P4-5a did not alter counts or partitions.
10. **Group-average worksheet guard — unchanged.** Still enforced only at posting via the costing
    adapter (`409 COSTING_ERROR`); create succeeds first; no DB trigger. P4-5a does not change it.

## 12. P4-5a files / hygiene

**P4-5a high-severity guards (earlier slice):**

- Changed runtime: `app/modules/inventory_ledger/worksheet_rules.py` (new),
  `app/modules/inventory_ledger/errors.py`, `app/modules/inventory_ledger/documents.py`,
  `app/modules/inventory_ledger/service.py`, `app/api/schemas/inventory.py` (hidden validation-only
  fields; OpenAPI unchanged at that point).
- Changed tests: `app/tests/integration/phase4/test_phase4_worksheet_count_policy.py`,
  `app/tests/unit/inventory_ledger/test_worksheet_rules.py`.
- Changed docs: this file, [PHASE4-STATUS.md](PHASE4-STATUS.md) addendum, [PHASE4-PLAN.md](PHASE4-PLAN.md)
  P4-5 row/citations. No migration/head change (`0042`), design/migration manifest or contract change;
  disposable container `inv-p4-harden-pg` removed.

**P4-5a remaining decisions (2026-12-28, migration-free; §13):**

- Changed runtime: `app/modules/inventory_ledger/errors.py` (`WorksheetSnapshotDrift`),
  `app/modules/inventory_ledger/worksheet_rules.py` (`DEFAULT_SNAPSHOT_TOLERANCE`,
  `parse_snapshot_tolerance`, `worksheet_snapshot_tolerance`), `app/modules/inventory_ledger/documents.py`
  (drift check + within-tolerance snapshot alignment), `app/api/schemas/inventory.py` and
  `app/api/schemas/counts.py` (Field descriptions only).
- Changed tests: new `app/tests/integration/phase4/test_phase4_worksheet_residual.py` (10 tests);
  `app/tests/integration/phase4/test_phase4_worksheet_count_policy.py` (stale-snapshot test updated
  to drift/rejection + PATCH refresh; 18 tests total); `app/tests/unit/inventory_ledger/test_worksheet_rules.py`
  (tolerance parsing test; 4 tests total).
- Changed doc/artifacts: this file; `inventory-data-model/build_model.py` (ENTITIES wording for
  `InventoryWorksheet`/`InventoryCount`/`InventoryCountLine`, the generated source of
  `ENTITY-CATALOGUE.md` and `inventory-data-model.json`), regenerated `ENTITY-CATALOGUE.md` (and
  `inventory-data-model.json`/ERD/coverage via `build_model.py`; `validate_model.py` PASS 52/52);
  `deployment/runtime.openapi.json` regenerated (988 paths / 1266 operations; only schema `description`
  text changed; no paths/operations/scopes/types changed).
- **Contract-visible text changes (lead regen required):** new `description` keys in
  `app/api/schemas/inventory.py` (`WorksheetLineOut.lot_id/serial_id/system_qty/new_qty/variance_qty`,
  `WorksheetOut.status/posted_transaction_id/worksheet_type/lines`, `WorksheetSummaryOut.worksheet_type`,
  `WorksheetLineIn.item_id/location_id/lot_id/serial_id/new_qty`, `WorksheetCreate.lines`,
  `WorksheetUpdate.worksheet_type/lines`) and `app/api/schemas/counts.py`
  (`CountLineOut.lot_id/serial_id/ownership/snapshot_qty/counted_qty/variance_qty`,
  `CountOut.count_type/status/posted_transaction_id`). `app/contracts/inventory_ledger/openapi.fragment.json`,
  `app/contracts/counts/openapi.fragment.json` and `contracts/openapi/openapi.json` were **not** edited
  by this task; lead should regen them (and the aggregate) before claiming contract==runtime schema
  text parity. **No route, scope, DTO shape/type, or error-code contract removal.**
- **No** migration/head change by this task (head moved to `0043_partition_defaults` by P4-4a during
  the work; no worksheet/count code there), no design/manifest/baseline/oracle/model-count change, no
  commit/push, no production DB, `inv-s0-gate` untouched; disposable container `inv-p4-ws2-pg` removed.

## 13. P4-5a remaining decisions — implementation, evidence and residual (2026-12-28)

### 13.1 Snapshot drift — `409 WORKSHEET_SNAPSHOT_DRIFT`

**Decision:** implement the FS-04 §5.14 drift guard at post (no schema/migration; additive error code).
NetSuite reference policy previously recorded in §2 (reference data only): the Inventory Adjustments
page describes worksheets as absolute/exclusive reset; the audit's FS-04 citation is the design
source for the drift rule. (NetSuite does not expose a repo-style numeric drift guard; this is a repo
contract hardening.)

**Behaviour:**

- `LedgerDocuments.post_worksheet` (after the `POSTED`+transaction replay check, status guard and
  line/type/item prohibitions) reads the optional tolerance and re-reads live owned aggregate on-hand
  for each line under the header `FOR UPDATE` lock. It raises `WorksheetSnapshotDrift` (`409
  WORKSHEET_SNAPSHOT_DRIFT`) when `abs(live − stored system_qty) > tolerance`; no T-08 transaction is
  written and the header state is unchanged (`DRAFT`/`PENDING_APPROVAL`/`APPROVED`).
- `details` (HTTP problem `details[0]`) = `{"tolerance": "0.000000000001", "lines": [{line_id,
  line_number, item_id, location_id, inventory_status_id, snapshot_qty, current_qty, drift}, ...]}`.
- Tolerance: optional `platform.tenant_setting` rows (`namespace='inventory'`, key
  `inventory.worksheet.snapshot_tolerance` or `worksheet.snapshot_tolerance`; FS-04 key first). Not
  seeded (a seed would be a migration); missing/invalid/non-finite/negative values fall back to
  `0.000000000001` so posting is never weakened. JSON number or string values are accepted.
- **Replay/idempotency:** the `POSTED` + `posted_transaction_id` replay branch runs before the drift
  check, so a retried post returns the original transaction even if stock moved afterwards. A
  rejected first post writes no ledger transaction, so the same idempotency key can be retried after
  refreshing the snapshot.
- **Refresh:** the header remains pre-post. A stale `DRAFT` refreshes by PATCHing its lines (line
  replacement recaptures `system_qty` from live on-hand); `PENDING_APPROVAL`/`APPROVED` rows have no
  line PATCH (only `DRAFT` line replacement is allowed) and must be voided and recreated. There is no
  `/refresh` route; adding one would change the route contract and was deliberately left out.
- **Within-tolerance drift:** if accepted, the post uses live on-hand as the movement basis and then
  aligns the stored line `system_qty`/`variance_qty` to that posted basis (so accepted postings do not
  leave stale display values). At the default `1e-12` a drift of at most `1e-12` is accepted; any
  visible movement (> `1e-12`) is rejected.
- The old test pinning silent re-base was replaced (not weakened) with
  `test_worksheet_post_rejects_snapshot_drift_and_patch_refreshes_snapshot`; new residual tests cover
  widened tolerance + alignment + replay, and negative tolerance fallback.

**Residual:** literal FS-04 wording "the document returns to `APPROVED` for a refresh" is not matched
(state is unchanged; no refresh route). If a refresh endpoint/state transition is wanted, add it with
contract regen and rework FS-04 §5.14 wording.

### 13.2 DRAFT-post / approval / SoD — decision

**Decision:** keep single-step posting; do **not** add an approval workflow in P4-5a. No route,
scope or DTO change.

- FS-04's endpoint table has no `/inventory-worksheets/{id}/approve` operation; adding one would add
  a mounted operation to runtime OpenAPI and the FS-04 contract fragment and require contract/
  feature-set regen (lead-owned), plus a new `inventory.worksheet.require_approval` setting/auth
  integration and an FS-00 approval definition. The repo has no seeded worksheet approval setting or
  definition; `submit` currently only moves `DRAFT → PENDING_APPROVAL`.
- Current contract: create/submit/PATCH use `inventory.worksheet.create`; post uses
  `inventory.worksheet.post`; reverse uses `inventory.transaction.reverse`; void uses
  `inventory.worksheet.post`; reads use `inventory.transaction.read`. `post` is allowed from
  `DRAFT`/`PENDING_APPROVAL`/`APPROVED`; `submit` is informational and does not gate `post`.
  `VOID`/`REVERSED` are rejected `409 INVALID_STATE_TRANSITION`; `POSTED`+transaction replays;
  re-post after reverse is rejected. A new test pins submit→post from `PENDING_APPROVAL`.
- `inventory.worksheet.approve` in `design/permissions.json` and its HARD SoD pair
  (post ↔ approve) are **orphaned** (no route/handler uses the scope). Because no approve action
  exists, the SoD pair cannot be violated in practice; the scope should not be read as an implemented
  approval workflow.

**Residual (owner: next worksheet/FS-00 slice):** either (a) add `/inventory-worksheets/{id}/approve`
with `inventory.worksheet.approve`, `require_approval` setting/FS-00 approval definition, SoD
enforcement, status transition and contract/feature-set regen, or (b) retire the unused scope + SoD
pair in a deprecation window and align FS-04 lifecycle wording. FS-04's claimed
`DRAFT→PENDING_APPROVAL→APPROVED→POSTED` for worksheets remains aspirational.

### 13.3 LIFO/FIFO averaging — audit and decision

**Audit of current costing support:** the costing engine supports `AVERAGE`, `FIFO`, `LIFO`,
`GROUP_AVERAGE`, `STANDARD`, `SPECIFIC`, `LOT` (`app/modules/costing/engine.py` `CostingMethod`).
FIFO/LIFO/SPECIFIC/LOT are layer methods (`LAYER_METHODS`): inbound creates layers, outbound consumes
layers (`open_layers`/`consume_layers`; FIFO oldest `(layer_date, layer_seq)`, LIFO newest). The
ledger adapter maps `WORKSHEET`, `COUNT_VARIANCE` and `CONSIGNED_ADJUST` to `ADJUST`
(`MOVEMENT_TYPE_MAP` in `inventory_ledger/costing.py`), so T-08 worksheets and T-20/T-23 counts use
the same normal costing path as adjustments. Only `GROUP_AVERAGE` has an extra worksheet prohibition
(`assert_group_worksheet_allowed`, `409 COSTING_ERROR` at post; no DB trigger).

**Decision (revised post-closure 2026-12-28, user-directed, review 20):** implement NetSuite-style
"LIFO/FIFO cost is averaged and costing history is lost" for **T-08 worksheets only**, per Oracle
NetSuite *Creating an Inventory Worksheet* (https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/section_161981128590.html).
T-08 on FIFO/LIFO averages current on-hand cost, consumes all open layers in full and creates one new
layer at the average, posting one aggregate cost entry; T-07/T-20/T-23/transfers and
AVERAGE/STANDARD/GROUP_AVERAGE are unchanged. Details/tests: [fs05-postclosure-fixes.md](fs05-postclosure-fixes.md).
*Historical P4-5a decision (superseded):* normal layer costing retained with no averaging.

**Evidence (post-closure averaging):** `test_fifo_lifo_worksheet_averages_cost_and_replaces_layers`
(renamed from the old single-layer test; FIFO/LIFO receipt 10 @ 4, target 5 → item 5 / value 20 /
avg 4; old layer EXHAUSTED, new layer 5 @ 4 = 20; OUT −5/−20) and
`test_fifo_lifo_multi_layer_worksheet_averaged_outbound_posts_one_aggregate_entry` (FIFO/LIFO
10 @ 4 + 10 @ 6, target 5 → item 5/25/avg 5; old layers EXHAUSTED 0/0; new layer 5 @ 5 = 25; OUT
−15/−75 unit 5; trail 10/40 + 10/60), plus target 0, target 25 positive rollover, empty-item fallback
and non-exact average tests in `test_phase4_worksheet_residual.py` (18 tests), and exact-carry /
averaged-reversal tests in `test_fs05_multilayer_outbound.py` (30 tests). *Historical P4-5a evidence:*
the retired `test_fifo_lifo_worksheet_posts_consume_layers_without_averaging` test verified layer-retention
without averaging; superseded by the post-closure decision. Counts use the same adapter path
(`COUNT_VARIANCE`/`CONSIGNED_ADJUST` → `ADJUST`) and remain non-averaged.

**Pre-existing FS-05 defect found while auditing (FIXED 2026-12-28; historical note retained):** a
FIFO/LIFO outbound movement that spans more than one open layer emitted one `OUT`
`cost_ledger_entry` per consumed layer, but `costing.cost_ledger_entry` has `uq_entry_line_run`
`(tenant_id, inventory_transaction_line_id, movement_type, cost_run_id, effective_date)` (NULLS NOT
DISTINCT); the second entry violated the unique key. Historically,
`test_fifo_lifo_multi_layer_worksheet_outbound_hits_cost_entry_uniqueness_limit` (FIFO and LIFO)
received 10 @ 4 + 10 @ 6 and posted worksheet target 5 → `409 COSTING_ERROR` (unique violation on
`cost_ledger_entry`), no T-08, stock unchanged (20), worksheet stayed `DRAFT`. This was pre-existing
and affected **any** FIFO/LIFO outbound spanning layers (T-08, T-20/T-23, T-07, etc.), not just
worksheets; P4-5a recorded it as residual rather than fixing it in its migration-free scope.

**Fix (2026-12-28; migration-free; head stays `0043`; costing workstream):** keep `uq_entry_line_run`
as INV-17 and emit **one aggregate outbound `OUT` entry** per ledger line per movement/run
(`qty_delta = -require`, `value_delta = -consumed_value`, `unit_cost = consumed_value / require`,
`estimated = true` if any portion is estimated, `layer_id` set only when exactly one CONSUME action
and no estimated portion). Per-layer detail lives in `cost_layer_consumption` (per-layer monotonic
`consumption_seq`, `cost_ledger_entry_id` linked to the aggregate OUT entry). The repository now
persists final `cost_layer` state from `ValueResult.new_layers` for touched CONSUME/REVALUE/CLOSE
layers (previously it wrote consumed action amounts as remaining values and ignored REVALUE
actions; `LANDED` layer revaluation was also missing). Full details, root cause and evidence:
[fs05-multilayer-fix.md](fs05-multilayer-fix.md).

**Replacement/additive evidence (post-closure averaging):** averaged T-08 tests (FIFO/LIFO 10@4+10@6
target 5 → item 5/25/avg 5; new layer 5@5=25; old layers EXHAUSTED; one OUT −15/−75 unit 5; trail
10/40+10/60 linked; target 0, target 25, empty fallback, reversal) in
`test_phase4_worksheet_residual.py` (18 tests), plus T-07/T-20/T-09 layer-retaining multi-layer,
reversal, consumption-seq, REVALUE+LANDED, estimated and exact-carry tests in
`app/tests/integration/costing/test_fs05_multilayer_outbound.py` (30 tests). Post-closure follow-ups
(exact T-09/reversal zero-drift, C-10 underwater exception, explicit item-level cost lock) are in
[fs05-postclosure-fixes.md](fs05-postclosure-fixes.md), [fs05-concurrency-lock.md](fs05-concurrency-lock.md)
and `inventory-data-model/phase3/gates.md`; independent verification in
[verification/20-fs05-postclosure-fixes-review.md](../verification/20-fs05-postclosure-fixes-review.md).
C-10 remains satisfied (layer sum == item_cost) for averaged states; the §13.9 gate-tenant run predates
averaging and was re-validated by the post-closure tests/review.

### 13.4 DB CHECK/trigger — decision

**Decision:** service/API validation plus post and ledger T-08 re-validation is sufficient for
P4-5a; no migration added (P4-4a owns `0043`; a worksheet guard migration would need a fresh head,
manifest/oracle/baseline/model-count updates and dirty-DB preflight). Direct-SQL invalid DRAFT rows
cannot post: they are re-validated at post and in every non-reversal T-08 posting and return `422`
with the header left `DRAFT` and no T-08 (pinned by existing `test_direct_sql_*` and
`test_direct_t08_ledger_posting_guard_blocks_bypass` tests). Valid rows written by the API always
have `ownership='OWNED'`, `lot_id=NULL`, `serial_id=NULL`, `worksheet_type='ABSOLUTE'`.

**Residual (optional future migration, after 0043):** add `CHECK (worksheet_type='ABSOLUTE')` on
`inventory_worksheet`, `CHECK (lot_id IS NULL AND serial_id IS NULL AND ownership='OWNED')` on
`inventory_worksheet_line`, and triggers for item numbering/inactive/1,000-line limits (and possibly
group-average prohibition at create), preceded by a preflight scanning invalid rows. Direct-SQL
integrity is therefore not DB-enforced yet, only post-enforced — documented, not silent.

### 13.5 DTO / catalogue / doc wording

- **Catalogue (`inventory-data-model/ENTITY-CATALOGUE.md`)** updated via its generated source
  `inventory-data-model/build_model.py` (`ENTITIES`; `build_model.py` regenerates the catalogue and
  JSON model, so a manual catalogue-only edit would be lost on the next model build): `InventoryWorksheet` records the
  existing `ownership`/`uom_id` columns (since 0035), implicit `OWNED` + DTO omission, `ABSOLUTE`
  validation, 1,000-line cap, lot/serial/inactive/consigned exclusions, drift guard, single-step post,
  group-average post guard and FIFO/LIFO normal layer path; `InventoryCount` records T-20/T-23 split,
  zero-variance NULL txn, group-average count rejection and the one-signed-transaction simplification;
  `InventoryCountLine` records lot/serial support and serial qty limit.
- **DTO descriptions added (contract-visible text only):**
  `app/api/schemas/inventory.py`: `WorksheetLineOut.lot_id`, `serial_id`, `system_qty`, `new_qty`,
  `variance_qty`; `WorksheetOut.status`, `posted_transaction_id`, `worksheet_type`, `lines`;
  `WorksheetSummaryOut.worksheet_type`; `WorksheetLineIn.item_id`, `location_id`, `lot_id`,
  `serial_id`, `new_qty`; `WorksheetCreate.lines`; `WorksheetUpdate.worksheet_type`, `lines`.
  `app/api/schemas/counts.py`: `CountLineOut.lot_id`, `serial_id`, `ownership`, `snapshot_qty`,
  `counted_qty`, `variance_qty`; `CountOut.count_type`, `status`, `posted_transaction_id`.
  Text covers `worksheet_type` ABSOLUTE, 1,000-line cap, lot/serial/inactive/consigned exclusions,
  drift tolerance/409, single-step post, count T-20/T-23 ownership split, zero-variance NULL txn,
  lot/serial support on counts and serial 0/1 limit. No paths, methods, operation IDs, scopes, DTO
  fields/types or required/response structure changed.
- **Runtime artifact:** `deployment/runtime.openapi.json` regenerated with
  `tools/export_runtime_openapi.py` (988 paths / 1266 operations; `--check` current). Contract
  fragments/aggregate were not edited here (see §12): lead must regenerate
  `app/contracts/inventory_ledger/openapi.fragment.json`,
  `app/contracts/counts/openapi.fragment.json` and `contracts/openapi/openapi.json` so schema
  descriptions match runtime. Existing contract tests (159) pass because fragments/aggregate are
  self-consistent and the runtime artifact is current.
- **Recommended lead wording (FS-04 / design docs, not edited here):** replace "trigger" claims with
  "service + post + ledger T-08 re-validation (no DB trigger; future migration optional)"; replace
  `422 POLICY_VIOLATION` with `422 PROHIBITED_WORKSHEET_ITEM` / `INVALID_WORKSHEET_TYPE` /
  `WORKSHEET_LINE_LIMIT_EXCEEDED`; document `409 WORKSHEET_SNAPSHOT_DRIFT` with optional tolerance
  default `1e-12` and no `/refresh` route (PATCH DRAFT / void+recreate); state worksheets are
  single-step post with `inventory.worksheet.approve` unused; state `variance_qty` is app-computed
  (not `GENERATED STORED`); state LIFO/FIFO worksheets average cost and lose layer history (T-08 only;
  T-07/T-20/T-23 keep normal layer costing); state `inventory_ledger` worksheet_line has
  `ownership`/`uom_id` columns since 0035, with ownership implicit `OWNED` and `uom_id` unpopulated/
  omitted from DTOs. `inventory-data-model/INVENTORY-DATA-MODEL.md` §worksheet restrictions and
  `design/DATA-MODEL.md` `inventory_worksheet` row should be rebased accordingly.

### 13.6 Count group-average test (real Postgres)

Added `app/tests/integration/phase4/test_phase4_worksheet_residual.py` on a real group-average item
with a location costing group (receipts via `PostingPort`; consigned stock seeded as a balance):

- **Owned T-20:** count snapshot 10, counted 7, submit, `POST /approve` (auto-post default true) →
  `409 PROHIBITED_COUNT_TYPE`, `details[0].reason=GROUP_AVERAGE_WORKSHEET_PROHIBITED`; count stays
  `PENDING_REVIEW`, `posted_transaction_id` null, zero T-20, on-hand stays 10. Then with
  `counts.post_on_approve=false`: approve succeeds → `APPROVED` (`auto_posted=false`), explicit
  `POST /post` → same `409`, status stays `APPROVED`, zero T-20, on-hand 10.
- **Consigned T-23:** snapshot 2, counted 1, submit, approve → `409 PROHIBITED_COUNT_TYPE` same
  reason; count stays `PENDING_REVIEW`, zero T-20/T-23, consigned on-hand stays 2.
- This closes the audit gap "group-average count guard had no integration test" for both
  `assert_postable_lines` and `assert_postable_consigned_lines`.

### 13.7 Test evidence (disposable PostgreSQL 17.12)

Container `inv-p4-ws2-pg` (`postgres:17-alpine`, `127.0.0.1:55491`), fresh `alembic upgrade head` →
`0042_source_document_registry` at start; upgraded to `0043_partition_defaults` after the concurrent
P4-4a migration appeared (one earlier upgrade attempt hit the shared Docker VM `DiskFullError`; lead
freed VM space and the retry succeeded cleanly). Final runs on head `0043`.

| Command | Result |
|---|---|
| `pytest app/tests/integration/phase4/test_phase4_worksheet_count_policy.py app/tests/integration/phase4/test_phase4_worksheet_residual.py -o addopts='' -q` | **28 passed** (18 policy + 10 residual) |
| `pytest app/tests/integration/counts app/tests/integration/inventory_ledger app/tests/integration/costing/test_group_average.py app/tests/integration/phase4/test_phase4_worksheet_count_policy.py app/tests/integration/phase4/test_phase4_worksheet_residual.py -o addopts='' -q` | **163 passed** (78.89s) |
| `pytest app/tests/unit/inventory_ledger app/tests/unit/costing -o addopts='' -q` | **51 passed** |
| `pytest app/tests/unit -o addopts='' -q` (with `TEST_DB_PROFILE=url` + disposable DB) | **977 passed, 5 skipped** (139.12s) |
| `pytest app/tests/contracts -o addopts='' -q` | **159 passed** (94.39s) |
| `ruff check` on changed Python files | clean (after removing an unused import in the new test) |
| `mypy` on changed runtime modules (`documents.py`, `worksheet_rules.py`, `errors.py`, schemas `inventory.py`/`counts.py`) | Success — no issues in 5 source files |
| `python3 tools/export_runtime_openapi.py --check` | current (988 paths / 1266 operations; covered by contracts) |
| `python3 -m app.migrations.chain_guard --manifest design/feature-sets.json --require-complete` | OK — 43 revisions, single linear head `0043_partition_defaults` |
| `python3 -m app.contracts.cli lint` / `generate --check` | PASS (0 errors/warnings) / ok=true (no stale or missing artefacts) |
| `python3 inventory-data-model/build_model.py` + `validate_model.py` | PASS — 52 / 52 checks passed, 0 failed |

Tests added/updated:

- `app/tests/integration/phase4/test_phase4_worksheet_residual.py` (new, 10 tests):
  `test_worksheet_snapshot_drift_tolerance_setting_allows_within_tolerance_and_replays`,
  `test_worksheet_snapshot_drift_invalid_tolerance_falls_back_to_strict_default`,
  `test_worksheet_drift_rejection_does_not_consume_idempotency_key`,
  `test_worksheet_single_step_post_from_pending_approval_uses_post_scope`,
  `test_group_average_owned_count_approval_is_rejected_without_posting`,
  `test_group_average_consigned_count_is_rejected_without_posting_t23`,
  `test_fifo_lifo_worksheet_averages_cost_and_replaces_layers[FIFO|LIFO]` (renamed 2026-12-28;
  was `..._posts_consume_layers_without_averaging`),
  `test_fifo_lifo_multi_layer_worksheet_outbound_hits_cost_entry_uniqueness_limit[FIFO|LIFO]`
  (replaced 2026-12-28 by the positive multi-layer tests; historical 409 evidence retained in §13.3),
  plus post-closure averaged/multi-layer/target-0/target-25/empty-fallback tests; file now **18 tests**.
- `app/tests/integration/phase4/test_phase4_worksheet_count_policy.py`: stale-snapshot test updated
  to assert `409 WORKSHEET_SNAPSHOT_DRIFT` details/no T-08/PATCH refresh/re-post; still 18 tests.
- `app/tests/unit/inventory_ledger/test_worksheet_rules.py`: `test_parse_snapshot_tolerance_defaults_and_rejects_invalid_values`.

### 13.8 Residual and recommended PHASE4-PLAN / PHASE4-STATUS text (lead-owned)

**Residual list:**

1. **Approval/SoD:** no worksheet `/approve` route or `require_approval` workflow;
   `inventory.worksheet.approve` scope + HARD SoD pair orphaned; FS-04 lifecycle wording aspirational.
   Decide implement (contract/route/scope regen + FS-00 approval def) or retire via deprecation window.
2. **Drift refresh UX:** no `/refresh` route; stale DRAFT refreshes via PATCH lines, other pre-post
   states void/recreate; FS-04 "returns to APPROVED for a refresh" wording mismatch.
3. **FS-05 LIFO/FIFO — RESOLVED:** the pre-existing multi-layer FIFO/LIFO outbound cost-entry
   uniqueness failure (`uq_entry_line_run`) was **fixed 2026-12-28** (migration-free, head `0043`;
   §13.3, [fs05-multilayer-fix.md](fs05-multilayer-fix.md)); and **NetSuite-style worksheet
   LIFO/FIFO averaging was implemented post-closure 2026-12-28** (user-directed; §13.3,
   [fs05-postclosure-fixes.md](fs05-postclosure-fixes.md)): T-08 on FIFO/LIFO averages cost and loses
   layer history; T-07/T-20/T-23/transfers keep normal layer costing. Accepted residuals: pre-existing
   partial single-layer non-terminating split rounding (1e-12), reversal restores value not layer
   history, estimated flag on paired transfer; C-10 underwater caveat fixed (follow-up B) and explicit
   cost-object lock added (follow-up C).
4. **DB integrity:** no CHECK/trigger for T-08 prohibitions (service + post/ledger re-validation
   only); optional future migration after 0043 with preflight.
5. **DTO/schema/docs:** `WorksheetLineOut` omits `ownership`/`uom_id`; `uom_id` unpopulated;
   `variance_qty` plain app-computed column; FS-04/design DATA-MODEL/INVENTORY-DATA-MODEL wording
   rebase; contract fragments/aggregate regen for the new schema descriptions.
6. **Other residuals outside this task:** count T-23 consignment finance intent, count alias routes,
   P4-4a partition/volume, provenance/D-13 residuals.

**Recommended PHASE4-STATUS addendum (lead to apply; not edited here):**

> **P4-5a remaining decisions (2026-12-28, migration-free; head `0043_partition_defaults` from P4-4a):**
> implemented worksheet snapshot-drift guard `409 WORKSHEET_SNAPSHOT_DRIFT` with optional tenant
> tolerance (`inventory.worksheet.snapshot_tolerance`/`worksheet.snapshot_tolerance`, default
> `1e-12`, unseeded), replay-before-drift, no T-08 on rejection, DRAFT PATCH refresh/void-recreate
> (no `/refresh` route); kept single-step post (no `/approve`; `inventory.worksheet.approve` + SoD
> still unused — residual); audited LIFO/FIFO: worksheets/counts use normal layer costing (no
> NetSuite-style averaging) and recorded a pre-existing FS-05 multi-layer cost-entry uniqueness
> limitation as residual **— historical wording; superseded by review 20: worksheet LIFO/FIFO averaging
> implemented post-closure 2026-12-28 (T-08 only; T-07/T-20/T-23 keep normal layer costing), and all
> four review-19 follow-ups closed** (that limitation was fixed 2026-12-28 in the costing workstream —
> migration-free, head stays `0043`; §13.3/§13.9); DB CHECK/trigger deferred (no migration); DTO descriptions added +
> `ENTITY-CATALOGUE.md` worksheet/count wording updated (runtime OpenAPI refreshed; contract
> fragments/aggregate need lead regen; no route/scope/DTO shape change); real-PG count group-average
> tests added for owned T-20 and consigned T-23. Evidence: new
> `test_phase4_worksheet_residual.py` (10 tests), policy 18, relevant integration 163 passed, unit
> 977 passed/5 skipped, contracts 159, chain guard OK (43 revisions); no test weakened. Residual: approval/SoD, DB guard
> migration, DTO column exposure, FS-04/design doc rebase (FS-05 multi-layer fix done 2026-12-28, §13.9).

**Recommended PHASE4-PLAN P4-5 row status:** `P4-5 audit complete; P4-5a guards + remaining decisions
implemented/decided (drift 409, single-step post retained, LIFO/FIFO normal layer path + FS-05
limitation recorded then fixed 2026-12-28, DB guard deferred, DTO/catalogue updated, count
group-average tests); residual approval/SoD, DB migration, DTO columns, lead doc/contract rebase — see
worksheet-count-audit.md §11/§13.`

### 13.9 FS-05 multi-layer fix verification (2026-12-28; disposable PostgreSQL 17.12; head `0043`)

The pre-existing FS-05 multi-layer FIFO/LIFO defect recorded in §13.3 is **fixed** (migration-free;
head stays `0043_partition_defaults`, 43 revisions; no contract/schema/count change). Root cause,
design (one aggregate `OUT` cost entry per ledger line/run; INV-17 kept), engine/repository changes,
the `cost_layer_consumption` trail and the other layer-persistence defects fixed in the same change
(CONSUME final state, REVALUE/LANDED layer values, per-layer `consumption_seq`) are documented in
[fs05-multilayer-fix.md](fs05-multilayer-fix.md).

Container `inv-fs05-fix-pg` (`postgres:17-alpine`, `127.0.0.1:55498`, fresh `alembic upgrade head` →
`0043_partition_defaults`; separate `inventory_gate` DB for the committed gate tenant). Baseline at
head `0043`: contracts 159, unit 977/5 env skips, migrations 103, integration 637, invariants 136/1 skip.

| Command | Result |
|---|---|
| `pytest app/tests/integration/costing/test_fs05_multilayer_outbound.py -o addopts='' -q` | **30 passed** after post-closure follow-ups (was 12 in this review-19 table; +18 exact-carry/averaged-T-08/reversal/target tests) |
| `pytest app/tests/integration/phase4/test_phase4_worksheet_residual.py -o addopts='' -q` | **18 passed** after post-closure follow-ups (14 after review 19; +4 averaged target/empty tests; multi-layer T-08 expectations now averaged) |
| `pytest app/tests/integration/costing app/tests/integration/phase4/test_phase4_worksheet_residual.py app/tests/integration/phase4/test_phase4_worksheet_count_policy.py -o addopts='' -q` | **75 passed** at review 19; **104 passed** after post-closure follow-ups (incl. locking/c10 tests) |
| `pytest app/tests/integration/inventory_ledger -o addopts='' -q` | **88 passed** (52.23s) |
| `pytest app/tests/integration/phase3 -o addopts='' -q` | **23 passed** (59.75s) |
| `pytest app/tests/unit -o addopts='' -q` (disposable DB) | **984 passed, 5 skipped** at review 19; **1004 passed, 5 skipped** after post-closure follow-ups |
| `pytest app/tests/invariants -o addopts='' -q` (disposable DB) | **138 passed, 1 skipped** at review 19; **142 passed, 1 skipped** after post-closure follow-ups |
| `pytest app/tests/contracts -o addopts='' -q` | **159 passed** (87.80s; unchanged) |
| `pytest app/tests/migrations -o addopts='' -q` | **103 passed** (301.00s; unchanged) |
| `pytest app/tests/integration -o addopts='' -q` (full) | **649 passed, 4 skipped** at review 19; **690 passed** after post-closure follow-ups (653 baseline + 22 task-61 + 7 locking + 8 C-10; 2,104 total collected across suites) |
| `ruff check` on changed Python files | clean |
| `mypy app/modules/costing/engine.py app/modules/costing/repository.py` | Success — no issues in 2 source files |
| `python3 tools/phase3_checks.py --dsn postgresql://inventory:...@127.0.0.1:55498/inventory_gate --tenant e55453ba-8e71-4b1d-8d07-ba81456927f5 --checks C-10,C-11 --json` | exit 0: **C-10 PASS** (item_costs_checked=4; item_cost_vs_cost_ledger_entries 0 qty/value mismatches; layer_projection_vs_item_cost 0 layer_sum_mismatches / 0 nonlayer_open_layers; balance_value_projection 0; method grain 0); **C-11 PASS** (all components 0) |
| same gate DB, full 22-gate runner `--tenant e55453ba-8e71-4b1d-8d07-ba81456927f5 --json` | exit 0: **22/22 gates PASS**, gate_violations=0, report_only=0, selected=22 |

Committed gate tenant (seeded through the real writers via `PostingPort` on `inventory_gate`): FIFO
receipts 10@4 + 10@6 → T-24 +20 → T-26 +10 → T-08 worksheet target 5 (Δ−15) → T-07 adjustment −2 →
T-09 transfer 2 to a destination location → ledger reversal of the T-08; LIFO receipts 10@4 + 10@6 →
T-08 target 5 → T-07 −5 → receipt 5@9 → T-09 transfer 5. C-10 checked 4 item_costs (FIFO source and
destination, LIFO source and destination) with zero layer/value/entry mismatches, and C-11 zero
posting-link violations.

Residual notes after the post-closure follow-ups (details in `fs05-postclosure-fixes.md` §5 and
`fs05-concurrency-lock.md`): review 19 M1 5e-12 transfer/partial-reversal drift is **fixed** (exact
consumed value carried into paired inbound legs and outbound reversals); C-10 negative-position
underwater caveat is **fixed** (layers must sum 0/0; new underwater metrics); layered cost-object
serialization now has an explicit item-level advisory lock before balance locks (live path was already
serialized by `ledger_seq`; no reproducible pre-fix lost update); NetSuite-style worksheet LIFO/FIFO
averaging is **implemented** (T-08 only; old layers exhausted + one new layer at avg). Remaining
notes after backlog tranche 1/review 21: partial single-layer split rounding (FS-05 §5.4 ratio) and
estimated-flag propagation on paired transfers (destination layer/entries; header/line `cost_estimated`)
are **fixed**; remaining: reversal restores value not layer history (compensating entry; reversal of an
estimated transfer keeps `estimated=true` on the OUT leg consuming the estimated layer), reversal of an
estimated WARN T-09 leaves source layers 12/90 vs item_cost 10/70 (pre-existing exact reversal carry +
estimated remainder; positive-position C-10 projection note, owner costing), item-level lock is coarser
than per-cost-object.
