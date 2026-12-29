# 00 — Independent verification consolidated report

**Date:** 2026-12-23 (America/New_York) · **Round:** post-delivery independent verification, Revision 2
**Baseline:** `/Users/jokubo/Documents/hive/scm_suite`, `main` @ `8058075` (matches `origin/master`); no database was queried; no HTTP endpoint was called
**Team:** 5 independent verifier agents + lead synthesis (fresh contexts; none authored the original model)
**Scope:** verify the findings and completeness of the `inventory-data-model/` pack, correct verified defects, publish a
final verification report.

---

## 0. Verdict

**The pack is complete as a reviewable design baseline + dated remediation plan. It is NOT a sign-off that the
underlying system is reconciled, and it is NOT ready to start migrations until decisions/owners/gates in the plan
are settled.**

- **API review:** 4 MAJOR errata found (orphaned-schema claim, contract skeleton bodies, contract security, cost-scope
  mismatch); all corrected and re-checked. No BLOCKER.
- **Data model:** 6 MAJOR errata found (installed-FK count, five state machines, a natural key, snapshot UoM, consigned
  count contradiction, relationship coverage); all corrected and re-checked. No BLOCKER.
- **Gap plan:** **7 BLOCKERs** in Revision 1 (unsafe/incomplete remediation steps); Revision 2 corrects all seven and
  was re-checked by the gap verifier: **no BLOCKER remains**. One remaining MAJOR wording item (historical detail-value
  backfill vs immutable details) was fixed after that recheck.
- **NetSuite reference:** core semantics confirmed; counting-basis caveat and material omissions added; residual
  contradictions corrected.
- **Cross-cutting completeness:** artifact-complete against the asks; all prior minor findings addressed by the lead;
  `validate_model.py` now passes **51/51** checks and the pack regenerates deterministically.

**Honest limits:** every verifier was static/read-only. No live PostgreSQL catalog, no HTTP calls, no production data
inspection, no migration execution, no independent re-audit of the *revised* plan at the byte level. The gap plan
explicitly makes installed-catalog baseline, fixture tests and reconciliation gates prerequisites before any writes.

---

## 1. Team and reports

| Report | Verifier | Scope | Initial result | Post-fix |
|---|---|---|---|---|
| [01-api-facts.md](01-api-facts.md) | api-verifier | Recompute every API count/claim, route walk, reachability, contract bodies/security | 4 MAJOR + minors | 4 MAJOR closed; minor slips fixed; recheck appended |
| [02-schema-model.md](02-schema-model.md) | schema-verifier | Tables/FKs/attributes/relationships/state machines vs source, model consistency | 6 MAJOR + minors | M-1…M-6 closed; no new major; recheck appended |
| [03-gap-plan.md](03-gap-plan.md) | gap-verifier | Every gap claim, SQL/check correctness, phase safety, missing items | **7 BLOCKER** + majors | Rev 2 fixes all 7; recheck: no BLOCKER; residual major fixed; recheck appended |
| [04-netsuite.md](04-netsuite.md) | netsuite-verifier | Live TOC recount, semantic pages, coverage/traceability | core confirmed; 1 counting caveat + omissions | fixed; recheck appended; residual contradictions fixed |
| [05-completeness.md](05-completeness.md) | completeness-verifier | Holistic consistency, regenerability, user asks | artifact-complete; 3 MAJOR + 14 minor | found fixes applied; validation re-run by lead |
| [06-data-model-flow-review.md](06-data-model-flow-review.md) | data-flow-reviewer | Second independent review: data model + new DATA-FLOWS.md before implementation | **0 BLOCKER, 7 MAJOR, 9 MINOR; CONDITIONAL GO** | MAJOR/MINOR fixes applied; see §9 |
| [07-review06-post-fix-recheck.md](07-review06-post-fix-recheck.md) | data-flow-reviewer | Targeted recheck of all review-06 fixes | **PASS: 0 BLOCKER, 0 MAJOR, 4 MINOR residuals** | 4 residual nits fixed by lead; see §9 |
| [fk_edges.json](fk_edges.json) | schema-verifier | Machine-readable installed FK extraction | 43 migration-only, 114 cross-entity edges, 101 pairs | consumed by `build_model.py`; appendix in JSON |

---

## 2. What was independently reproduced (highlights)

- API: **983 paths / 1,261 ops / 871 schemas / 30 tags**; methods 562/501/132/43/23; 647 request bodies; success codes
  200×1,060 / 201×179 / 204×15 / 202×7; contract **992 / 1,270 / 1**; 760 declared writes; 239 duplicate shapes / 478
  templates; 277 aliases / 271 shadowed / 6 reachable; 214 required / 262 optional / 284 absent idempotency; 39
  If-Match; 51 TraceabilityResponse; 304 addProps / 827 ops; 99 skeleton / 88 mounted; 11 contract-only / 2
  runtime-only; 1,252 scopes.
- Schema: **86 tables / 1,387 columns / 218 metadata FKs / 153 UQ / 152 CHECK / 137 IX / 32 migrations**; all 86 core
  tables map exactly once; 52 entities / 70 principal relationships / 26 invariants / 16 state machines; ERD 39 boxes /
  55 drawn; counts state machines set-exact vs `counts/engine.py`.
- Corrected installed-FK count: **43 migration-only FKs** (1 from 0005, 3 from 0006, 6 from 0007, 8 from 0008,
  21 from 0013, 1 from 0015, 3 from 0017) → **261 statically installed** (218 + 43), **51 FK target tables**, two
  `ON DELETE SET NULL` FKs. `verification/fk_edges.json` has 114 cross-entity edges over 101 entity pairs (35 of the
  43 migration-only are cross-entity).
- NetSuite live TOC: **274 + 615 + 418 + 376 + 146 = 1,829 anchors** excluding SCM Mobile; catalogue 1,348 (194 + 218 +
  415 + 376 + 145). Per-area row sums: 1,335 / 494 / 13; **distinct URL: 1,337 / 492 / 8**; 89 + 399 truly absent;
  WMS 7/8; 28-row traceability table; 44 page sources.
- Build determinism: running `build_model.py` in a temp copy produced byte-identical JSON / MMD / catalogue /
  coverage; validator output matched `VALIDATION.md`.

---

## 3. Verified defects and disposition

### 3.1 API review (01)

| Finding | Disposition |
|---|---|
| **M-01** “150 schemas orphaned” false: 721 directly `$ref`'d, transitive 871/871, 0 orphaned | Fixed in `research/api-review.md`: 150 are only indirectly referenced (146 depth-1, 4 depth-2); examples corrected |
| **M-02** contract skeleton bodies: 99 `x-skeleton` ops have placeholder 200 with no schema; 88 mounted; 31 mounted item-master writes have no contract requestBody | Added to `API-REVIEW.md` and `research/api-review.md`; `INVENTORY-DATA-MODEL.md` A-02 updated |
| **M-03** contract security absent on 110/1,270 ops (99 runtime-authenticated); undefined `SuperAdminToken`; only ApiKeyAuth/BearerAuth defined | Added new finding to `API-REVIEW.md`; A-11 added to model; README updated |
| **M-04** `GET /reports/stock-ledger` contract requires `reporting.cost.view`, code enforces only `reporting.read` on a cost-visible view | Added to `API-REVIEW.md`; A-11; README |
| Minors: date 152→165; source literals 26→27; 20×79 + 3×80 consignment bodies; UUID/string denominators qualified; `value_delta` not in PostingCommandIn; endpoint names; root `/openapi.json`; HEADLESS line 99 miscite; reachability vs declaration counts; hidden admin aliases; inline contract bodies | Fixed in curated review/research; exact definitions stated |
| Residual definitional counts (page-schema variants, untyped `149` including mixed union, etc.) | Documented in 01; no headline/gate affected |

### 3.2 Schema and data model (02)

| Finding | Disposition |
|---|---|
| **M-1** installed FKs 39→43, 257→261, 45→51; 2 ON DELETE SET NULL; 4 wrongly “never closed” | Fixed in model-audit, API-REVIEW, model doc; corrected closure list |
| **M-2** state machines: stock-document over-general; cogs direct post; import-batch/item-cost/commitment divergences; transfer-order notes | `stock-document` now labelled target reference for adjustment/transfer/worksheet/consignment transfer; separate `cost-revaluation`, `landed-cost`, `inventory-distribution` machines; cogs direct post removed; import-batch as-built states + target states; item-cost notes; commitment release edges/notes; transfer-order receive/close notes |
| **M-3** `ConsignmentConsumption` natural key wrong | Identity/natural = `(tenant_id, source_transfer_line_id)`; corrected unique explanation |
| **M-4** INV-13 required snapshot UoM not in entity | Added target `uom_id` to `CountSnapshot` (and to `CountLine` context); notes state as-built absence; M-01/G-10 align |
| **M-5** INV-15 vs INV-23 consigned count conflict | INV-15/23 aligned with **D-15**: counts cover OWNED ON_HAND; consigned excluded; if enabled use T-23, never T-20; zero-variance POSTED may have no txn; qty_class target added (M-17) |
| **M-6** relationship coverage only 44/101 FK pairs | Added complete **114-edge / 101-pair FK appendix** to JSON (43 migration-only; 35 cross-entity); relationships labelled selective; principal ERD unchanged; validator checks appendix; examples documented |
| Minors: #69 label, movement_direction VALUE_ONLY, in_transit enum, transaction_types list, InventoryAdjustment ownership type, natural keys, SVG freshness, installed partition caveat | Fixed or documented; recheck found no new MAJOR |

### 3.3 Gap / reorganisation plan (03)

Revision 1 blockers (all fixed in Revision 2; recheck confirmed):

| Blocker | Correction in Rev 2 |
|---|---|
| **G-01** 4 tables (`cogs_adjustment`, `landed_cost`, `cost_revaluation`, `consignment_ownership_transfer`) are over-unique on NULL posted transaction (one unposted doc per tenant); 5 ledger docs under-unique | I-02: drop/replace 4 over-unique constraints with partial unique indexes **WHERE posted_transaction_id IS NOT NULL**; add ledger partial uniques; verify installed catalog |
| **G-02** C-03 line-grain vs detail-derived balances | C-03 corrected to detail truth + line qty_class; corrected SQL included (§2.1); fixture required |
| **G-03** C-02 value false positives | C-02a qty gate on physical lines; C-02b value reported only until detail value allocation; historical detail value is a recorded exception |
| **G-04** plain `qty_base<>0` breaks value-only postings | Check allows six value-only movement classes (`COST_ONLY`, `VARIANCE`, `REVALUATION`, `COGS_ADJUST`, `LANDED_COST`, `DROP_SHIP`) |
| **G-05** migrations compile live metadata; no installed baseline | Installed-catalog snapshot; guarded idempotent ALTERs; fresh+dirty upgrade tests; preserve all 43 migration-only FKs; installed expected schema |
| **G-06** import repair cannot identify draft; retry semantics wrong | Evidence-based/heuristic repair with review queue; no auto-link; add row/import link; R-08 rewritten |
| **G-07** backfill vs append-only triggers | No UPDATE/DELETE on snapshot/detail; nullable/target fields or audited DBA window; dedupe dropped; detail value exception |
| Major additions | group-average broken (G-08/M-20); allocation no writer (G-09/M-10); commitment formula/over-release (G-10); counts qty_class/IN_TRANSIT (G-11/M-17); C-04/C-05 grain (G-12); serial bins/state (G-13/M-18); TO stage link table + C-18 (G-14/M-14); C-12/C-13/C-18 edge cases; existing weak reconcile job/tests (G-16/M-19); Phase 0 freeze needs code kill switches (G-17); Phase 2/3 gate split (G-18); RACI/decision matrix/D-15; more unowned projections; installed drift |
| Gate incoherence (M-14/C-18 unowned; Phase 2 all-zero impossible) | M-14/C-18 assigned to Phase 3; Phase 2 is structural-only; Phase 3 gate = all corrected C-01..C-18 zero + fixtures; decision→phase matrix added |

### 3.4 NetSuite reference (04)

| Finding | Disposition |
|---|---|
| Cover totals correct; 1,335/494/13 are row sums; distinct URL 1,337/492/8; “two absent” overstated; 89/399 true | Fixed in README, main §11, reference §5/§7, GAP M-13; footnote in table |
| In-transit ownership/incoterms, group-average restrictions, worksheet restrictions, full consignment matrix, landed-cost partial verification, on-order includes approved TOs | Added to reference §7 addendum and main §11; model `in_transit_ownership` note; README softened |
| “WARN for adjustments/imports” not as-built (BLOCK for all unless tenant override); guard coverage overstated; status change non-posting; custom statuses Good default/active-inactive; zone/group-average/rollup labels; 28-row/44 sources | Corrected in reference in place and §7; main §11 and README |
| Residual reference inconsistencies (401 vs 399, put-away exception, COGS at sale, etc.) | Fixed after netsuite recheck |

### 3.5 Completeness audit (05)

Artifact-complete against the request. Its notable items were fixed: stale anchors, 30→28 rows, six-dimensional→
eight-column wording, `STATUS.md` stale, absolute paths, SVG regeneration document/validation, 26→27 source literals,
R-03 core-scope clarity, M-14/C-18 phase mapping, gate split, D-15, “114 edges includes 43 migration-only” wording.

---

## 4. Changes delivered in Revision 2 (current file state)

- `inventory-data-model.json` — 52 entities, 70 principal relationships, **114-edge FK appendix** (43 migration-only),
  26 invariants (with owners; INV-15/23 aligned to D-15), **16 state machines** (as-built/target basis notes),
  enums cleaned (`VALUE_ONLY`, list-valued transaction types, in-transit status), target `uom_id`/`qty_class` on
  count snapshot/line, corrected natural keys.
- `INVENTORY-DATA-MODEL.md` — corrected FK/relationship/NetSuite/API sections, D-15, target count rules, new
  verification additions.
- `GAP-REMEDIATION-PLAN.md` — fully rewritten Revision 2 (installed baseline, corrected C-01..C-18, guarded
  migrations, append-only backfill rules, Phase 2/3 split, kill switches, RACI + decision→phase matrix, fixture
  matrix).
- `API-REVIEW.md` / `research/api-review.md` / `research/model-audit.md` / `research/netsuite-reference.md` —
  verified corrections and addenda.
- `inventory-erd.mmd` / `inventory-erd.svg` / `ENTITY-CATALOGUE.md` / `physical-coverage.md` / `VALIDATION.md` —
  regenerated; catalogues now mark target-only fields; ERD SVG content validated against the MMD.
- `build_model.py` / `validate_model.py` — FK appendix ingestion, extra validation (43/114/101 appendix, SVG content
  freshness, platform metadata, exact ERD relation count, count-engine equality); 51/51 checks.
- `README.md` / `STATUS.md` — current state, verification round, honest scope.

**At the time of this verification round, no tracked file was modified and no migration/application code or database was changed.** Phase 0/1 implementation began later (see [../PHASE0-1-STATUS.md](../PHASE0-1-STATUS.md)).

---

## 5. Residual limitations and open decisions (not hidden)

1. **No DB evidence.** Row counts, duplicates, orphans, drift, import damage and whether specific constraints are
   actually installed remain unverified until the Phase 0 installed-catalog baseline/backup runs.
2. **Gap plan is not executed.** All corrections are design; execution needs DBA/data, release/rollback, finance and
   security owners (roles in Rev 2 RACI) and a decision meeting. D-01..D-15 are open; D-02/03/04/05/07/12/15 gate
   Phase 3.
3. **No independent re-audit of the final revised pack at byte level.** API, schema, gap and NetSuite verifiers
   performed targeted post-fix rechecks; completeness audit was before the last edits. Lead re-ran
   build/validate/regeneration and checked links/tables; a fresh end-to-end audit could still find wording nits.
4. **Definitional/minor items remain in individual reports** (e.g. “149 any-untyped” includes a mixed union;
   page-schema variant count; some labels are target references). None changes a headline number or gate.
5. **Historical data may be unrecoverable:** costed receipt detail values are 0; ambiguous import→draft links; detail
   duplicates; old snapshot revisions. Plan records these as explicit exceptions/review queues, not silent fixes.
6. **NetSuite source coverage:** re-crawl/disposition of live-only topics still pending; the brief remains grounded in
   verified pages, not a claim of exhaustive parity. Landed-cost semantics are only partially verified.
7. **No production migration, no load/security/auth-bypass test, no SDK generation** was run in this verification.

---

## 6. Artifact hashes at time of report (SHA-256 prefix)

| File | Prefix |
|---|---|
| `inventory-data-model.json` | `e59351935113` |
| `INVENTORY-DATA-MODEL.md` | `1d776ce7304f` (may differ by below edits) |
| `README.md` | `cc0565c6930e` |
| `GAP-REMEDIATION-PLAN.md` | `f1e15135c32b` |
| `API-REVIEW.md` | `d5842803109f` |
| `inventory-erd.mmd` | `79c45d69b00c` |
| `validate_model.py` | `ca400db80ad7` |

Hashes were captured before the last post-recheck wording edits; use `sha256sum` for the final byte state. The
authoritative freshness result is `python3 inventory-data-model/validate_model.py` → **51/51 PASS**.

---

## 7. Final recommendation

**Approve the pack as the review baseline and approve Revision 2 as the plan to execute after decisions and the
Phase 0 baseline.** Do not begin migrations or data repair directly from the original findings; use Rev 2.
Start with: installed-schema snapshot + backup → corrected baseline → narrow kill switches → Phase 1 contract fixes →
Phase 2 guarded structural work → Phase 3 writers/rebuild → reassess Phase 4.

---

## 8. Addendum — data-flow completeness (2026-12-23, ~11:20 ET)

The original verification round answered “is the **model** complete?” It did not fully answer “is the **data flow**
complete?” The model had the normative posting spine (§6) and cost flow (§6.5), but no end-to-end flow catalogue,
sequence diagrams for transfer/count/commitment/cost/import, event/outbox/read/reversal flow specification, or
flow-to-API map. That was a real gap for implementation.

**Added:** [DATA-FLOWS.md](../DATA-FLOWS.md) — F-01..F-18, 7 syntax-checked Mermaid diagrams, flow-to-runtime-API map,
as-built holes mapped to GAP ids, flow-level acceptance, residual decisions. **Model + data flow were then both complete
for that scoped first pass**; the second review (06, §9) found four missing flows and other defects, now corrected to
F-01..F-22 / 8 diagrams. The model's 51/51 structural pass is unchanged and does not measure runtime execution of these
flows. No code, migration or DB action was taken.

---

## 9. Second independent review before implementation (06) — findings and lead corrections

A fresh reviewer (`data-flow-reviewer`, report [06-data-model-flow-review.md](06-data-model-flow-review.md)) was sent
to re-check the **model + the new data-flow work** before implementation. Verdict: **CONDITIONAL GO for Phase 0/1,
0 BLOCKER, 7 MAJOR, 9 MINOR**; model complete enough, data flow directionally right but not yet a frozen
implementation spec. Lead corrections applied:

| Review finding | Correction applied |
|---|---|
| **MAJ-1** T-29 bin transfer, T-30 status change/hold, bootstrap distribution, CostVersion/StandardCost flow missing; T-14 has no command writer | Added **F-19** bin transfer/putaway/replenishment, **F-20** status change/quality hold, **F-21** bootstrap distribution, **F-22** standard cost version. Added them to flow/API map, gaps and acceptance. Marked T-14 facade-only (no command surface); T-28 family `/special-order-links/{id}/fulfil` added |
| **MAJ-2** F-12 understates manufacturing/WIP: T-19 close cannot post; WO commitments leak; T-15..T-18 events not emitted; no GAP workstream | Added **M-22** + Phase 3 workstream + C-19; corrected F-12, WO control row and F-12 event claims; baseline/freeze scope widened |
| **MAJ-3** Count approve auto-posts by default, contradicting "post separate step" | Updated F-09, control row, §3.3 diagram and acceptance: `counts.post_on_approve=true` default makes `/approve` return POSTED; separate `/post` only when disabled; D-12 decision/tests |
| **MAJ-4** Commitment diagram invented `FULFILLED/RELEASED→ACTIVE`; reallocate cannot reopen | Replaced diagram with the actual as-built machine; dotted edges explicitly labelled as release anomalies; no invented reopen; §3.4 target formula now explicit |
| **MAJ-5** API map: `/vendor-bill-variances` nonexistent; missing T-28/T-14/worksheet command families | Corrected to `/vendor-bills` (+`/{id}/variances`), `/inventory-worksheets`, `/special-order-links/{id}/fulfil`; T-14 marked no command surface; bin/status/distribution/cost-version families added |
| **MAJ-6** Fiscal-period gate (INV-14) absent and unreported | Added **M-23** + Phase 3 workstream + C-20; F-16/§1.3/control row now mark gate target-only; Phase 0 baseline includes unwritten period/backdate columns |
| **MAJ-7** CostVersion activation omitted; no T-24; ACTIVE→SUPERSEDED unreachable | Added **F-22**, **M-24**, C-21; corrected cost-version machine and CostVersion notes to as-built vs target; Phase 3 workstream |
| **MIN-1** qty_committed formula omitted released/fulfilled | Target formula now explicit: Σ(qty_committed−qty_fulfilled−released_qty) over ACTIVE/PARTIALLY_FULFILLED; updated INV-06, INV-21, §5.5, §6.2, C-06 and flow |
| **MIN-2** "direct landed post only flips status" was wrong (it allocates + emits) | Corrected F-03, §3.1 and gap table: allocations/events but no T-26/T-27 or cost journal |
| **MIN-3** Event names wrong for F-11/F-12/F-14 | Corrected to emitters (`inventory.fulfilled/issued/returned/value.posted`, `dropship.fulfilled`, `cost.revaluation.posted`/`cost.adjustment.posted`); manufacturing events marked target-only |
| **MIN-4** Per-domain rows sum 87 vs 86 | DocumentLink row footnoted as outside 86-table core coverage; 51 core entities / 86 tables; 52nd entity = DocumentLink |
| **MIN-5** "Entities" column mixed boundary docs/physical tables | Renamed to "Primary documents / tables" with boundary/physical footnotes |
| **MIN-6** "consumption no FK?" unresolved | Replaced with actual residuals: consumption FKs exist; transfer line lacks lot/status/serial-array FKs; consumption not append-only |
| **MIN-7** `SUSPENDED→ACTIVE` listed but guard rejects | Consignment machine updated: basis as-built guard + target reactivate; DRAFT→SUSPENDED and SUSPENDED→DRAFT guard paths noted; reactivate labelled target |
| **MIN-8** F-05/F-06/F-07 post guard holes omitted | Added post accepts DRAFT/no state guard, no `/approve` route, to rows, gaps and acceptance |
| **MIN-9** "complete" unqualified | Qualifies F-01..F-22 as target design; remaining implementation gaps tracked by M-22..M-24; Phase 0/1 conditional |

**Post-fix status:** The seven MAJOR findings and all nine MINOR findings have lead-applied corrections in the documents;
the reviewer's own report remains a snapshot of the pre-fix state. A targeted recheck by the same reviewer was completed
— [07-review06-post-fix-recheck.md](07-review06-post-fix-recheck.md): **PASS, 0 BLOCKER, 0 MAJOR**, all 7 MAJOR + 9
MINOR substantively fixed, four new MINOR residuals (R-1..R-4) fixed immediately by the lead:

- **R-1:** F-21 now cites model §5.2 (not INV-08, which is serial uniqueness) for the no-UNALLOCATED rule.
- **R-2:** T-29 lot/serial preservation now marked target-only; as-built putaway drops `serial_ids` and replenishment
  carries neither lot nor serial.
- **R-3:** M-23 corrected: `fiscal_period_id` also exists on costing tables, but is never written/checked on any path.
- **R-4:** F-20 map uses the real table name `quality.inspection`.

Validator remains **51/51 PASS**; all 8 Mermaid diagrams parse; 30/30 T-codes and 35/35 §4 path tokens verified by the
reviewer. No DB/HTTP/migration/code actions were taken. Phase 0/1 **conditional GO stands**.
