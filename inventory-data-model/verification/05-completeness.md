# 05 — Cross-cutting completeness and consistency audit

**Task:** task-9 · **Verifier:** completeness-verifier (independent; did not author or edit the pack) · **Audit window:** 2026-12-23, 08:24–08:36 ET
**Baseline:** `main` @ `8058075` — `HEAD` = `main` = `origin/master` = `8058075e2d874fe2899c1b868fc09b8c79e3ddf7`; working tree has no tracked modifications.
**State audited:** the pack after the 08:28–08:29 ET correction round (posted-transaction uniqueness, NetSuite arithmetic, state machines, field corrections). Key files were unchanged 08:29 → 08:36 ET. SHA-256 prefixes at audit time: `README` e6dca5435b2b · `INVENTORY-DATA-MODEL` 2f69b8332c18 · `GAP-REMEDIATION-PLAN` 4dd3bf55f585 · `API-REVIEW` 7e9d46563eab · `research/model-audit` e3b6bc960942 · `research/api-review` c8c7e1853404 · `research/netsuite-reference` 489770d132da · `build_model.py` f9f8929dd9a2 · `validate_model.py` d8e298bef8f9 · `inventory-data-model.json` 5fc99feccd71 · `inventory-erd.mmd` 756e7ed73f85 · `inventory-erd.svg` 05671771c0b6 · `STATUS` d3903c2691bd · `VALIDATION` 6ae3dc476492.
**Peer reports available while writing:** `verification/04-netsuite.md` only; 01–03 had not landed by 08:36 ET and were not relied on. Nothing here blocks on them.
**Method:** read every deliverable, research note and script; recomputed counts from `deployment/runtime.openapi.json`, `contracts/openapi/openapi.json`, SQLAlchemy metadata, migrations and source; ran `validate_model.py` read-only; rebuilt into a `/tmp` copy and compared bytes; parsed the Mermaid/SVG; checked every Markdown table, relative link and `file#Lx-Ly` anchor. No database, HTTP endpoint, migration or tracked file was touched. The only file written is this one.
**Limits:** no live NetSuite fetch (deferred to 04) and no DB/HTTP execution. 01–03 findings are outside this file.

---

## 1. Verdict

**Artifact completeness vs the user's ask: YES.** All four asks are covered — pull/API review, logical + physical data model, NetSuite reference double-check, and a missing-data/reorganisation plan — plus a machine-readable model, ERD source/render, entity catalogue, reproducible validation and an as-built audit trail. 13 authored top-level files + 3 research notes are present and non-empty; `inventory-data-model.json` parses; every 86 physical table maps once.

**Correctness at this snapshot: substantially verified, no BLOCKER, but not yet final-clean.** I recomputed the headline counts and the large API/schema statistics; they hold. The 08:28 uniqueness correction is now consistent in README, API-REVIEW, INVENTORY (A-10/G-03/G-09), research/model-audit and the rebuilt JSON. `build_model.py` reproduces 4 artifacts byte-for-byte, and `validate_model.py` is 47/47 and byte-identical to `VALIDATION.md`.

**Explicit readiness verdict: ready for review as a draft, NOT ready to sign off / start implementation.** No BLOCKER. Remaining before sign-off: **3 MAJOR** (follow-on plan phase/gate mapping; NetSuite coverage headline; NetSuite reference omissions/as-built nuance, the latter largely documented in 04) and **14 MINOR** corrections, most of them one-line text fixes. The core model, ERD, JSON, API evidence and gap *content* are sound enough for a reviewer to start now; the pack should not be labelled final until §5 below is closed.

What would change the verdict to clean: close MAJ-1/MAJ-2/MAJ-3 (text/plan edits only), carry 04's D-1 footnote and D-2..D-7 corrections into the top-level docs, fix the MINOR items, then re-run `build_model.py` + `validate_model.py` and confirm `git status` still shows no tracked change.

---

## 2. Checklist (evidence and verdict)

| # | Check | Result | Evidence |
|---|---|---|---|
| 1 | All requested artifacts exist and are non-empty | **PASS** | README, INVENTORY-DATA-MODEL, ENTITY-CATALOGUE, API-REVIEW, GAP-REMEDIATION-PLAN, JSON, ERD `.mmd`/`.svg`, physical-coverage, VALIDATION, STATUS, `build_model.py`, `validate_model.py` + 3 research notes (16 files), plus `verification/`. No `__pycache__`, `.DS_Store`, cache dirs or stray files in the pack. |
| 2 | "Pull main + review APIs" | **PASS** | `HEAD`=`main`=`origin/master`=`8058075`; clean tracked tree. API-REVIEW.md (160 lines) + research/api-review.md (280 lines) + route-order import evidence; runtime/contract/route/DTO facts cited to source. |
| 3 | "Create a data model" | **PASS** | 52 entities / 10 domains / 70 relationships / 26 invariants / 13 state machines / 21 enum blocks / 14 decisions; 86-table coverage; catalogue has 52 `###` sections. |
| 4 | "ERD" | **PASS (minor gaps)** | `inventory-erd.mmd`: 39 entity boxes, 55 drawn relations, 176 attribute lines; validator's expected relation count 55 = relations whose endpoints are not among the 13 documented supporting entities; 15 relationships omitted, all incident to those entities. SVG string-content check: 39 entity names, 176 attribute names, 55 edge labels, no extra labels (only HTML `&lt;=` escaping differs). No script/version to regenerate the SVG (MIN-05); 13 supporting entities are JSON/catalogue-only, and the rendered SVG is 8,540×1,323 px (MIN-11). |
| 5 | "NetSuite reference double-check" | **PASS with caveats** | 44 numbered live sources; 28-row traceability table; per-area counts reproduce exactly; core semantics independently confirmed by 04. **Per-area vs unique-URL caveat** and material omissions remain — see MAJ-2 and 04 D-1..D-10. |
| 6 | "Missing-data / reorganisation plan" | **PASS with 1 MAJOR** | 16 missing-data items (M-01..M-16), 8 false-state repairs (R-01..R-08), 10 constraint items (I-01..I-10), 18 checks (C-01..C-18), 4 phases, RACI, acceptance criteria. Phase/gate coherence has one MAJOR gap — see MAJ-1. |
| 7 | Headline model counts 52 / 10 / 86 / 70 / 26 / 13 / 14 | **PASS** | JSON meta = actual: entities 52, domains 10 (7+4+3+3+6+7+5+13+3+1), relationships 70, invariants 26 (INV-01..26), state machines 13, decisions 14 (D-01..D-14), coverage 86. README/STATUS/INVENTORY/API-REVIEW/VALIDATION all agree. |
| 8 | ERD 39 boxes / 55 drawn / 70 JSON | **PASS** | Parsed mmd: 39 blocks, 55 relations, 176 attributes; 52−13=39; 70−15=55. Validator checks relation count and excluded-entity set. README/INVENTORY/STATUS/README-table all say 39/55/70. |
| 9 | 47 checks | **PASS** | Live run: PASS 47/47, 0 failed; output byte-identical to `VALIDATION.md`; table has 47 rows. |
| 10 | 1,829 / 1,348 / 1,335 / 494 / 13 (and 274+615+418+376+146, 194+218+415+376+145) | **PASS as per-area sums; caveat** | Arithmetic: 1,829 and 1,348 exact; 185+214+415+376+145=1,335; 89+401+3+0+1=494; 9+4=13. But 1,335/494/13 and "89/401 absent from the catalogue" are per-area counts, not unique-URL totals (04: unique 1,337/492/8; 399 truly absent from Inventory, 2 filed under Item). See MAJ-2. |
| 11 | API counts 983/1,261/871/30, 992/1,270/1, 760 writes, 214/262/284, 39 If-Match | **PASS (recomputed)** | Runtime: 983 paths, 1,261 ops (562/501/132/43/23), 871 schemas, 30 tags; contract 992/1,270/1; 647 bodies, 489 required; 1,254 ops under `/api/v1`; success 1,060/179/15/7. Writes 760 = 214 required + 262 optional + 284 none; 39 If-Match all optional; 0 deprecated. |
| 12 | 239 shapes / 478 templates / 277 aliases / 271 shadowed / 0 deprecated | **PASS (counts); shadowing from research** | Recomputed 744 shapes, 239 duplicated shapes, 478 templates, max multiplicity 2, 0 deprecated; 205 `*_canonical` operationIds. 277/271/6-reachable and the tag breakdown are research-computed and not independently re-walked here (01's remit); arithmetic 205+67+4+1=277, 204+67=271, 6 reachable hold. |
| 13 | 51 TraceabilityResponse; 115 / 280 / 112 / 167; 149; 419 / 870; 304 / 827 | **PASS (recomputed)** | 51 operations return `TraceabilityResponse`; 115 loose direct-`$ref` request schemas cover 280 write ops; 112 have ≥70 props covering 167; 115 all-untyped schemas hold 12,269 props and 149 schemas contain a `{}` / null property; 419 of 870 object schemas declare no required; 304 `additionalProperties:true`, 827 operations return one. |
| 14 | As-built 86 tables / 1,387 cols / 218 FK / 153 UQ / 152 CK / 137 IX / 32 revisions | **PASS (recomputed)** | Metadata: 86 tables (item_master 21, traceability 4+3, inventory_ledger 22, costing 25, counts 6, consigned 5), 1,387 cols, 218 FK constraints, 153 UQ, 152 CHECK, 137 indexes, 116 numeric, 86/86 tenant_id; 32 migration files, single head `0032_currency_global_writes`. 39 migration-only FKs spot-checked at 0007 (6), 0008 (8), 0015 (1), 0017 (3); 0013's 21 not individually re-enumerated. |
| 15 | Seam counts 82 tables / 166 FKs / 10 targets / 15+11 posted / 12 serial_ids / 8 non-FK lot_id | **PASS (recomputed)** | 82 boundary tables carry 166 composite FKs into 10 core targets (54/43/22/18/10/8/4/3/2/2); 15 boundary + 11 core carry `posted_transaction_id` = 26. Non-FK `lot_id`: 8 boundary (procurement 2, quality 2, replenishment 1, wms 3) — the other 8 boundary `lot_id` tables (manufacturing 4, wms 4) are FKs, so 16 total is not a contradiction. 12 boundary `serial_ids` arrays. 26 ledger-posting `source_doc_type` literals (see MIN-09 for the raw-scan nuance). |
| 16 | Posted-transaction uniqueness (corrected) | **PASS with one wording nit** | 26 carrying tables: 15 lack a unique constraint (5 ledger docs + 6 procurement + 3 manufacturing + 1 costing line); 11 have one (3 costing headers, counts partial index, consignment, WIP partial index, 5 WMS). README/API-REVIEW/INVENTORY A-10+G-03/G-09, GAP I-02, model-audit row 7, build_model and rebuilt JSON agree. R-03's "only 4 unique constraints + count partial index" is the core-scoped count and is correct there; add "in core" for clarity (MIN-13). |
| 17 | Prior-review fixes (1)–(9) | **PASS (one partial)** | See §3: all nine spot-checked; item 3 (M-14/C-18) is present but not placed in any phase/gate (MAJ-1). |
| 18 | State machines vs code | **PASS for counts; target-vs-as-built clarity gap** | Validator compares `inventory-count`/`count-line`/`count-plan` to `counts/engine.py` dicts — 47/47. TransferOrder = 3 separate machines with as-built notes; CogsAdjustment has its own machine without VOID and a note; InventoryInTransit notes say RECEIVED is never written; M-16 present. `stock-document` is a target machine and its notes are empty (MIN-12). |
| 19 | Tables render correctly | **PASS** | All 11 Markdown files, every pipe table: consistent unescaped pipe counts and a separator row; no ragged tables. |
| 20 | Relative links and anchors | **PASS except 1 stale line anchor** | Every relative link resolves to an existing file whose length covers the anchor. One stale semantic anchor: API-REVIEW line 142 → `INVENTORY-DATA-MODEL.md#L489-L510`; §10 is at 513–532 and 489–510 is the end of §9. 16 `file#Lx-Ly` link instances (13 unique targets) checked: 12 unique targets correct, 1 stale. See MIN-02. |
| 21 | build reproducibility | **PASS** | Copied pack to `/tmp`, ran `PYTHONPATH=<repo> python3 build_model.py`: exit 0; JSON, `inventory-erd.mmd`, ENTITY-CATALOGUE.md, physical-coverage.md **byte-identical** to committed. `validate_model.py` re-run: 47/47, report byte-identical to VALIDATION.md; no files written. |
| 22 | Validator checks what is claimed | **PASS for its stated scope; limited coverage** | See §4. It does not rebuild/compare JSON, catalogue or coverage, does not inspect SVG content, and does not check API-REVIEW/GAP/STATUS numbers or the 39/55/14/10/28 claims beyond six README tokens. `VALIDATION.md` is explicit that this is structural only; 47/47 is not a content audit. MIN-10. |
| 23 | Source/migration files unmodified | **PASS** | `git status --porcelain`: only untracked `inventory-data-model/` plus pre-existing `web/` and the three verification paths; no `M`/`A`/`D`. HEAD = origin/master. |
| 24 | Hidden/stale generated artifacts | **PASS (SVG not auto-checked)** | No cache/hidden files in the pack before verification. `inventory-erd.svg` mtime 23:22 precedes `mmd` 23:25 but content currently matches the mmd (39/176/55), so it is not stale; regeneration is manual (MIN-05). |
| 25 | STATUS reflects current state | **FAIL (minor)** | STATUS still says COMPLETE 23:26 ET, "no 8am resume is needed", "completed 23:24 ET", and omits the 08:28 correction round and `verification/`. See MIN-04. |
| 26 | Assumptions / non-goals | **PARTIAL (minor)** | Conventions and scope are scattered through §2/§4/§6.5, but there is no consolidated "assumptions and non-goals" block (single base currency per tenant, no FX revaluation in Phase 1, no multi-book/intercompany, PostgreSQL+RLS, no hard delete). MIN-07. |
| 27 | Decisions owned | **OPEN (by design)** | D-01..D-14 have question + recommendation but no owner/due date; RACI is role-level and "proposed". The plan itself makes owner/date a Phase 0 exit gate. MIN-07. |
| 28 | Claims evidenced / no overstatement | **PASS with listed exceptions** | Exceptions: NetSuite row-sum headline (MAJ-2) and omissions (MAJ-3); 30-row count (MIN-01); "six-dimensional" (MIN-03); "~20 planned jobs" traced to the prior audit's upper bound (not recomputed here); 26-literal qualifier (MIN-09); "all entity API surface families" wording (MIN-10). |

---

## 3. Prior independent-review findings — spot-check

From the lead's list (resolved items), verified independently in the current artifacts:

| # | Prior finding | Status | Evidence |
|---|---|---|---|
| 1 | Count/plan/line machines exact mirrors of `counts/engine.py`, validator compares | **PASS** | `validate_model.py:132-144` compares `counts/engine.py` `COUNT_TRANSITIONS`/`LINE_TRANSITIONS`/`PLAN_TRANSITIONS`; run passes. JSON `inventory-count` (18 transitions), `count-line` (8), `count-plan` (4). |
| 2 | TransferOrder split into status / fulfilment-status / receipt-status with as-built notes | **PASS** | 3 JSON machines, 8/3/6 transitions, each with as-built notes ("header never writes PARTIALLY_…", "only PENDING→FULFILLED", "only PENDING→PARTIALLY_RECEIVED and CLOSED; RECEIVED never written"). |
| 3 | TransferOrder→Transaction via source_doc_id; M-14 + C-18 added | **PASS (artifact) / PARTIAL (plan)** | Relationship present: `TransferOrder -> InventoryTransaction`, `via = source_doc_type='TRANSFER_ORDER' + source_doc_id (not posted_transaction_id)`, meaning "emits T-10/T-11 transactions; stage links not persisted as built". M-14 and C-18 exist. Neither is referenced by any phase workstream or exit gate; Phase 2 gate says C-01..C-17 (MAJ-1). |
| 4 | C-03 SQL includes all qty_class; C-05 note | **PASS** | C-03 CTE groups by `qty_class` and joins with `IS NOT DISTINCT FROM`; pass condition says compare all qty_class incl. IN_TRANSIT. C-05 explains lot table has no qty_class and the as-built writer folds IN_TRANSIT; compare across qty_class. (SQL correctness is 03's remit; no syntax/correctness claim here.) |
| 5 | NetSuite arithmetic corrected | **PASS per-area; caveat** | All five per-area rows and totals reproduce; 1,829 and 1,348 sums correct. Unique-URL reconciliation and "two absent" are still overstated (MAJ-2). |
| 6 | 70 relationships / 55 drawn / 39 boxes; added Location/UoM→Line and Bin/Status/Lot/Serial→Detail; DocumentLink isolated-box rationale | **PASS** | mmd 39/55; 176 attrs; validator 55 expected; 13 supporting entities excluded with 15 incident rels omitted. Added relations present (`Location→Line`, `UoM→Line`, `Bin/Status/Lot/Serial→Detail`). DocumentLink has no relationships and the rationale is in INVENTORY §5.10 (lines 297–302). |
| 7 | Validator scope/limitations, platform metadata check, exact ERD relation count | **PASS** | Platform `document_link` metadata check at `validate_model.py:159-168`; exact relation count at 195–200; scope/limitations in VALIDATION lines 12 and 259–263; 47/47. Limitations noted in MIN-10. |
| 8 | Field corrections (integer sequences, source_line_ref on line, approval_request_id derived, worksheet ownership/uom → M-15, consignment_agreement_id) + M-16 | **PASS** | JSON: `ledger_sequence: integer` (InventoryTransaction); `reason_code_id / source_line_ref` on line; InventoryCount note "approval_request_id is a derived API field … not an inventory column"; InventoryWorksheet notes "lacks ownership and uom_id … (M-15)"; ConsignmentOwnershipTransfer first attr `consignment_agreement_id`; M-16 present and InventoryInTransit note updated. |
| 9 | 13 machines incl. `cogs-adjustment` (no VOID); status/acceptance updated | **PASS** | 13 machines counted; `cogs-adjustment` states DRAFT/PENDING_APPROVAL/APPROVED/POSTED/REVERSED (no VOID) with note on DB check / missing `/void`; stock-document machine excludes CogsAdjustment. Narrative §6.3 does not list the cogs machine (MIN-12). |

---

## 4. Validator capability vs claims, determinism, regenerability

**What is real.** `build_model.py` → JSON + mmd + catalogue + physical coverage, deterministic and byte-identical in a `/tmp` copy; it validates internally before writing. `validate_model.py` is read-only unless `--write-report`; it checks JSON structure/counts/domains/relationships/invariants/state-machine resolution, the three count machines vs the live engine dicts, 86/86 coverage vs importing the SQLAlchemy metadata, one-to-one mapping, platform `document_link` columns, API-surface patterns against the 983-path runtime doc, ERD-vs-`build_model.build_erd()` equality and the expected 55 relations, SVG well-formedness, deliverable presence and six README tokens. Live run: **47/47**, byte-identical to VALIDATION.md. Claims in README/VALIDATION match this.

**What it does not cover (honest in VALIDATION, but a residual risk).**
- No regeneration diff for JSON / catalogue / physical coverage — only the ERD is compared to `build_model`. They happen to be in sync now (verified by my `/tmp` rebuild), but stale JSON would not fail the validator.
- No SVG content check (only XML well-formedness). I verified content independently; the validator would not catch a stale SVG.
- No checks of API-REVIEW, research-note or GAP numbers, nor README's 39/55/14/10/28/1,368 claims; README consistency is six substring tokens (`52 logical entities`, `86 physical`, `26 invariants`, `70 named relationships`, `13 state machines`, `1,829`). The posted-txn, 30-row and anchor errors coexisted with 47/47.
- "All entity API surface families resolve" is a soft regex match: 98 surface strings (96 distinct), 1 skipped (`CommitmentAllocation`: "not exposed: internal only"), 97 checked; one surface is `/api/v1/items/{item_id}/*` so any descendant matches; method/existence of the intended operation is not checked. Wording should be "97 exposed surface patterns resolve (soft)".
- Deliverable-presence list omits `VALIDATION.md` and `STATUS.md` (14 expected files, 16 present).
- No behavioural proof: no DB/HTTP; as stated. Counts are declaration counts; migration-only FKs and DDL drift are not executed.

**Regeneration:** `inventory-erd.svg` is not generated by `build_model.py`; there is no `mmdc`/mermaid version, command, config or script in the pack. The SVG timestamp (23:22) predates the mmd (23:25), so a reader cannot tell from the pack whether it is current; manual content check says it is. Add the exact render command/version to the README/VALIDATION or make the build regenerate it (MIN-05).

---

## 5. Defects, ranked

Severity: **BLOCKER** = cannot be used/reviewed until fixed; **MAJOR** = material evidence or plan defect a reviewer/implementer would act on wrongly; **MINOR** = clarity/consistency/portability, no change to conclusions.

### BLOCKER
None.

### MAJOR

**MAJ-1 — GAP plan: M-14/C-18 is unowned by any phase, and Phase 2's exit gate requires checks that only Phase 3 repairs.**
- Evidence: `M-14` appears only at `GAP-REMEDIATION-PLAN.md:65` (table) and in `C-18` at `:167`; no phase workstream names stage links, and no exit gate mentions C-18. Phase 2 exit (`:235`) says **"all checks C-01..C-17 zero"** (C-18 excluded), while acceptance §8.2 (`:337`) says **"all §4 checks zero"** (C-18 included) — the two gates disagree.
- The same Phase 2 gate is unachievable as sequenced: `C-12` (imports: 0 POSTED without transaction) is repaired in Phase 3 "Imports" (`:242`); `C-13` includes the count "negative/zero guard" that Phase 3 "Counts" adds (`:246`); `C-06/C-09` are Phase 3 "Transfers/commitments" (`:248`); `C-11`'s posted-link repair (R-03) has no explicit phase step either — Phase 2 only says add unique indexes "after confirming duplicates". A team cannot exit Phase 2 with those at zero unless Phases 2 and 3 are reordered/merged.
- Fix: assign M-14/C-18 to Phase 2 (stage columns/backfill, "after links exist") or Phase 3 ("Transfers/commitments"); make the Phase 2 gate list only checks attainable after Phase 2 (e.g. structural/identity/orphan/partition checks); move the all-reconcile-zero gate to Phase 3; make §8.2 reference "all §4 checks after Phase 3". Also give C-18 a deterministic pass rule (it currently says "0 missing/ambiguous; before links exist, treat as review queue", neither zero nor "investigate"). Consider naming M-16's RECEIVED status in C-09 or a Phase 3 bullet too.
- Why MAJOR: the plan is the actionable deliverable for missing data; an owner following its gates would either mis-scope Phase 2 or ship M-14/C-18 unowned.

**MAJ-2 — NetSuite coverage headline is row-sum arithmetic presented as unique coverage; "89/401 absent" and "two absent" are off.**
- Top-level docs repeat **1,335 overlap / 494 live-only / 13 catalogue-only (9 Item + 4 Inventory)** with no basis note: `README.md:87-90`, `INVENTORY-DATA-MODEL.md:567-571`, `GAP-REMEDIATION-PLAN.md:64` (M-13), `research/netsuite-reference.md:221-230`. The per-area table and totals are correct as Σ-per-area (I reproduced 185+214+415+376+145=1,335; 89+401+3+0+1=494; 9+4=13).
- Per 04's independent live-TOC/unique-URL reconciliation (`verification/04-netsuite.md` §2.2, D-1): the catalogue has 1,345 distinct URLs (3 URLs duplicated across areas); two live Inventory pages (`section_4258666051`, `subsect_96151731732`) are catalogued under Item, so by unique URL the figures are **1,337 overlap / 492 live-only / 8 catalogue-only**; truly absent from the whole catalogue: Inventory **399**, not 401. "Two absent from the live TOC entirely" is also overstated (one has a same-title live replacement; 6 of 8 catalogue-only URLs moved to other SCM books).
- Also `INVENTORY §11` "the repo catalogue is 73.7% by count" is true for 1,348/1,829 but overlap coverage is 1,335/1,829 = 73.0% (1,337/1,829 = 73.1% unique); state which ratio.
- Fix: add one footnote to README/§11/M-13: "counts are per-area row comparisons; by distinct URL: 1,345 catalogue URLs, 1,337 overlap, 492 live-only, 8 catalogue-only", change "absent from the catalogue" to "absent from that area's catalogue", and apply 04's D-6 phrasing. No model change needed; the conclusion (re-crawl/disposition before claiming live completeness; 1,829 vs 1,348 totals) stands.
- Why MAJOR: it is the headline evidence for "NetSuite reference double-check" and the stated basis for the re-crawl follow-up; a reader quoting it gets non-unique totals.

**MAJ-3 — NetSuite brief is substantively accurate but incomplete as sole authority; a few repo-vs-NetSuite statements are not as-built.**
- Cross-reference: `verification/04-netsuite.md` D-2..D-5, D-7, D-10 (live, 2026-12-23). Material omissions: in-transit ownership / EXW vs DAP incoterms (changes on-hand/in-transit/GL timing; already catalogue row `iri-243` and tied to the repo `ownership_in_transit` setting); Group Average restrictions (requires Multi-Location, location group must cover item, no Inventory Adjustment Worksheet, missing locations fall back to Average); further Worksheet restrictions (inactive items excluded, 1,000-line max, LIFO/FIFO averaging loses costing history); consignment matrix (no landed cost, vendor prepayment, standalone vendor credits, etc.; purchase contracts exist) and the repo guard status is only partly supported (no worksheet guard found); landed cost is cited but allocation/actual-vs-estimated/timing semantics are never actually verified, though README claims alignment on "landed costs" and "ownership".
- `research/netsuite-reference.md` §6 item 11 / `INVENTORY §11` item 7 says the repo default is `WARN` for adjustments/imports; as-built `_negative_policy` ignores transaction type and returns `BLOCK` unless overridden, and provisioning seeds `BLOCK` (04 D-7). The GAP guidance "repo's explicit negative_inventory_policy" should not rely on the WARN default.
- §11's "the five top-level areas still match 9/9 and 12/12" conflates the two inventory books with all five (04 D-8: WMS is 7/8; only Item 9 and Inventory 12 do). Traceability "direct" labels for `group_average_balance`/`cost_rollup_run` and `zone` are loose (04 D-9).
- Fix: extend `research/netsuite-reference.md` with a short ownership/incoterms subsection, group-average and worksheet constraint bullets, completed consignment matrix, landed-cost allocation/timing summary; correct the negative-policy and 9/9/12/12 statements; fix source-list labels and wording items in 04 D-8/D-9; soften README's landed/ownership sentence until then. Index these in the README/§11.
- Why MAJOR: it is the reference half of the user's ask; the core model is not invalidated, but "double-check" cannot be called complete until these are recorded (all are documented in 04, so the review can proceed with 04 attached).

### MINOR

| ID | Where | Defect | Fix |
|---|---|---|---|
| MIN-01 | `INVENTORY-DATA-MODEL.md:538` | "30-row traceability table" — the table in `research/netsuite-reference.md` has **28 data rows** (lines 178–205). 44 page sources is correct. (Also 04 D-8.) | Say "28-row". |
| MIN-02 | `API-REVIEW.md:142` | Line anchor `INVENTORY-DATA-MODEL.md#L489-L510` is stale: §10 "Decisions needed before implementation" is at **513–532**; 489–510 is the tail of §9. The other 12 unique `file#Lx-Ly` targets (15 instances) resolve to the right sections/ranges. | Change to `#L513-L532`. |
| MIN-03 | `INVENTORY-DATA-MODEL.md:36` | "A stock position is a **six-dimensional** key" followed by an 8-column list `(tenant, item, location, inventory_status, ownership, qty_class, lot, serial)`; INV-03 names seven business dimensions. | Say "eight-column key (tenant + seven business dimensions)" or "seven-dimensional". |
| MIN-04 | `STATUS.md:3,41` and deliverables list | Stale/self-inconsistent: header says "COMPLETE … 23:26 ET", §Work-window cleanup says "completed 23:24 ET"; "no 8am resume is needed" while the 08:28 correction round and `verification/` landed 08:31–08:33; STATUS/README list deliverables without `verification/`. | Update times, add a one-line "post-review correction round 08:28 ET 12-23" + verification reports, or label STATUS as the 23:26 work-window snapshot. |
| MIN-05 | `build_model.py`, README/VALIDATION | `inventory-erd.svg` cannot be regenerated from the pack: no mermaid-cli command/version/config, not produced by `build_model.py`; validator checks only XML well-formedness. Manual check shows current content matches the mmd. | Add the exact `mmdc` command/version to README/VALIDATION (or a `build_erd_svg` step); optionally have the validator compare entity/edge labels. |
| MIN-06 | `INVENTORY-DATA-MODEL.md:4`, `README.md:139`, `research/netsuite-reference.md:211,331` | Absolute local paths `/Users/jokubo/Documents/hive/scm_suite/...`; the netsuite note also links the pre-existing untracked `verification/plan-audit-2026-12-03/REPORT.md`, which is not part of the pack. | Use repo-relative links; for the prior audit rewrite as "repo-local, untracked prior audit (not in this pack)" or drop the link. |
| MIN-07 | Whole pack | No consolidated assumptions/non-goals list; D-01..D-14 have recommendations but no owner/date, RACI is proposed role-level. (The plan's own Phase 0 exit requires owners/dates.) | Add a short "Assumptions & non-goals" section (single base currency, no FX reval Phase 1, no multi-book/intercompany, PostgreSQL/RLS, no hard delete, as-built≠target); put owner/date columns beside D-01..D-14 or state they are assigned in the decision meeting. |
| MIN-08 | `INVENTORY-DATA-MODEL.md:133-144` | §5 "Physical tables" column sums to **87** (21+4+3+3+6+13+6+25+5+1) because the Cross-cutting row includes `platform.document_link`; headline is 86 core tables. | Add a total row/footnote "86 core + 1 platform link table". |
| MIN-09 | `README.md:75`, `API-REVIEW.md:50,112,137`, `research/model-audit.md:328`, GAP M-04 | "26 `source_doc_type` literals" is exact only as **ledger-posting sources** (25 uppercase + `quality.inspection`). A raw scan of `app/modules`+`app/api` gives 28 because procurement's `vendor_bill.created` audit payload also uses `PURCHASE_ORDER` and `STANDALONE`; `app/core` adds `SALES_ORDER` in a seeded demand record. | Qualify "26 ledger-posting source types"; or say "28 literal values in app/modules+app/api (26 posted to the ledger)". |
| MIN-10 | README/VALIDATION claims vs validator | "All entity API surface families resolve" should be "97 exposed surface patterns resolve (soft check)": 98 strings / 96 distinct, 1 skipped (`not exposed`); wildcards make the match loose. Validator does not re-derive JSON/catalogue/coverage, does not check API-REVIEW/GAP/STATUS numbers, omits VALIDATION/STATUS from expected files, so 47/47 can coexist with content errors (as it did). | Reword; add a rebuild-diff check (run `build_model` into a temp dir and compare), SVG label check and a small doc-count check; keep the structural-only disclaimer prominent. |
| MIN-11 | ERD | 39/52 entities shown; 13 supporting entities and their 15 relations are absent from the drawing (documented and catalogued, JSON has all 70). Rendered preview is 8,540×1,323 px — effectively a source-zoom artifact, not a compact one-screen preview; no domain grouping. | Add a sentence to README/§12 that the ERD is the principal-entity view (full model = JSON/catalogue); optional second overview or per-domain diagrams. Not a correctness defect. |
| MIN-12 | `INVENTORY-DATA-MODEL.md:358-369`; JSON `stock-document` | The shared `stock-document` machine is a target lifecycle, not as-built: as-built distribution does DRAFT→APPROVED with no submit route (shared machine has no DRAFT→APPROVED edge); adjustments/transfers/worksheets have submit but no `/approve` route; `void_document` allows VOID from PENDING_APPROVAL, not only DRAFT/APPROVED. `stock-document` `notes` is empty although §6.3 promises "target-only states are labelled in the JSON machine notes". §6.3's list of machines also omits the 13th `cogs-adjustment` (no VOID). | Label `stock-document` target vs as-built (or add per-`applies_to` notes + as-built deltas); mention cogs-adjustment and "no VOID" in §6.3/CogsAdjustment note. |
| MIN-13 | `GAP-REMEDIATION-PLAN.md:78` | R-03's "only 4 unique constraints + count partial index" is correct for the core (4 + counts index) but now reads as contradicting I-02's 11/26 all-table count. | Add "in core" or "core tables only". |
| MIN-14 | `research/netsuite-reference.md:329` and §4 wording | The source-list label says "Catalogue-only pointers … URLs from `research/*.json`" but includes 4 URLs not in the catalogue (Creating Locations outside SCM + 3 live-only status pages); 4 more cited in §4 are also absent from the catalogue (04 D-8). Also the 04 D-8 wording fixes (Inventory Status Change non-posting, custom status wording, bin rule, "Selling … COGS ↑"). | Relabel "catalogue and live-only pointers not re-fetched"; fold in 04 D-8 wording fixes. |

Also noted, not counted as defects: `~20 planned jobs` in README is the prior audit's **upper-bound** estimate (`verification/plan-audit-2026-12-03/REPORT.md` G-16), not recomputed here — add "per prior audit (upper bound)"; `README` "three verification folders" is true but `verification/currency-global-writes/` is a folder containing one result file; `TEST_SEED`/`TEST_RECEIPT` are excluded from the 26 ledger literals.

---

## 6. What a reviewer would expect — gap review

- **ERD detail:** acceptable as a principal-entity ERD (39/52, 55/70) with rationale, but a full-model ERD or per-domain view is absent; SVG is huge and has no regeneration path. See MIN-05/MIN-11.
- **Assumptions:** no consolidated section; several Phase-1 assumptions are only implicit (no FX revaluation, tenant base currency, no multi-book/intercompany, PostgreSQL/RLS, UUIDv7 target, as-built ≠ target lifecycle). See MIN-07.
- **Unowned decisions:** D-01..D-14 are answered with recommendations but unowned/un-dated; RACI is role-level; this is deliberate ("reviewer decisions") but the plan's own Phase 0 gate asks for owners/dates. Treat as an open gate, not a model defect.
- **Claims not evidenced:** the postings/API counts are well evidenced; exceptions are the NetSuite row-sum headline (MAJ-2) and "two absent" (MAJ-2), the 30-row count (MIN-01), the `~20` jobs (prior-audit upper bound), and the "26 literal" scan scope (MIN-09). The `~257 installed FKs` and 0013's 21 FKs were not independently enumerated here (only 0007/0008/0015/0017 spot-checked); 02/03 cover schema/gap evidence.
- **Artifacts runnable:** `build_model.py` and `validate_model.py` run from the repo root as documented; 4 of 4 generated files reproduce byte-identically; `validate_model.py` is read-only. The SVG is the only non-runnable artifact. The deliverable list should say which files are generated and which are hand-maintained.
- **Outdated STATUS:** yes — see MIN-04 (also the 23:24 vs 23:26 time discrepancy and the missing 08:28–08:33 correction/verification record).
- **NetSuite completeness:** core semantics confirmed by 04; material omissions and a few as-built nuance errors remain (MAJ-3); the coverage arithmetic caveat is MAJ-2.

---

## 7. Exact remaining work before sign-off (ordered; almost all text/plan edits)

1. **GAP (MAJ-1).** Put M-14 + C-18 in a phase workstream (suggest Phase 2 after link columns exist, or Phase 3 "Transfers/commitments"); give C-18 a deterministic pass rule; change the Phase 2 exit gate to checks achievable in Phase 2 and keep "all reconciliation checks zero" for the Phase 3 exit; align §8.2 with the chosen wording; add a phase/owner for M-16's RECEIVED status if not folded into C-09.
2. **NetSuite headline (MAJ-2).** Footnote README/§11/M-13 with per-area vs unique-URL (1,345/1,337/492/8), "399 not 401 absent", "absent from that area's catalogue", and clarify the 73.7% vs 73.0/73.1% ratios; fix "two absent" per 04 D-6.
3. **NetSuite brief (MAJ-3).** Add in-transit ownership/incoterms, group-average restrictions, worksheet restrictions, consignment matrix, landed-cost allocation/timing; correct the repo negative-policy statement and 9/9/12/12 claim; apply 04 D-8/D-9/D-10; add a reference-brief addendum or README pointer to 04's D-list.
4. **One-line fixes.** 30-row → 28 (MIN-01); anchor → `#L513-L532` (MIN-02); "six-dimensional" → 8-column/7-dimension (MIN-03); R-03 "in core" (MIN-13); 26-literal/soft-surface wording (MIN-09/MIN-10); source-list label (MIN-14).
5. **STATUS (MIN-04).** Update times/state, add the correction round and `verification/` (01–05) to the deliverables, or mark as a 23:26 snapshot; remove the "no 8am resume" statement or qualify it.
6. **Reproducibility (MIN-05/MIN-10).** Document the SVG render command/version (or generate it in the build); add a rebuild-diff check + SVG label check + optional doc-count check to `validate_model.py` or a small wrapper; state that 47/47 is structural only in README too.
7. **Portability/clarity (MIN-06..MIN-08, MIN-11, MIN-12).** Make paths repo-relative; add an "Assumptions & non-goals" block and owner/date for D-01..D-14; footnote 86+1 in §5; note ERD scope/preview size; qualify the shared `stock-document` machine and add cogs-adjustment's no-VOID note to §6.3.
8. **Re-verify.** `python3 inventory-data-model/build_model.py` (expect JSON/mmd/catalogue/coverage unchanged or regenerated), `python3 inventory-data-model/validate_model.py` (47/47), table/link re-check, `git status` shows no tracked changes; update VALIDATION.md only via `--write-report`; leave 01–04 untouched.

---

## 8. Reproduction evidence (commands actually run)

```text
# baseline
git rev-parse HEAD -> 8058075e2d874fe2899c1b868fc09b8c79e3ddf7 (= main = origin/master)
git status --porcelain -> only untracked inventory-data-model/, web/, 3 verification paths
# validator (read-only)
python3 inventory-data-model/validate_model.py -> 47/47 PASS, exit 0; output == VALIDATION.md
# rebuild in /tmp (deliverables untouched)
cp -R inventory-data-model /tmp/inv-model-verify2; PYTHONPATH=<repo> python3 build_model.py
-> exit 0; JSON / mmd / ENTITY-CATALOGUE / physical-coverage byte-identical to committed
# metadata recompute
86 tables; 1,387 columns; 218 FKs; 153 UQ; 152 CK; 137 IX; 116 numeric; 86/86 tenant_id
per module: 21 / 4+3 / 22 / 25 / 6 / 5; 32 migration files; head 0032_currency_global_writes
# runtime/contract recompute
983/1,261/871/30; 992/1,270/1; 760 writes = 214+262+284; 39 If-Match; 51 TraceabilityResponse;
239/478 shapes; 115/280/112/167; 115/12,269/149; 419/870; 304/827; 1,254 under /api/v1; 0 deprecated
# ERD / SVG content
mmd: 39 entity blocks, 176 attribute lines, 55 relations; drawn 55, omitted 15 (all incident to 13 excluded entities)
svg: 39 names, 176 attribute labels, 55 edge labels (HTML escaping only diff)
# links/tables
11 Markdown files: all tables well-formed; all relative links resolve; 16 file#Lx-Ly link instances (13 unique targets) -> 12 unique correct, 1 stale (API-REVIEW:142)
# research-note facts
traceability table: 28 data rows; sources list: 44; reporting views 21, report routes 20, ReportPage ops 22;
JOB_SEEDS 57; boundary: 82 tables/166 FKs/10 targets; posted_txn 26 (15 lacking, 11 unique-enforced); lot_id 16 boundary (8 non-FK + 8 FK);
ledger source_doc_type values 26; raw app/modules+app/api scan 28; 57 job seeds matches GAP "seeded 57"
```

**Peer state at hand-off:** `verification/04-netsuite.md` present (used for MAJ-2/MAJ-3 cross-reference); 01-api-facts, 02-schema-model, 03-gap-plan not present at 08:36 ET. If those land with different findings, they take precedence for their domains; nothing here depends on them.
