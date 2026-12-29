# SCM Suite core inventory data model — review pack

**Draft for review · Revision 2 · 2026-12-23 · baseline `main` @ `8058075` (clean after `git fetch`; matches `origin/master`)**
**User choices:** SCM Suite core inventory model · design doc + ERD + machine-readable model · no migrations or application code changes.

> This pack reconciles the **runtime inventory APIs** (995 paths / 1,282 operations; 1,263 scoped), the **as-built schema**
> (86 core tables; 32 Alembic revisions/head `0032_currency_global_writes` at baseline, now 44/head `0044_reporting_completeness` after Phase 4 P4-1..P4-5 and tranche 2 reporting completeness), the **design intent**
> (`design/DATA-MODEL.md`, `design/ARCHITECTURE.md`) and the **Oracle NetSuite SCM reference**
> (`set_N1734902`). It creates **52 logical entities** across 10 domains, **69 named relationships**,
> **26 invariants** and **16 state machines**, mapping all **86 physical** core tables exactly once.
> The model is a design baseline, not a migration; the follow-on plan covers missing data, integrity fixes and
> selective reorganisation.

---

## Start here

| Read this | For |
|---|---|
| **[INVENTORY-DATA-MODEL.md](INVENTORY-DATA-MODEL.md)** | The design: scope, conventions, domains, ledger spine, invariants, API/NetSuite differences, decisions. |
| **[DATA-FLOWS.md](DATA-FLOWS.md)** | End-to-end data flows: actors, command → posting pipeline, **F-01..F-22** flow catalogue, 8 Mermaid diagrams, read/event/reversal flows, flow-to-API map, as-built gaps. |
| **[inventory-erd.mmd](inventory-erd.mmd)** · **[inventory-erd.svg](inventory-erd.svg)** · **[ENTITY-CATALOGUE.md](ENTITY-CATALOGUE.md)** | ERD (Mermaid source + rendered vector preview; 39 entity boxes) and every entity's fields, identity, natural keys, source tables, API surface and lifecycle. |
| **[inventory-data-model.json](inventory-data-model.json)** | Machine-readable model (52 entities, 69 principal relationships + 151-edge FK appendix over 135 entity pairs, 26 invariants, 16 state machines, enums, 86-table coverage, 15 decisions). |
| **[API-REVIEW.md](API-REVIEW.md)** | Curated review of the APIs the model must serve; full evidence in [research/api-review.md](research/api-review.md). |
| **[GAP-REMEDIATION-PLAN.md](GAP-REMEDIATION-PLAN.md)** | **After the model:** what is missing, what to fix, what to reorganise, in what order, with gates and acceptance. |
| **[VALIDATION.md](VALIDATION.md)** / [validate_model.py](validate_model.py) | Reproducible checks and captured result. |
| [research/model-audit.md](research/model-audit.md) · [research/netsuite-reference.md](research/netsuite-reference.md) | Detailed as-built audit and NetSuite traceability (44 live pages). |
| [STATUS.md](STATUS.md) | Work-window state and checkpoint (for the 1am stop / 8am resume). |
| [BACKLOG-STATUS.md](BACKLOG-STATUS.md) · [BACKLOG-API-AUDIT.md](BACKLOG-API-AUDIT.md) | Remaining backlog status/ownership map and R-12 If-Match / R-13 DTO decision audit; backlog tranche 1 (review 21); R-11 full idempotency policy (review 22); **tranche 2 (2026-12-28; review 23): R-12 If-Match enforcement on all spec-promised + FS-00 admin PATCH routes + all gap paths, worksheet approval/SoD + refresh + DTO, D-13 reporting completeness + migration 0044**; review 23 initial 1 BLOCKER/3 MAJOR/1 MINOR all fixed and re-verified; current 995/1,282, 765 writes = 745 required / 20 exemptions, 141 optional If-Match / 107 paths / 0 gap paths, 232 versioned GETs / 172 paths. |
| [PHASE0-1-STATUS.md](PHASE0-1-STATUS.md) | Implementation checkpoint for Phase 0 (baseline + posting freeze) and Phase 1 (API contract hardening first tranche), delivered vs residual. |
| [phase4/PHASE4-PLAN.md](phase4/PHASE4-PLAN.md) · [phase4/PHASE4-STATUS.md](phase4/PHASE4-STATUS.md) | Phase 4 selective reorganisation: P4-1 D-07 consolidation (0041 accepted), P4-2 D-13 typed Stock Ledger + period summary + D-13 remaining (accepted), P4-3/P4-3b D-09 registry + provenance API/gates/backfill/CI (0042; accepted), P4-4/P4-4a partition/volume decision + `0043_partition_defaults` coverage for all 6 partitioned parents, P4-5/P4-5a worksheet/count audit + guards + remaining decisions; residual sweep closed 11 skeletons/aliases/idempotency builder/SDK smoke/FK appendix; review 17 accepted (PASS WITH MINOR; M1–M3 fixed); Phase 4 closure review 18: 0 BLOCKER / 1 pre-existing FS-05 MAJOR (multi-layer FIFO/LIFO outbound) / 2 MINOR (M1 fixed, M2 ratified), closure YES; **FS-05 MAJOR-1 fixed post-closure (no migration) and independently verified in review 19: 0 BLOCKER / 0 MAJOR / 3 MINOR, review 18 MAJOR-1 CLOSED, FS-05 open release risk removed; all four review-19 follow-ups (exact zero-drift carry, C-10 underwater exception, explicit item-level cost lock, NetSuite worksheet LIFO/FIFO averaging) fixed and independently verified in review 20: 0 BLOCKER / 0 MAJOR / 0 MINOR (M1–M2 raised and closed), ALL FOUR CLOSED** (see [phase4/fs05-multilayer-fix.md](phase4/fs05-multilayer-fix.md), [phase4/fs05-postclosure-fixes.md](phase4/fs05-postclosure-fixes.md), [verification/20-fs05-postclosure-fixes-review.md](verification/20-fs05-postclosure-fixes-review.md)); release/ops and residual-backlog items remain in [RESIDUAL-REGISTER.md](RESIDUAL-REGISTER.md); **backlog tranche 1 (review 21) closed FS-10 14-op idempotency + reconcile classification, R-31 metadata FK alignment/R-32 notes/env skips, generic export CSV continuation, FS-05 partial-split rounding + estimated-flag propagation, 8/13 If-Match gap paths and R-13 T0 correction** — see [BACKLOG-STATUS.md](BACKLOG-STATUS.md). |
| [phase3/PHASE3-STATUS.md](phase3/PHASE3-STATUS.md) | Phase 3 status: four writer workstreams delivered + NetSuite-referenced decisions; review 11 and 11a; Phase 3 exit NOT MET (imports/fiscal/serial/remaining gates). |
| [phase2/PHASE2-STATUS.md](phase2/PHASE2-STATUS.md) | **Phase 2 closed for the approved fresh-rebuild path (2026-12-24):** migrations 0033–0036, guards/C-14 FKs/checks/partitions/oracle, independent reviews 08/09/10/10a, lead-accepted I-05 metadata exception, and explicit Phase 3/deferred residuals. |

## The model in 30 seconds

1. **Four planes.** Master/reference data; editable **document intent**; append-only **ledger facts**
   (`InventoryTransaction` → line → detail); rebuildable **positions and read models**.
2. **One stock key:** `(tenant, item, location, inventory_status, ownership, qty_class, lot, serial)` with
   NULLS NOT DISTINCT. **Bin is not in the key** — it is an on-hand-only sub-position, never cost/availability.
3. **Two ledgers, one cause.** Signed quantity lines plus an append-only `CostLedgerEntry`; pure moves (transfer,
   bin/status/ownership change) net to zero; `Available = GREATEST(On Hand − Committed, 0)` is generated.
4. **Documents post once, facts never change.** `posted_transaction_id` is unique per document; corrections are
   compensating postings; count snapshots are immutable revisions, recounts append-only.
5. **Ownership is first-class.** Consigned stock is the same position key with `ownership='CONSIGNED'` and a
   consigned status — not a second balance table; ownership moves only through T-21/T-22/T-23.
6. **Cost is a sub-ledger.** `ItemCost`/cost layers per cost object (item × location/group × lot/serial),
   append-only cost journal, standard revaluation, landed allocation, COGS adjustments and variances.
7. **One provenance layer.** A source-document registry + `DocumentLink` replace free-text `source_doc_type`
   literals and bare `posted_transaction_id` links. One posting service handles every value document.

```mermaid
flowchart LR
  ITEM[Item & unit context] --> LEDGER[Inventory ledger facts]
  STOR[Location / bin / status] --> LEDGER
  TRACE[Lot & serial] --> LEDGER
  DOC[Stock-control documents] --> LEDGER
  COUNT[Counts & snapshots] --> LEDGER
  CONS[Consignment ownership] --> LEDGER
  LEDGER --> POS[Balances · commitments · in-transit]
  LEDGER --> COST[Cost objects · layers · journal]
  POS --> RPT[Reporting views]
  COST --> RPT
  DOC -. "posted_transaction_id" .-> LEDGER
```

_Domain-level view; the entity-level ERD is [inventory-erd.mmd](inventory-erd.mmd) (39 entity boxes, 55 drawn relations; 69 in the JSON)._

## What the API review says (baseline review, pre-Phase 0 highlights; current after tranche 2: 995 paths / 1,282 ops, 276 deprecated aliases, 0 skeletons, 765 writes = 745 required / 0 optional / 20 documented exemptions Idempotency-Key, If-Match 141 optional / 0 required over 107 paths with 0 gap paths (232 versioned GETs / 172 paths; 97 versioned-GET paths without If-Match; 32 If-Match paths without a versioned GET), DTO T0 1,265 responses / 836 addl-true and 651 requests / 319 addl-true / 0 loose)

_Historical baseline note: the bullets below are the pre-Phase 0 review at head 0032 (`8058075`); they are superseded by later phases and the backlog tranche. Current-state residuals are in [RESIDUAL-REGISTER.md](RESIDUAL-REGISTER.md), [BACKLOG-STATUS.md](BACKLOG-STATUS.md) and [BACKLOG-API-AUDIT.md](BACKLOG-API-AUDIT.md)._

- **Use runtime, not aggregate, for clients:** runtime 983 paths / 1,261 ops vs contract 992 / 1,270; 11
  contract-only ops (5 malformed skeleton paths), 2 runtime-only `/mcp` ops, different `Problem` schemas. All 99
  `x-skeleton` contract ops have placeholder responses with no schema; 88 are mounted, and 31 mounted item-master
  writes lack a contract request body. The contract also loses `security` on 110 ops (99 runtime-authenticated) and
  references an undefined `SuperAdminToken` scheme.
- **239 duplicate normalised path shapes** (478 path templates), **277 alias routes**, **271 shadowed** by earlier
  handlers, **0 deprecated**; 990 documented ops are reachable. The headline op/header counts are **declaration
  counts** — reachable writes are 577 (153 required / 208 optional / 216 absent), 38 `If-Match`, 44
  `TraceabilityResponse`, 189 loose write ops.
- **Idempotency is inconsistent:** 214 of 760 declared writes require `Idempotency-Key`, 262 mark it optional, 284
  have no header; ledger/item-master DTOs say optional while code returns `400 IDEMPOTENCY_KEY_REQUIRED`.
- **If-Match is largely decorative:** 39 declared writes advertise it (38 reachable), all optional; 8 item-master
  handlers `del if_match`.
- **Pagination is incomplete:** `/inventory/balances` and `/inventory/commitments` hard-cap at 100 with
  `next_cursor=null`; count lists cannot page; 39 declared cursor vs 25 offset operations.
- **51 declared operations return untyped `TraceabilityResponse`** (44 reachable; locations, bins, statuses, lots,
  serials); 115 loose request schemas cover 280 declared write operations (189 reachable); required flags cannot be
  trusted as data constraints.
- **Unit/currency gaps:** balance/availability/count DTOs omit UoM (and currency); `CountLineOut` drops DB `uom_id`.
- **Cost-scope mismatch:** contract requires `reporting.cost.view` on `GET /reports/stock-ledger`; code enforces only
  `reporting.read` on a view that exposes cost/value columns.
- Full findings, severity and evidence: [API-REVIEW.md](API-REVIEW.md) and [research/api-review.md](research/api-review.md).

## NetSuite double-check — key result

The model aligns to documented inventory semantics: available/committed, bin on-hand only, snapshot → variance
counts, lot/serial, status availability flags, ownership, immutable costing method, receipt-cost timing, and transfer
order in-transit. **Landed cost is mapped but only partially verified in the reference brief.** The reference brief now
also records material omissions (in-transit ownership/incoterms, group-average/worksheet restrictions, the full
consignment matrix, on-order including approved transfer orders). Intentional differences to decide/record: repo
allows partial transfer-order lines, posts one T-20 count variance (NetSuite may use two adjustments), does not block
zero/negative at count approval, and allows bin-level commitment allocations. As-built negative policy is **BLOCK for
all posting types unless a tenant overrides it**; the design's WARN-for-adjustments/imports is not implemented. See
[INVENTORY-DATA-MODEL.md](INVENTORY-DATA-MODEL.md) §11 and [research/netsuite-reference.md](research/netsuite-reference.md).

**Important coverage finding:** the live NetSuite TOC re-checked 2026-12-23 has **1,829** SCM anchors excluding SCM
Mobile = 274 Item Record Management + 615 Inventory Management + 418 Manufacturing + 376 Vendors + 146 WMS. The repo
catalogue has **1,348** = 194 + 218 + 415 + 376 + 145. **By per-area row sums** 1,335 overlap / 494 live-only / 13
catalogue-only (9 Item + 4 Inventory); **by distinct URL** the values are 1,337 / 492 / 8 because 3 catalogue URLs are
duplicated across areas and 2 Inventory-live URLs are catalogued under Item. “Two absent from the live TOC” is
overstated: one has a same-title replacement page; 8 distinct catalogue-only URLs are 6 moved out of SCM + 1
moved/renamed + 1 absent. The old “1,348/1,348 accounted” claim is internal accounting for an earlier crawl, and the
Inventory Status 404 gap is stale (pages return 200 but are absent from the catalogue). Re-crawl/disposition before
claiming live completeness. Details: [research/netsuite-reference.md](research/netsuite-reference.md) and
[verification/04-netsuite.md](verification/04-netsuite.md).

## Missing data / reorganisation — recommendation

**Do not start with a big-bang rewrite or table merges.** Keep the six schemas and 86 tables; first measure and
stop unsound write paths, then harden the API, then add integrity constraints, then fix missing write paths, then
selectively reorg. See [GAP-REMEDIATION-PLAN.md](GAP-REMEDIATION-PLAN.md) for the full plan.

Highest-priority facts behind that plan:

- **False `POSTED` data:** imports are marked `POSTED` after creating only DRAFT adjustments; `inventory_transaction_id`
  is never set, and there is no row→draft link. Cost revaluation/COGS transitions only flip status/emit events (no
  T-24/T-25 posting); landed actuals post only from a procurement bridge. Freeze these paths, measure, then re-post or
  reset with audit.
- **Over-unique cost links (new blocker):** `cogs_adjustment`, `landed_cost`, `cost_revaluation` and
  `consignment_ownership_transfer` use `UNIQUE NULLS NOT DISTINCT (tenant_id, posted_transaction_id)`, allowing only
  **one unposted document per tenant** — the same bug 0031 fixed for counts. Replace with partial unique indexes
  `WHERE posted_transaction_id IS NOT NULL` before adding uniqueness for the five ledger docs.
- **Broken writers, not just missing columns:** group-average posting fails (adapter never passes group id); allocation
  table has no writer and `reallocate` is a no-op; counts have no `qty_class`, read IN_TRANSIT and post it as ON_HAND;
  serial bin fields/IN_TRANSIT state are never written; many projections are unowned. See GAP M-08/M-10/M-17–M-20.
- **Unreconciled projections:** `inventory_balance.value_base` and `qty_backordered` are never written;
  `inventory_balance_lot.qty_committed` is not updated; balance `qty_committed` is mutated separately from
  commitments. Assign one writer/derive rule per projection and reconcile.
- **Integrity gaps (baseline @ 8058075):** current-state tables lacked FKs to item/location/status; the five ledger docs' `posted_transaction_id` was
  not unique (15/26 carrying tables lacked a unique constraint) and no posted link is an FK; `inventory_commitment_allocation` had no PK; 8 ledger document statuses had no CHECK; no
  `qty_base<>0` line check; count snapshot check was a tautology; no posted-document immutability trigger. **Baseline installed FK
  count was 261** (218 metadata + 43 migration-only; 51 targets), not 257. After Phase 2 (0033–0036): **294 core installed FKs**
  (251 metadata + 43 migration-only), 57 core partitions at Phase 2 (now 92 partitions total at 0043: 72 fixed months + 14 anchored + 6 DEFAULT; core minimum 57); see [phase2/PHASE2-EXIT.md](phase2/PHASE2-EXIT.md).
- **Metadata vs DDL drift:** `inventory_balance` declared differently in `tables.py` vs migration 0010 (generated
  `qty_available`, checks, names); old migrations compile live metadata. Use one DDL source + an installed-schema
  baseline; preserve all 43 migration-only FKs.
- **Missing support:** scheduler is a no-op; ~20 planned jobs are not registered/seeded; partition maintenance
  does not exist; ledger transaction tables are not partitioned despite the design.
- **Plan sequence (Revision 2):** Phase 0 installed baseline + effective freeze (existing flags do not cover the
  paths; narrow kill switches need code) → Phase 1 API contract hardening → Phase 2 guarded schema/integrity work
  (structural gate only; do not add immutability before repairs) → Phase 3 repair writers/rebuild derived data
  (all corrected C-01..C-21 zero; M-14/C-18 here) → Phase 4 optional selective reorganisation.
- **Second independent review (06) found additional broken paths:** T-19 WIP close cannot post and WO component
  commitments leak (M-22); the fiscal-period gate is absent (M-23); CostVersion activation creates no T-24 and
  supersede is unreachable (M-24); T-29 bin transfer, T-30 status change/hold, bootstrap distribution and standard-cost
  activation were missing from the first flow draft and are now F-19..F-22. Phase 0 baseline/freeze is widened to
  cover manufacturing/WIP, WMS/quality postings and distribution.
- **15 decisions** (D-01..D-15) are recorded in [`inventory-data-model.json`](inventory-data-model.json)
  `open_decisions` and summarised in [INVENTORY-DATA-MODEL.md](INVENTORY-DATA-MODEL.md) §10. Defaults/recommendations
  are given; none is a reason to skip non-destructive work.

## Model rules worth reviewing first

- **Stock key & bin semantics:** item/location/status/ownership/qty_class/lot/serial; bin on-hand only; optional
  bin allocation is an extension (D-06).
- **In-transit:** ledger balance `qty_class=IN_TRANSIT` vs `InventoryInTransit` projection (D-02).
- **Commitments:** `InventoryCommitment` + allocations source, `balance.qty_committed` derived (D-03).
- **Counts:** one T-20 per count vs two NetSuite adjustments (D-05); approval zero/negative guard; `CYCLE` create
  and cancel path missing (D-12).
- **Costing:** one cost-object store; seven-value method enum; all value docs through one posting service
  (D-07, D-08; see gap plan).
- **Identity/Temporal:** UUIDv7 + BIGINT tenant sequence; business date vs posting instant; no client `posting_at`;
  partition decision (D-01, D-14).

## Validation and repo state

```bash
# from /Users/jokubo/Documents/hive/scm_suite
python3 inventory-data-model/build_model.py       # regenerates JSON, ERD, entity catalogue, physical coverage
python3 inventory-data-model/validate_model.py    # validates model, coverage, API surface, ERD and deliverables
```

Result is captured in [VALIDATION.md](VALIDATION.md): **52/52 checks pass**, 86/86 tables mapped exactly once,
all 69 principal relationships resolve, the 151-edge FK appendix matches 135 entity pairs and the 43 migration-only constraints (35 cross-entity),
all entity API surface families resolve to runtime paths, count state machines match the as-built engine transition
dictionaries, and the ERD equals the generated model. This is **structural validation only** — no database was
queried and no HTTP endpoint was called. At the verification round only `inventory-data-model/` was newly added; **no
tracked files were modified then**. Implementation of Phase 0/1 has since started and does modify tracked files — see
[PHASE0-1-STATUS.md](PHASE0-1-STATUS.md). The broader `git status` also shows pre-existing untracked artefacts (`web/`, three verification folders)
that were present before this work and were not touched.

## Independent verification round — 2026-12-23

Five independent agents re-checked the pack from scratch (fresh contexts, separate reports), producing:

| Report | Focus | Result |
|---|---|---|
| [00-CONSOLIDATED.md](verification/00-CONSOLIDATED.md) | Lead synthesis; defects, fixes, residual items | see report |
| [01-api-facts.md](verification/01-api-facts.md) | Every API count/claim recomputed; reachability; contract bodies/security | 4 MAJOR + minors; corrected |
| [02-schema-model.md](verification/02-schema-model.md) | Model/attributes/FKs/relationships/state machines vs source | 6 MAJOR + minors; corrected |
| [03-gap-plan.md](verification/03-gap-plan.md) | Revision 1 gap plan against code; checks/SQL tested | 7 BLOCKER + majors; plan rewritten as Rev 2 |
| [04-netsuite.md](verification/04-netsuite.md) | Live TOC recount + semantic pages + traceability | confirms core; adds omissions + counting caveats |
| [05-completeness.md](verification/05-completeness.md) | Holistic consistency, regenerability, user asks | artifact-complete; errata listed |
| [06-data-model-flow-review.md](verification/06-data-model-flow-review.md) | Independent pre-implementation review of model + DATA-FLOWS | 0 BLOCKER, 7 MAJOR, 9 MINOR; fixes applied by lead |
| [07-review06-post-fix-recheck.md](verification/07-review06-post-fix-recheck.md) | Reviewer recheck of all review-06 fixes | **PASS: 0 BLOCKER, 0 MAJOR**, 4 minor residuals fixed |

The round changed the pack materially: Revision 2 of the gap plan replaces the unsafe reconciliation/plan steps;
installed FK count is 261 (43 migration-only), not 257; the FK appendix (114 edges / 101 pairs) is now in the JSON;
state machines carry as-built/target notes (16 machines); `CountSnapshot` target `uom_id`/`qty_class`, D-15, and the
NetSuite counting/negative-policy corrections are added. See [00-CONSOLIDATED.md](verification/00-CONSOLIDATED.md)
for what was fixed versus what remains an open decision/gate.

**Follow-up data-flow addendum (2026-12-23, 11:xx ET):** the model was complete at entity/invariant level, but the pack
lacked a full end-to-end flow specification. Added [DATA-FLOWS.md](DATA-FLOWS.md): architecture/actors, command→posting
pipeline, **F-01..F-22** flow catalogue, 8 syntax-checked Mermaid diagrams (posting, receipt, TO, count, commitment,
costing, import, standard-cost activation), read/outbox/reversal flows, flow-to-API map and as-built holes. It is target
design, not evidence the current code implements the flows. **Post-review 06 (2026-12-23):** an independent reviewer
found 0 BLOCKER, 7 MAJOR, 9 MINOR; the MAJOR/MINOR corrections are applied (added F-19..F-22; fixed auto-post, commitment
construction, API map, period gate, manufacturing/WIP and CostVersion gaps; added M-22..M-24 and C-19..C-21). See
[verification/06-data-model-flow-review.md](verification/06-data-model-flow-review.md).

**Honest scope:** static verification only — no database was queried, no HTTP calls, no production data inspected.
The “complete” verdict means complete as a **reviewable design + dated remediation plan**, not that the underlying
system is reconciled or that migrations have run.

## Work window

The first work window ran 23:00–23:26 ET on 2026-12-22 (inside the requested 11pm–1am window); the 1am stop and
8am resume reminders were removed when the goal completed. The independent verification round ran 08:24–08:55 ET on
2026-12-23. [STATUS.md](STATUS.md) holds the current checkpoint. No implementation/migration was started: the
deliverables are the design, review and remediation plan.
