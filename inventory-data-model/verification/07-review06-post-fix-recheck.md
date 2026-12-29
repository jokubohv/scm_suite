# 07 — Targeted post-fix recheck of review 06 (model + data flows)

**Reviewer:** `data-flow-reviewer` (same independent reviewer as review 06)
**Date:** 2026-12-23 (America/New_York)
**Baseline:** `/Users/jokubo/Documents/hive/scm_suite`, `main` @ `8058075`
**Scope:** targeted recheck of the lead's corrections to the **7 MAJOR + 9 MINOR** findings of
[`06-data-model-flow-review.md`](06-data-model-flow-review.md). Not a re-audit of untouched areas.
Files read: current `DATA-FLOWS.md` (522 lines), the changed sections of `GAP-REMEDIATION-PLAN.md`,
`INVENTORY-DATA-MODEL.md`, `inventory-data-model.json`, `README.md`, `STATUS.md`, `verification/00-CONSOLIDATED.md`;
source spot checks in `app/modules/{wms,quality,costing,counts,inventory_ledger}/...` and runtime OpenAPI.

**Method / limits:** static only; no DB, no HTTP, no migration, no code change. `python3
inventory-data-model/validate_model.py` re-run read-only → **51/51 PASS**. `build_model.py` was not run (it rewrites
artefacts). I did not re-run a Mermaid parser (its output is reported by the lead); I re-checked all 8 fences for
balanced blocks. Only this file was written.

---

## 0. Verdict

**All 7 MAJOR and all 9 MINOR findings are substantively fixed. Conditional GO for Phase 0/1 stands.**

| | Count |
|---|---:|
| BLOCKER | **0** |
| MAJOR | **0** |
| MINOR (remaining / newly introduced) | **4** |

The four residuals below are new, low-severity corrections to text the lead added while fixing review 06; none
reopens a review-06 finding or blocks Phase 0/1. The material conditions from review 06 are now in the plan:
M-22/M-23/M-24 + C-19/C-20/C-21, widened Phase 0 baseline/freeze, F-19..F-22 in the catalogue/API map/acceptance,
the corrected commitment formula across model, gap plan and flow, and the corrected state machines. Nothing in this
recheck changes the model's 51/51 structural result (which still does not test runtime behaviour).

---

## 1. Disposition of all 16 review-06 findings

| Finding | Status | Evidence in current files |
|---|---|---|
| **MAJ-1** T-29 / T-30 / bootstrap distribution / CostVersion missing; T-14 no writer | **FIXED** (new residuals R-1/R-2 listed below) | `DATA-FLOWS.md:133-136` (F-19..F-22), `:365-403` (detailed), `:425-428` (map), `:491-498` (acceptance); `GAP-REMEDIATION-PLAN.md:72-74` M-22..M-24, `:134-136` C-19..C-21, `:218-221` widened freeze, `:281-283` Phase 3. T-14 marked no command surface at `DATA-FLOWS.md:9-10,125,420,432`. |
| **MAJ-2** manufacturing/WIP understated; no gap item | **FIXED** | `DATA-FLOWS.md:126` (F-12), `:145` (WO control row), `:453` (gap table); `GAP-REMEDIATION-PLAN.md:72` M-22, `:134` C-19, `:281` Phase 3; `:208-221` Phase 0 baseline/freeze; `INVENTORY-DATA-MODEL.md:537-542`; `verification/00-CONSOLIDATED.md:223`. |
| **MAJ-3** count approve auto-posts by default | **FIXED** | `DATA-FLOWS.md:123` (F-09), `:146` control row, `:226-229` diagram `opt` block, `:240-243` explanation, `:478-479` acceptance; `verification/00-CONSOLIDATED.md:224`. |
| **MAJ-4** invented commitment transitions | **FIXED** | `DATA-FLOWS.md:250-264` diagram now mirrors the as-built machine (all 8 transitions, dotted release anomalies), `:269-277` target formula + "no RELEASED→ACTIVE"; matches `inventory-data-model.json:6889-6949`. |
| **MAJ-5** flow-to-API map wrong/missing families | **FIXED** | `DATA-FLOWS.md:412` (`/vendor-bills` incl. `/{id}/variances`), `:415` (`/inventory-worksheets`), `:420` (`/special-order-links/{id}/fulfil`; T-14 note), `:425-428` new families, `:433-434` explanatory note. All new families resolve in `deployment/runtime.openapi.json`. |
| **MAJ-6** fiscal-period gate absent / unreported | **FIXED** | `DATA-FLOWS.md:147` control row, `:130` F-16, `:344-345` §3.7, `:454` gap table; `GAP-REMEDIATION-PLAN.md:73` M-23, `:135` C-20, `:208-215` baseline columns, `:282` Phase 3; `INVENTORY-DATA-MODEL.md:539-540`. |
| **MAJ-7** CostVersion flow omitted; false activation trigger; unreachable supersede | **FIXED** | `DATA-FLOWS.md:136` F-22, `:389-403` detail + diagram, `:455` gap table; `GAP-REMEDIATION-PLAN.md:74` M-24, `:136` C-21, `:283` Phase 3; `inventory-data-model.json:6951-6990` cost-version machine now separates as-built vs target; `ENTITY-CATALOGUE.md:972`; `INVENTORY-DATA-MODEL.md:539-540`. |
| **MIN-1** qty_committed formula omitted fulfilled/released | **FIXED** | `INVENTORY-DATA-MODEL.md:232-234,358-360`; `inventory-data-model.json:6176` (INV-06), `:6281` (INV-21); `GAP-REMEDIATION-PLAN.md:121` (C-06); `DATA-FLOWS.md:269-274,480-482`. All now state `Σ(qty_committed − qty_fulfilled − released_qty)` over ACTIVE/PARTIALLY_FULFILLED. |
| **MIN-2** landed "status flip" wording | **FIXED** | `DATA-FLOWS.md:117`, `:177-179`, `:447` now say allocations + `landed_cost.applied` event but no T-26/T-27 and no cost journal; matches `app/modules/costing/service.py:583-645`. |
| **MIN-3** event names | **FIXED** | `DATA-FLOWS.md:125` (actual T-12/13/14/28 events; `fulfillment.posted`/`cogs.recorded` marked target-only), `:128` (actual cost events), `:308` (actual cost events); F-12 events marked target-only (`:126`). |
| **MIN-4** per-domain table sum 87 vs 86 | **FIXED** | `INVENTORY-DATA-MODEL.md:146-150` footnote: 51 core entities / 86 tables; DocumentLink outside the six-schema core; 87 rows / 52 entities. |
| **MIN-5** §4 "entities" column mixed boundary docs/tables | **FIXED** | `DATA-FLOWS.md:409` header "Primary documents / tables"; `:411-424` boundary labels; `:424` ImportBatchRow physical table; `:430-434` footnote. |
| **MIN-6** F-13 unresolved "consumption no FK?" | **FIXED** | `DATA-FLOWS.md:127` now states consumption FKs exist and names the actual residuals (transfer-line lot/status/serial FKs; not append-only); `:459`. |
| **MIN-7** consignment SUSPENDED→ACTIVE claim | **FIXED** | `inventory-data-model.json:7065-7101` machine now `basis: as-built service guard + target reactivate`; `SUSPENDED→ACTIVE` labelled target and DRAFT→SUSPENDED / SUSPENDED→DRAFT guard paths noted; `DATA-FLOWS.md:127` matches. |
| **MIN-8** F-05..F-07 guard holes omitted | **FIXED** | `DATA-FLOWS.md:119-121` rows now state post accepts DRAFT/no state guard and no `/approve` route; `:458` gap table; `:145` WO row separately corrected. |
| **MIN-9** unqualified "complete" wording | **FIXED** | `README.md:205-213` scopes to target design + review-06 corrections; `verification/00-CONSOLIDATED.md:204-209,220-240` (adds §9); `DATA-FLOWS.md:517-522` says target design and tracks implementation via M-22..M-24. |

---

## 2. Remaining / newly introduced findings

### R-1 (MINOR) — F-21 cites `INV-08` for "no UNALLOCATED balance", but INV-08 is serial uniqueness

**Severity:** MINOR (wrong cross-reference in newly added flow)

**Evidence.**
- `DATA-FLOWS.md:135` ("INV-08 no UNALLOCATED after completion"), `:386` ("no balance may remain at `UNALLOCATED`
  (INV-08)"), `:427` ("`UNALLOCATED`→location(s); INV-08"), `:494` ("INV-08 holds").
- The model's INV-08 is serial uniqueness: `INVENTORY-DATA-MODEL.md:440` ("Serial qty ≤ 1…") and
  `inventory-data-model.json:6188-6190` ("A serial identifies one physical unit…"). No invariant in
  `inventory-data-model.json` mentions `UNALLOCATED`; the rule exists only in the non-invariant text
  (`INVENTORY-DATA-MODEL.md:180-187`, `:250`).

**Why it matters.** An implementer/test author following the reference will look at the serial invariant and find no
assertion; C-19..C-21 also do not add a UNALLOCATED check.

**Fix.** Change the four citations to the actual rule (`INVENTORY-DATA-MODEL.md` §5.2, e.g. "unallocated is
bootstrap-only and must be fully distributed" at `:186-187`, and the `InventoryDistribution` row at `:250`); or add a
named invariant deliberately (which would change the advertised 26-invariant count). Do not leave `INV-08`.

### R-2 (MINOR) — F-19's "lot/serial preserved" is target-only; WMS T-29 writers drop serial (and replenishment drops lot too)

**Severity:** MINOR (newly written as-built overclaim; add to WMS scope or qualify)

**Evidence.**
- `DATA-FLOWS.md:133` F-19 ledger cell says "**T-29** −source bin/+dest bin within location; **lot/serial preserved**;
  value unchanged"; `:372-374` repeats "moves quantity … within one location (qty/value unchanged, lot/serial
  preserved)". `:491-492` acceptance also expects lot/serial preservation.
- Putaway: `app/modules/wms/service.py:1614-1635` builds both movements with `lot_id` but never `serial_ids`;
  `putaway_task_line.serial_ids` exists (`app/modules/wms/tables.py:541`) and is stored at task creation, but
  `complete_putaway_task` (`wms/service.py:1589`) never forwards it.
- Replenishment: `app/modules/wms/service.py:2732-2744` builds movements with only item/location/status/qty/bin;
  `replenishment_task` has no lot or serial columns (`app/modules/wms/tables.py:866-887`).
- The F-19 gap cell does say "verify bin/lot/serial + task/link state", but no GAP item (M-18 only covers serial
  *projection* fields) owns WMS task serial/lot preservation.

**Fix.** Qualify the parenthetical as target and add the residual explicitly (e.g. extend M-18 or add a WMS line:
putaway ignores `putaway_task_line.serial_ids`; replenishment has no lot/serial columns). Add a T-29 lot/serial
fixture to the F-19 acceptance and Phase 0 baseline.

### R-3 (MINOR) — M-23's evidence says `fiscal_period_id` is "on `inventory_transaction` only", but costing tables also carry it

**Severity:** MINOR (evidence precision in newly added M-23; ledger-gate finding itself unchanged)

**Evidence.** `GAP-REMEDIATION-PLAN.md:73` says "`fiscal_period_id` is on `inventory_transaction` only; never
written/checked". `app/modules/costing/tables.py` also declares `fiscal_period_id` on `cost_ledger_entry` (`:254`),
`cost_variance` (`:356`) and `landed_cost` (`:443`). The ledger-posting claim is correct for `inventory_ledger`
(only `app/modules/inventory_ledger/tables.py:90`), and `cost_ledger_entry`/cost variance values are passed as
optional `fiscal_period_id=None` defaults (`app/modules/costing/repository.py:672-681`), so the finding stands; the
word "only" is what is wrong.

**Fix.** Reword to "`fiscal_period_id` exists on `inventory_transaction` (ledger module) but is never written or
checked there"; add the three costing columns to the Phase 0 unwritten-column inventory so the baseline does not
miss them.

### R-4 (MINOR) — F-20's map row names `quality_inspection`; the table is `quality.inspection`

**Severity:** MINOR (table-name nit in new map row)

**Evidence.** `DATA-FLOWS.md:426` says "WMS `status_change_task`, quality `quality_inspection` (boundary)".
`app/modules/quality/tables.py:240-241` declares `inspection = mk("inspection", ...)` in the `quality` schema, and
its FKs refer to `quality.inspection` (`:322`, `:353`). No `quality_inspection` table exists.

**Fix.** Change to `quality.inspection` in the F-20 map row (the `/quality/inspections/...` URL is unaffected).

**Non-counted nits (no severity):** `DATA-FLOWS.md:426` and `:428` use short-hand path tokens `/release-hold` and
`/activate` in the map; they resolve to `/api/v1/quality/inspections/{id}/release-hold` and
`/api/v1/cost-versions/{id}/activate` once combined with the preceding family. Spelling them out would let a
mechanical path check pass 100%.

---

## 3. Recheck evidence (what I actually re-ran / checked)

| Check | Result |
|---|---|
| `python3 inventory-data-model/validate_model.py` (read-only) | **51/51 PASS**, 0 failed; 52 entities, 10 domains, 70 relationships, 26 invariants, 16 state machines, 86/86 tables |
| All T-01..T-30 appear in F-01..F-22 catalogue (T-06 covered by `T-04/05/06` shorthand) | **30/30 present**; only extra token is design-only `T-31` in F-15's "not in POSTING_TYPES" note |
| §4 path families resolve against `deployment/runtime.openapi.json` | **35 tokens resolve**; the only unresolved strings are `/release-hold` and `/activate` (shorthand, see nit) and the explanatory "does not exist" mention of `/vendor-bill-variances` (`DATA-FLOWS.md:433`) |
| New families verified in runtime | `/replenishment-tasks/{id}/complete`, `/putaway-tasks/{id}/complete`, `/status-change-tasks/{id}/complete`, `/quality/inspections/{id}/hold`, `/quality/inspections/{id}/release-hold`, `/inventory/distributions` (+approve/post/reverse), `/cost-versions/{id}/approve\|activate`, `/standard-costs`, `/special-order-links/{link_id}/fulfil`, `/vendor-bills/{bill_id}/variances`, `/inventory-worksheets` all present |
| Mermaid blocks | **8** fences (`DATA-FLOWS.md:51,155,183,213,250,285,314,396`); all `alt`/`opt`/`loop` open/close balanced; no unbalanced block. Parser result is the lead's; not re-run here |
| GAP ids referenced in `DATA-FLOWS.md` | **57 unique** ids, all resolve (GAP plan/model/API review); includes M-22..M-24 and C-19..C-21 |
| Count auto-post claim | confirmed against `app/modules/counts/service.py:120,606-608` (default True → returns POSTED/auto_posted) — flow text now matches |
| Commitment formula consistency | `INVENTORY-DATA-MODEL.md:232-234,358-360` = `inventory-data-model.json:6176,6281` = `GAP-REMEDIATION-PLAN.md:121` = `DATA-FLOWS.md:269-274,480-482` (all `qty_committed − qty_fulfilled − released_qty`, ACTIVE/PARTIALLY_FULFILLED) |
| Commitment diagram vs machine | all 8 as-built transitions of `inventory-data-model.json:6889-6949` are drawn; the 3 dotted edges are exactly the as-built release anomalies; no target reopen edge remains |
| CostVersion machine/notes | `inventory-data-model.json:6951-6990` now says no T-24 as built and target supersede; `ENTITY-CATALOGUE.md:972` matches `app/modules/costing/service.py:317-362`; supersede remaining unreachable as documented |
| `INV-08` / F-21 | **defect R-1** |
| `87` footnote | `INVENTORY-DATA-MODEL.md:146-150`; 51 core entities / 86 tables before DocumentLink; text sums correctly |
| T-29 writer evidence | `app/modules/wms/service.py:1639,2740`; F-19 line refs correct; lot/serial caveat R-2 |
| T-30 writer evidence | `app/modules/wms/service.py:2838`; `app/modules/quality/service.py:1059,1147`; F-20 correct (table-name nit R-4) |
| Distribution / cost-version routes | `/inventory/distributions` (list, create, approve, post, reverse) and `/cost-versions` (approve, activate) exist; F-21/F-22 map rows resolve |

### Not rechecked (unchanged from review 06 scope)

- No DB/catalog/orphans/row prevalence; no runtime behavior; no migrations; no data change.
- No re-audit of NetSuite coverage, full API stats, ERD/SVG, all 86 tables/attributes or all gap-plan SQL.
- `build_model.py` determinism was not re-run (would rewrite artifacts).
- I did not re-verify the lead's "all 8 Mermaid blocks parse" with a parser; only structural checks.

---

## 4. Readiness recommendation

**Phase 0/1: GO, conditional as before.** No review-06 MAJOR is reopened.

- Review 06's Phase 0 conditions are now in the plan: M-22..M-24/C-19..C-21, widened baseline/freeze to
  manufacturing/WIP, WMS/quality T-29/T-30, bootstrap distribution and CostVersion activation (`GAP:72-74,134-136,
  208-221,281-283`).
- The flow document now maps F-01..F-22 / 8 diagrams, all T-01..T-30 posting types, and the corrected API families;
  it is usable as the Phase 0/1 flow baseline. The four residuals are text-level and can be fixed in the same pass
  before Phase 2/3 tickets are cut (R-1/R-2 affect acceptance checks; R-3/R-4 are wording/table-name nits).
- D-01/D-07/D-08/D-15, owner assignment and DB access remain settled as the plan requires (unchanged); the
  implementation-level items M-22..M-24 remain Phase 3 work, not Phase 0/1 prerequisites once the freeze/baseline
  scope is widened as written.

**Bottom line:** review 06 corrections pass targeted recheck — 0 BLOCKER, 0 MAJOR, 4 MINOR residuals.
