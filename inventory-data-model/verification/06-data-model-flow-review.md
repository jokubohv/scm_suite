# 06 — Independent pre-implementation review: data model + data flows

**Reviewer:** `data-flow-reviewer` (independent of the pack authors; fresh context)
**Date:** 2026-12-23 (America/New_York)
**Baseline:** `/Users/jokubo/Documents/hive/scm_suite`, `main` @ `8058075` (working tree: only untracked `inventory-data-model/` + pre-existing untracked dirs)
**Scope:** static, read-only review of `README.md`, `INVENTORY-DATA-MODEL.md`, `inventory-data-model.json`,
`ENTITY-CATALOGUE.md`, `physical-coverage.md`, `VALIDATION.md`, `GAP-REMEDIATION-PLAN.md` (Revision 2),
`verification/00-CONSOLIDATED.md` (as leads only), the **new `DATA-FLOWS.md`**, and spot checks against
`app/modules/*/{service,documents,engine,tables}.py`, `app/seed/data/transaction_types.json`,
`deployment/runtime.openapi.json`, `design/ARCHITECTURE.md`, and migrations.

**Method / limits:** no database was queried, no HTTP endpoint was called, no migration was run, no code or existing
document was modified. `python3 inventory-data-model/validate_model.py` was run (read-only) → **51/51 PASS**.
`build_model.py` was **not** run (it rewrites the artefacts, outside this review's write scope). No Mermaid parser
(`mmdc`) was available: the seven diagrams were checked structurally and by reading, not machine-parsed. I did not
recompute the full API statistics, NetSuite coverage counts, ERD/SVG rendering, all 86 tables/attributes, all 70
relationships or all gap-plan SQL; those were sampled or relied on only as leads (see §6).

---

## 0. Verdict

**CONDITIONAL GO for Phase 0/1. No BLOCKER. 7 MAJOR, 9 MINOR.**

| Question | Answer |
|---|---|
| Is the **model** complete enough to start Phase 0/1? | **Yes.** All headline counts reproduce; the Revision 2 target semantics are present and consistent (CountSnapshot target UoM/qty_class, D-15/INV-15/INV-23, ConsignmentConsumption natural key, FK appendix, 15 decisions, count state machines). Residual model issues are formula/reachability/arithmetic (MIN-1, MIN-4, MIN-7, MAJ-7), not missing core entities or links. |
| Is the **data flow** complete and correct enough to start Phase 0/1? | **Directionally yes, but not yet safe to treat as a frozen implementation spec.** The spine (§1.3), the 18-flow catalogue and the as-built mapping are substantial and mostly accurate. However: two real posting families plus bootstrap distribution have no flow at all; F-12 understates a broken WIP close writer and leaked work-order commitments; one diagram invents two target transitions; the flow-to-API map has a non-existent path and omits real command families; count auto-post contradicts the flow; the fiscal-period gate is claimed but absent; and the CostVersion activation flow is undocumented and partly unreachable. |
| BLOCKER? | **None** that prevents read-only baseline, narrow kill switches, or API-contract hardening. |
| Start Phase 0/1 now? | **Yes, after the preconditions in §5.** Phase 0 should add manufacturing/WIP + WMS/quality posting families to its baseline/freeze scope; the flow-doc MAJORs should be corrected before Phase 2/3 tickets are written from `DATA-FLOWS.md`; D-01/D-07/D-08/D-15, owners and DB access must be settled as the plan already requires before their gated phases. |

The honest scope in `README.md:199-207` (target design, not evidence the code implements it) is the right framing.
The residual issue is that `verification/00-CONSOLIDATED.md:204-207` says model + data flow are "now both complete as
design baselines" without qualifying the gaps in MAJ-1/MAJ-7 (MIN-9).

---

## 1. Findings — BLOCKER

**None.**

---

## 2. Findings — MAJOR

### MAJ-1 — T-29 (bin transfer), T-30 (status change/hold) and bootstrap distribution have no end-to-end flow; T-14 has no command writer

**Severity:** MAJOR (flow coverage / "complete" claim)

**Evidence.**
- `inventory-data-model/DATA-FLOWS.md:38` explicitly lists `bin transfers (T-29), status changes (T-30), holds/quality`
  as Manufacturing/WMS/Quality boundary postings. But the F-01..F-18 catalogue (`DATA-FLOWS.md:112-131`) and §4 map
  (`DATA-FLOWS.md:346-361`) contain no T-29, T-30, "bin transfer", "status change", or distribution flow.
- These are real writers, not theoretical: `app/modules/wms/service.py:1639` posts T-29 for putaway
  (`POST /api/v1/putaway-tasks/{id}/complete`, runtime OpenAPI line 338768); `app/modules/wms/service.py:2838` posts
  T-30 for a status-change task (`POST /api/v1/status-change-tasks/{id}/complete`, runtime line 373293);
  `app/modules/quality/service.py:1059` and `:1147` post T-30 for hold and release-hold
  (`POST /api/v1/quality/inspections/{id}/hold|release-hold`, runtime line 345110).
  T-30 changes `inventory_status_id` and therefore availability/committability; T-29 moves bin positions. These are
  core stock-control facts.
- `InventoryDistribution` is a modelled document (`INVENTORY-DATA-MODEL.md:244`; entity + state machine in JSON) and
  `app/modules/inventory_ledger/documents.py:1440-1499` posts its bootstrap move as **T-09** (`:1487`) with
  `allow_unallocated=True`; no F-flow or §4 row mentions it.
- T-14 kit/group fulfilment is named in `DATA-FLOWS.md:124`, but `post_kit_fulfillment` exists only in
  `app/modules/inventory_ledger/facade.py:100-101`; a repo-wide grep finds no non-test caller (only
  `app/tests/contracts/test_fs04_provider_contract.py:56`). The F-11 "as-built gap" (`:124`) says only
  "boundary flow; ensure commitment decrement and serial/lot; drop-ship value-only and never on-hand", not that T-14
  has no producer.

**Why it matters.** The document positions itself as the end-to-end map for the core inventory. Two of the 30 posting
types and the bootstrap distribution path are therefore unmapped; an implementation team working from F-01..F-18 will
not design the WMS/quality task → ledger flow, nor the UNALLOCATED bootstrap path, and may assume kit fulfilment is
delivered. T-29/T-30 also already emit events (`inventory_ledger/service.py:69-70`) that no flow documents.

**Fix.**
1. Add flows (e.g. F-19 bin transfer, F-20 status change / quality hold, F-21 bootstrap distribution) with API
   families `/putaway-tasks/{id}/complete`, `/status-change-tasks/{id}/complete`,
   `/quality/inspections/{id}/hold|release-hold`, `/api/v1/inventory/distributions` (approve/post/reverse) and T-29/T-30/T-09 as appropriate.
2. Add them to §4 and to the acceptance list in §6.
3. State in F-11 that T-14 has no command surface (facade only) before claiming it as a delivered option, or drop it
   from the catalogue until a writer exists.

---

### MAJ-2 — F-12 understates real manufacturing/WIP breakage: T-19 close cannot post, work-order commitments are never released, manufacturing events are never emitted, and there is no GAP item or Phase 3 workstream

**Severity:** MAJOR (as-built misstatement + missing remediation)

**Evidence.**
- `inventory-data-model/DATA-FLOWS.md:125` gives F-12's as-built gap as only "boundary module; ensure
  component/assembly posting path; assembly cost values" — no GAP id. `GAP-REMEDIATION-PLAN.md` has no
  manufacturing/WIP item; its only matching statement is "Not in this plan: … new manufacturing/WMS/quality
  capability" (`:374`). This is not a new capability: it is a broken posting path and a live commitment leak.
- **T-19 WIP close cannot post.** `app/modules/manufacturing/service.py:1762-1776` calls `post_wip_close` with
  `"qty": "0.000000000001"` and `"value": str(residual)`. T-19 is in `VALUE_ONLY_POSTING_TYPES`
  (`app/modules/inventory_ledger/service.py:37-43`). `validate_command` reads only `value_base`/`value_delta`
  (`app/modules/inventory_ledger/service.py:160`), rejects any non-zero qty for value-only types (`:162-166`) and rejects `value_base == 0`
  (`:167-170`). Both branches fail before an insert. The generic `/wip-transactions/{id}/post` path also maps CLOSE to
  T-19 (`manufacturing/service.py:3447-3472`) while sending non-zero signed qty, and `create_wip_transaction` forbids
  zero qty (`app/modules/manufacturing/service.py:3416-3418`), so it cannot post either. `close_work_order` returns a 4xx for any WIP-type work order.
- **Work-order commitments are never consumed or released.** Release commits every component
  (`manufacturing/service.py:1287-1305`, `self.posting.commit` at 1303-1305). `issue_components` posts T-17 through
  `post_wip_issue` (`:1469`) and never calls `post_fulfillment`/`release_commitment`; neither `void_work_order`
  (`:1337-1355`) nor `close_work_order` (`:1723-1800`) releases commitments. `grep -n release_commitment
  app/modules/manufacturing/service.py` returns nothing. Released WOs therefore leak `inventory_balance.qty_committed`
  and understate availability, a second source of commitment drift beyond the F-10 cases.
- **Claimed events are not emitted.** `DATA-FLOWS.md:125` lists `assembly.built`, `component.consumed`, `wip.*`.
  `EVENT_BY_TYPE` has no entries for T-15..T-18 (`inventory_ledger/service.py:56-80`); the only `emit_outbox` call in
  `manufacturing/service.py` is `available_to_build.calculated` (`:2734`). Those names exist only in
  `app/modules/manufacturing/facade.py:36-42` (`EVENT_TYPES`).
- `DATA-FLOWS.md:140` also says WO void/close "release component commitments" — not true as built (and not marked
  target-only). The JSON `transfer-order-status` trigger "…raises destination on-order" has the same issue
  (`qty_on_order` has no caller; M-08); at least that one is documented elsewhere.

**Why it matters.** A WIP work order cannot be closed through either advertised path; a released WO silently holds
reservations forever; and no remediation ticket owns any of it. Phase 0 baseline/reconciliation will report drift it
has no plan to fix.

**Fix.**
1. Add a gap item (e.g. M-22) + Phase 3 workstream for manufacturing/WIP: T-19 must post qty=0 with `value_base` (or
   T-19 must be reclassified, with a decision); fix both `close_work_order` and `/wip-transactions/{id}/post`.
2. Define and implement how T-17/T-18 consume or release WO component commitments, or explicitly retire
   commit-on-release for manufacturing (and test the choice).
3. Either emit the claimed events or mark them target-only in F-12; state the current event behaviour.
4. Add F-12 fixture: release → issue → complete → close, commitment/balance reconciliation and one event assertion.

---

### MAJ-3 — Count approval auto-posts by default, contradicting the flow's "post is a separate step"

**Severity:** MAJOR (target-vs-as-built flow contradiction)

**Evidence.**
- `inventory-data-model/DATA-FLOWS.md:141`: "Count approve/reject/recount … state + approval; **post** is a separate
  step". `DATA-FLOWS.md:205-225` shows approve followed by a separate `C->>POST: post variance T-20`; the F-09 row
  (`:122`) lists approve then post.
- `app/modules/counts/service.py:120` defaults `counts.post_on_approve` to **True**
  (`post_on_approve=_bool("counts.post_on_approve", True)`); `app/modules/counts/engine.py:81` has the same default.
  `app/modules/counts/service.py:606-608` calls `post_variance(count_id)` inside `approve` and returns
  `status=POSTED`, `auto_posted=True` when the setting is on.
- The model's own `inventory-count` state machine already knows this: `inventory-data-model.json:6758` says
  `APPROVED → POSTED` trigger "post variance (T-20) or auto-post".

**Why it matters.** An implementer following `DATA-FLOWS.md` would build a two-call approve-then-post client and a
separate-step acceptance test; with the default tenant configuration the first `/approve` call already posts. It also
changes where the negative/zero approval guard has to run (`counts/service.py:563-609` currently has none before
auto-post).

**Fix.** State the `counts.post_on_approve` default in F-09, §2.1 and the §3.3 diagram (approve may return `POSTED`
with a `posted_transaction_id`), link D-12; or, if the target is strictly separate-step, change the default/setting
and record the change as a GAP/D-12 decision. Add tests for both settings.

---

### MAJ-4 — The commitment diagram invents two target transitions that are not in the model state machine and are not supported by `reallocate`

**Severity:** MAJOR (diagram semantics / model contradiction)

**Evidence.**
- `inventory-data-model/DATA-FLOWS.md:245-246` draws `FULFILLED -->|reallocate allowed| ACTIVE` and
  `RELEASED -->|reopen allowed| ACTIVE`.
- The normative `inventory-commitment` machine (`inventory-data-model.json:6889-6949`) has **no RELEASED→ACTIVE
  transition at all**. Its only FULFILLED→ACTIVE and PARTIALLY_FULFILLED→ACTIVE edges are labelled as the as-built
  release bug: `"as-built release has no status guard; remaining > 0 -> ACTIVE"` (`:6937-6940`). No target transition
  or decision D-03 text supports reopening a fulfilled/released commitment.
- `LedgerDocuments.reallocate` (`app/modules/inventory_ledger/documents.py:257-270`) only selects ACTIVE rows and
  emits `inventory.committed.changed`; it writes no status and cannot move FULFILLED/RELEASED back to ACTIVE.
- `release_commitment` computes `remaining` from the full `qty_committed` (`documents.py:187-199`), which is the C-06
  over-release bug — not a designed reopen path.

**Why it matters.** The flow diagram is a target specification; a reader could implement a reopen transition, a
commitment history rule, or a `reallocate` behaviour that does not exist in the state machine or the gap plan, and
the two artefacts would then disagree.

**Fix.** Remove the two edges (or draw them explicitly as *as-built bug* edges, not target). If reopening is genuinely
wanted, add it to the `inventory-commitment` state machine and D-03/§3.4, with an idempotent writer and tests; do not
leave it only in a Mermaid diagram.

---

### MAJ-5 — Flow-to-API map: one family does not exist, and real T-28/T-14/worksheet command surfaces are missing or vague

**Severity:** MAJOR (flow-to-API map correctness)

**Evidence.** Of the 20 explicit path tokens in the §4 table (`DATA-FLOWS.md:346-361`), 19 resolve against
`deployment/runtime.openapi.json`; one does not.
- `DATA-FLOWS.md:349` lists `/vendor-bill-variances`. `deployment/runtime.openapi.json` has **0** paths containing
  `vendor-bill-variances`. The actual variance reads are `GET /api/v1/vendor-bills/{bill_id}/variances`
  (runtime OpenAPI line 386584) and `GET /api/v1/cost-variances`.
- `DATA-FLOWS.md:357` lists only `/fulfillments` and `/returns` for the Fulfilment/return row, and T-28 is in that
  row's ledger-type list (`:124`). The only T-28 writer is
  `POST /api/v1/special-order-links/{link_id}/fulfil` (runtime line 372502;
  `app/api/routers/procurement/router.py:181`; `app/modules/procurement/service.py:4247`). It is absent from the map
  and from the F-11 trigger column (`:124`).
- T-14 is listed in the same map row with no command family anywhere; its only producer is a facade method
  (`app/modules/inventory_ledger/facade.py:100-101`).
- `DATA-FLOWS.md:352` puts "worksheets boundary" where the actual family is `/api/v1/inventory-worksheets`
  (runtime line 266887; post at 267805, plus submit/reverse/void).

**Why it matters.** The map is the implementation-facing bridge from flow to contract; a wrong family produces a 404
and a missing family hides a whole posting path from API hardening/contract work (Phase 1).

**Fix.** Correct the bill-variance family to `/vendor-bills/{id}/variances` (or `/cost-variances`), add
`/special-order-links` as the T-28 command family, add `/inventory-worksheets` explicitly, and mark T-14 "no command
surface (facade only)". Re-run the path-token check after editing.

---

### MAJ-6 — The fiscal-period posting gate (INV-14, §2.1, §1.3) is not implemented and is not listed as an as-built gap

**Severity:** MAJOR (missing control + unreported target-vs-as-built gap)

**Evidence.**
- `INVENTORY-DATA-MODEL.md:439` (INV-14): "A closed fiscal period blocks posting; backdating is allowed only in an
  open period and triggers recalculation." `DATA-FLOWS.md:142` lists "Period close / reopen … gate posting by
  `fiscal_period_id`"; `:83`, `:97` and `:101` also rely on a period gate.
- `app/modules/inventory_ledger/tables.py:90` declares `fiscal_period_id` on `inventory_transaction` — and that is
  the only place `fiscal_period` appears in the ledger module: `grep -c fiscal_period
  app/modules/inventory_ledger/service.py` = **0** and `documents.py` = **0**. The header INSERT
  (`app/modules/inventory_ledger/service.py:420-435`) does not list `fiscal_period_id`; `reverse()` uses `utc_now().date()` unconditionally
  (`app/modules/inventory_ledger/service.py:650`); `validate_command` has no period input; `is_backdated`/`backdated_original_date`/`period_shifted`
  are likewise never written (only DEFAULT false/NULL in `tables.py:95-98`). No caller sets them.
- `GAP-REMEDIATION-PLAN.md` has no item for the period gate (no M/R/I/C row and no Phase 0/1/2/3 workstream).
  `INVENTORY-DATA-MODEL.md:439` (INV-14) lists "period gate" only as *target enforcement*.

**Why it matters.** This is a gating invariant for posting/reversal and a Phase 0/1 safety assumption. Today backdated
or closed-period postings are accepted; the gap plan and reconciliation suite (C-01..C-18) will not detect it, and
the flow doc reads as if the control exists. It also means `fiscal_period_id` is another unowned projection column
(like M-08), not counted anywhere.

**Fix.** Add a gap item (e.g. M-22) and a Phase 3 item: resolve period from `transaction_date`/tenant calendar, reject
closed/locked states, write `fiscal_period_id`/backdating fields, add a reversal period test; or, if finance owns this
outside the ledger, say so explicitly in INV-14/F-16 and remove "gate posting by fiscal_period_id" from the flow's
current-state claims. Add to Phase 0 baseline inventory of unwritten ledger columns.

---

### MAJ-7 — CostVersion activation is omitted from the flows, its state machine overstates the writer, and ACTIVE→SUPERSEDED is unreachable

**Severity:** MAJOR (missing flow + target-vs-as-built state-machine error)

**Evidence.**
- `DATA-FLOWS.md` has no CostVersion / StandardCost / rollup activation flow (grep: only the "STANDARD (standard cost
  + purchase-price variance)" method bullet at `:279`); F-14 (`:127`) starts at revaluation/COGS documents.
- `inventory-data-model.json:6951-6978` (machine `cost-version`): `PLANNED → ACTIVE` trigger "approve + activate;
  **creates effective standard costs + revaluation**", and `ACTIVE → SUPERSEDED` trigger "newer version activates".
- `app/modules/costing/service.py:317-362` `activate_version`: creates `standard_cost` rows (`:331-342`), the
  `if active` supersede block (`:343-345`), then emits `standard_cost.revalued` (`:354-361`) and returns
  `revaluation_scope` (`:349-353`). It creates **no** `cost_revaluation` row and posts no T-24; no consumer of
  `standard_cost.revalued` exists (grep: only the schema declaration `app/contracts/costing/schemas.py:456`).
- `app/modules/costing/engine.py:1502-1503` raises `COST_VERSION_ACTIVE` when any ACTIVE version exists, and
  `app/modules/costing/service.py:324-327` calls it before the supersede block. So `:343-345` is unreachable: a second version can never
  activate, and no other writer sets `SUPERSEDED`. The `ACTIVE → SUPERSEDED` transition in the machine cannot happen.
- `INVENTORY-DATA-MODEL.md:444` (INV-19) says standard changes with on-hand stock "produce a T-24 revaluation through
  the one posting path"; the gap plan R-02/G-07 covers only the revaluation document's post transition, not this
  activation path.

**Why it matters.** Standard-cost revaluation is one of the main T-24 sources; as built it is not just "post flips
status" (R-02) — the activation that should create it never does, and standard costing cannot roll forward to a new
version. The state machine currently tells an implementer the opposite.

**Fix.** Add a CostVersion/StandardCost flow (approve → activate → effective standard costs → T-24 revaluation) and a
gap item; either implement supersede (allowed activation with atomic supersede of the prior ACTIVE version + T-24
revaluation) or document that one active version is permanent and remove the transition. Correct the `cost-version`
trigger text and add a two-version activation + T-24 fixture.

---

## 3. Findings — MINOR

### MIN-1 — Model state equation for `qty_committed` omits `released_qty`, contradicting the gap plan's C-06 formula

`INVENTORY-DATA-MODEL.md:352` says `InventoryBalance.qty_committed(k) = Σ active InventoryCommitment.qty_committed`
(and `inventory-data-model.json:6176`, INV-06, says "sum(active commitment quantities for its key)"). But
`release_commitment` leaves `qty_committed` unchanged and accumulates `released_qty` (`app/modules/inventory_ledger/
documents.py:187-199`), and C-06's oracle uses `Σ (qty_committed − released_qty)` for `status <> 'RELEASED'`
(`GAP-REMEDIATION-PLAN.md:112`). A reader implementing §6.2 literally overstates committed and understates available
after a partial release. The target formula is left ambiguous between "committed", "outstanding" and
"committed − released".
**Fix:** state the target formula explicitly (at minimum subtract `released_qty`, consistent with C-06 and INV-21) and
say whether FULFILLED/PARTIALLY_FULFILLED rows are included or excluded; align §6.2, INV-06 and C-06 wording.

### MIN-2 — "Direct landed-cost post only flips status" is inaccurate; it writes allocations and emits events

`DATA-FLOWS.md:116` and `:172` say direct landed `post` is a "status flip". `app/modules/costing/service.py:583-645`
(`transition_landed_cost` → POSTED) calls `e.allocate_landed_cost`, inserts `landed_cost_allocation` rows (`:629`) and
emits `landed_cost.applied` (`:631-644`). What it does **not** do is post T-26/T-27 or a `CostLedgerEntry` (the
value-only branch bypasses costing in `app/modules/inventory_ledger/service.py:394`). The JSON `landed-cost` machine note
(`inventory-data-model.json:6428-6455`) states this accurately ("allocations/events, not T-26/T-27 posting as built"),
so `DATA-FLOWS.md` is the outlier.
**Fix:** change to "allocations/events only; no ledger T-26/T-27 or cost journal entry" so a reader does not assume
allocation rows are absent.

### MIN-3 — Event names in F-11/F-12/F-14 do not match the emitters

- `DATA-FLOWS.md:127` lists `cost.adjusted`; actual events are `cost.revaluation.posted`
  (`app/modules/costing/service.py:531`) and `cost.adjustment.posted` (`:806`). No `cost.adjusted` exists in `app/`.
- `DATA-FLOWS.md:124` lists `fulfillment.posted` and `cogs.recorded`; T-12 emits `inventory.fulfilled` and
  `inventory.issued` (`inventory_ledger/service.py:65`); `fulfillment.posted` is not emitted anywhere and
  `cogs.recorded` exists only as a contract schema (`app/contracts/costing/schemas.py:442`).
- F-12's `assembly.built`/`component.consumed`/`wip.*` are not emitted (see MAJ-2).
**Fix:** replace with the actual emitter names (or explicitly mark the rows as target event vocabulary), and link event
names to the emitter table.

### MIN-4 — Per-domain table column sums to 87, not the headline 86

`INVENTORY-DATA-MODEL.md:137-146`: 21+4+3+3+6+13+6+25+5+1 = **87**. The `1` in `:146` is `platform.document_link`,
which is outside the six-schema 86-table coverage (`physical-coverage.md:59`; `inventory-data-model.json` coverage has
86 rows and no document_link). `README.md:10` says all 86 physical core tables. A reader adding the column gets 87.
**Fix:** mark DocumentLink's row as "not in the 86" (e.g. footnote "86 core tables map to 51 entities; DocumentLink is
the 52nd entity and the existing platform table"), or drop the 1 from the column.

### MIN-5 — §4 column "Primary documents (entities)" mixes 52 modelled entities with boundary docs and a physical table

`DATA-FLOWS.md:346-361` puts `ItemReceipt`, `PurchaseOrder`, `VendorBill`, `VendorCredit`, `VendorBillVariance`,
`VendorReturn`, `WorkOrder`, `AssemblyBuild`, `AssemblyUnbuild` (boundary documents, explicitly *not* modelled — see
`INVENTORY-DATA-MODEL.md:76-92`) and `ImportBatchRow` (a physical table under the `ImportBatch` entity;
`physical-coverage.md:35`, entity list in `inventory-data-model.json`) under "entities". The column header is then
wrong for at least 6 of the 14 rows (Receipt, Bill/landed, Vendor return, Fulfilment/return, Manufacturing, Import).
**Fix:** rename the column "Primary documents / tables" and add "(boundary, unmodelled)" where relevant, or keep only
the 52 entity names.

### MIN-6 — F-13's unresolved "consumption no FK? model says fixed" is answered by the schema: the FKs exist

`DATA-FLOWS.md:126` ends with "consumption no FK? model says fixed". `app/modules/consigned/tables.py:239-244` shows
`consignment_consumption` has FKs to agreement, item, location, source transfer, source transfer line and vendor bill,
plus the unique `(tenant_id, source_transfer_line_id)` (`:231-236`). The real G-08 residuals are: no append-only
trigger; transfer line lacks lot/serial-array/status FKs (`app/modules/consigned/tables.py:180-215`). Questions should not remain in a final
gap column.
**Fix:** replace with the specific residual ("transfer-line lot/status/serial FKs missing; consumption not
append-only") and cite G-08.

### MIN-7 — `consignment-agreement` state machine claims SUSPENDED→ACTIVE "reactivate"; the writer rejects it

`inventory-data-model.json:7084-7086` lists `SUSPENDED → ACTIVE` trigger "reactivate". `app/modules/consigned/service.py:404-411`
allows `"ACTIVE": {"DRAFT"}` only; a suspended agreement cannot reach ACTIVE through `activate_agreement` (the only
route, runtime `/consignment-agreements/{id}/activate`). The allowed map's extra `DRAFT: {SUSPENDED}` is also
unexposed. This was not caught by the prior schema pass (it checked `version_transition` maps, not the service guard).
**Fix:** either allow `SUSPENDED → ACTIVE` in `_transition_agreement` (and test it), or change the machine to match the
implemented behaviour; remove/target-label the dead `SUSPENDED → DRAFT` path.

### MIN-8 — F-05/F-06/F-07 "as-built gap" columns omit the approval-guard holes the JSON machine already documents

`inventory-data-model.json:6387` (`stock-document` notes) states: adjustment post accepts DRAFT/PENDING_APPROVAL/
APPROVED; transfer/worksheet post has no status guard; void accepts any unposted document; there is no approve
endpoint for adjustment/transfer/worksheet. Code confirms: `app/modules/inventory_ledger/documents.py:422` (adjustment accepts
DRAFT), `:553-568` (worksheet has no status check), `:643-658` (transfer has no status check); runtime OpenAPI has
`/submit`, `/post`, `/reverse`, `/void` but no `/approve` for these three families. `DATA-FLOWS.md:118-120`'
"as-built gap" cells only say "partly stubbed"/"only design text" and do not mention this.
**Fix:** add "post has no state guard / no approve route; draft can post" to F-05/F-06/F-07 and include in the
Phase 1/3 guard work (they gate the target `DRAFT→PENDING_APPROVAL→APPROVED→POSTED` flow).

### MIN-9 — "Model + data flow are now both complete as design baselines" is not qualified for the omissions above

`verification/00-CONSOLIDATED.md:204-207` makes an unqualified completeness statement; `README.md:199-207` and
`DATA-FLOWS.md:427-429` frame the flow file as the Phase 0/1 baseline. Given MAJ-1 and MAJ-7 (two posting families
plus distribution and standard-cost activation missing), and the diagram/API/count mismatches, that wording should be
qualified ("complete for F-01..F-18 as scoped; T-29/T-30/distribution/cost-version still to add").
**Fix:** qualify the addendum and README claim after fixing MAJ-1/MAJ-7 (or explicitly scope out the omitted flows and
say so).

---

## 4. What I verified as correct

### 4.1 Counts (all recomputed from the current files)

| Claim | Recomputed | Verdict |
|---|---|---|
| 52 entities / 10 domains | `entities` len 52; domains 10; kind mix document 15, ledger_fact 10, state_projection 10, reference 9, master 7, link 1 | PASS |
| 86 physical tables mapped once | validator 86/86 exactly once; per-module item_master 21 + traceability 4 + traceability_numbered 3 + inventory_ledger 22 + costing 25 + counts 6 + consigned 5 = 86 | PASS |
| 70 principal relationships | `relationships` len 70; all endpoints resolve (validator) | PASS |
| FK appendix 114 edges / 101 pairs / 43 migration-only / 35 cross-entity | len 114; distinct `(child_entity,parent_entity)` 101; 43 migration-only; recomputed 35 cross-entity from coverage mapping (79 metadata + 35 = 114); 43 = 1+3+6+8+21+1+3 | PASS |
| 26 invariants / 16 state machines / 15 decisions / 23 enums | len 26 / 16 / 15 / 23 | PASS |
| 983 paths / 1,261 operations runtime; 992/1,270 contract; 32 revisions; head 0032 | recomputed 983/1261; 992/1270; 32 `.py` revisions; head `0032_currency_global_writes` | PASS |
| validator 51/51 | `python3 inventory-data-model/validate_model.py` → 51/51, 0 failed | PASS |
| DATA-FLOWS references 49 unique G/M/R/C/A/D ids | all 49 found in GAP plan/model/API review | PASS |

### 4.2 Revision-2 target semantics verified present

- `CountSnapshot` target `uom_id` and `qty_class` are present as target-only attributes with notes
  (`inventory-data-model.json` CountSnapshot attrs; `ENTITY-CATALOGUE.md:796-797`); as-built absence is stated.
- D-15 / INV-15 / INV-23 are consistent: counts cover OWNED ON_HAND; CONSIGNED excluded; T-23 never T-20;
  zero-variance may POST with NULL txn (`INVENTORY-DATA-MODEL.md:262-267,440,448,558`;
  `DATA-FLOWS.md:227-233`; `counts/engine.py:400-411` rejects CONSIGNED T-20).
- `ConsignmentConsumption` natural key `(tenant_id, source_transfer_line_id)` matches
  `app/modules/consigned/tables.py:231-236` (NULLS NOT DISTINCT) and the entity/natural-key text.
- Count state machines are the exact mirror of `counts/engine.py` `COUNT_TRANSITIONS` / `LINE_TRANSITIONS` /
  `PLAN_TRANSITIONS` (validator checks; I re-read `app/modules/counts/engine.py:40-64`).
- T-code vocabulary is T-01..T-30 (`inventory_ledger/service.py:32`), T-31 is absent (design-only), value-only set is
  exactly `{T-04,05,06,19,24,25,26,27,28}` (`:37-43`), matching `app/seed/data/transaction_types.json` and the
  `DATA-FLOWS` ledger-type column. Every T-code assignment in F-02..F-16 matches the seed catalogue.
- State machines spot-checked for correctness: `cogs-adjustment` (post only from APPROVED), `cost-revaluation`
  (APPROVED→POSTED, no VOID), `landed-cost` (DRAFT VOID only; allocations/events), `transfer-order-status`/fulfilment/
  receipt (as-built notes match `documents.py:769-1040`), `import-batch` (UPLOADED/VALIDATED/PARTIAL/POSTED; as-built
  notes), `consignment-agreement` (apart from MIN-7), `inventory-commitment` (as-built release anomaly accurately
  described), `inventory-distribution`, `item-cost`.

### 4.3 As-built gap claims that I confirmed against code (not just the prior reports)

| Claim (`DATA-FLOWS.md`) | Confirmation |
|---|---|
| Imports mark rows/batch POSTED after creating DRAFT adjustments, no row→transaction link, retry skips FAILED and overwrites success_count (`:128`, `:311-312`, `:373`) | `app/modules/inventory_ledger/documents.py:1560-1626`: rows selected only `('VALID','PENDING')` at `:1564` (FAILED excluded), `create_adjustment` at `:1572`/`:1588`, row set POSTED at `:1603`, batch `success_count = :posted` at `:1615`; no `inventory_transaction_id` write |
| Revaluation/COGS post only flips status/emits, no T-24/T-25 posting (`:127`, `:374`) | `app/modules/costing/service.py:510-537` and `:791-817`: only `update_*` + outbox; no ledger call; reval `posted_transaction_id` column untouched |
| Direct landed post does not post T-26/T-27 (allocations/events only); actuals bridged in procurement (`:116`, `:172`, `:375`) | `costing/service.py:583-645` + procurement `_post_actual_landed_cost_for_bill` at `procurement/service.py:4585`; plus MIN-2 caveat |
| Group-average broken: adapter never passes group, `CostObject` raises (`:286`, `:376`) | `app/modules/inventory_ledger/costing.py:58-83` `_cost_object` has no group arg; `costing/engine.py:165-167` raises "GROUP_AVERAGE requires a location_costing_group_id"; `group_average_balance` no writer |
| Allocation table has no application writer; `reallocate` no-op (`:123`, `:377`) | grep finds no INSERT into `inventory_commitment_allocation` in `app/modules`; `documents.py:257-270` only reads ACTIVE + emits |
| Counts read IN_TRANSIT and post ON_HAND (`:122`, `:232`, `:378`) | `counts/repository.py:277-322` calls `port.balances(...)` with no `qty_class` filter; `inventory_ledger/service.py:724-739` filters only when asked; `counts/engine.py:423-448` builds T-20 movements without qty_class (defaults ON_HAND) |
| Approval has no zero/negative guard (`:122`, `:232`, `:378`) | `counts/service.py:563-609`; `post_variance` at `:698-740`; no negative stock check |
| TO stage links absent; `posted_transaction_id` never written; receipt status never RECEIVED; close/receive guards absent (`:121`, `:202`, `:379`) | `documents.py:895-914` (T-10, no posted id), `:995-1008` (T-11, receipt_status always PARTIALLY_RECEIVED), `:1016-1025` (close no guard), `:916-925` (receive no header guard) |
| Serial bin fields / IN_TRANSIT state never written (`:380`) | `M-18`; spot check `inventory_ledger` serial projection writes state only for ON_HAND; not fully re-derived |
| Projections unowned: value/backordered/on-order/expiry/qty_closed (`:381`) | `qty_on_order` only written by uncalled `facade.apply_on_order_delta` (`facade.py:170-182`); others per M-08 |
| API pagination/security/UoM gaps (`:384`) | spot-checked `/inventory/balances`, `/inventory/commitments` cap and scope items exist in `API-REVIEW.md`; not re-derived here |
| balance.qty_committed mutated directly; fulfilment doesn't decrement it; over-release (`:123`, `:254-256`, `:377`) | `documents.py:156-158` insert balance committed in `commit`; `release` decrements `:200-206`; `post_fulfillment` `:1099-1111` updates commitment only; `release_commitment` over-releases from original qty (`:187-191`) |

### 4.4 The seven diagrams

Static check: 7 `mermaid` fences at `DATA-FLOWS.md:50,150,177,207,237,264,292`; `alt`/`loop` opens and `end`s balance
in the two diagrams that use them (207-225, 292-309); flowchart node ids unique; no semicolons in diagram bodies. I
could not run a Mermaid parser (no `mmdc` installed), so syntax is "structurally clean", not machine-confirmed.

| Block | Type | Semantic check |
|---|---|---|
| 50-75 posting pipeline | sequenceDiagram | Consistent with §1.3/§6.1 target. Advisory cost locks and period revalidation are target-only (MAJ-6). |
| 150-164 receipt → bill/landed | sequenceDiagram | Consistent with target F-02/F-03 and the "bill never re-costs stock" rule. T-26/T-27 in this path is target-only. |
| 177-193 transfer order | sequenceDiagram | Consistent with F-08 target; ownership/incoterm application is explicitly target-only in the text. |
| 207-225 count | sequenceDiagram | Consistent with F-09 target, **except** "post separate from approve" ignores the default auto-post (MAJ-3); DRAFT→OPEN→COUNTING is compressed. |
| 237-249 commitment | flowchart | **Semantically wrong**: two invented transitions (MAJ-4). Remaining nodes/edges match §3.4. |
| 264-275 costing | flowchart | Broadly consistent. "Receipt T-01 → CostLayer/cost journal" is acceptable as a combined node, though AVERAGE/STANDARD create journal entries, not layers; no false state/txn claim. |
| 292-309 import | sequenceDiagram | Consistent with the F-15 target and the as-built description in §3.6; "POSTED only if all rows posted" is the target (as-built is wrong, documented). |

---

## 5. Readiness recommendation — Phase 0 / Phase 1

**GO for Phase 0 and Phase 1, conditional on the following.** Nothing here requires a schema decision before starting
read-only baseline work or API contract hardening; the architecture and the 52-entity model are sound. Do **not** let
Phase 2/3 (constraints/backfill/writer repair) start until the flow MAJORs are dispositioned and the plan's existing
gates are met.

**Before Phase 0:**
1. **Widen the baseline/freeze scope** to include the posting families missing from `DATA-FLOWS.md`: T-15..T-19
   (manufacturing/WIP), T-29/T-30 (putaway tasks, status-change tasks, quality hold/release), and bootstrap
   distribution (T-09). Add explicit baseline checks for (a) WIP close failures, (b) work-order commitments never
   consumed/released, (c) `fiscal_period_id`/`is_backdated` always NULL/false; none of these is currently in
   C-01..C-18/M-xx. The existing freeze list (`GAP-REMEDIATION-PLAN.md:198-203`) covers import/costing only; add
   manufacturing/WIP so a future repair cannot be bypassed.
2. Assign the owners/DB access the plan requires (DBA/data-repair, release/rollback, finance; `:305-323`, `:365-372`)
   and book the D-01/D-07/D-08/D-15 decision meeting.
3. Correct the flow-doc MAJORs **before** using `DATA-FLOWS.md` as the contract for Phase 2/3 tickets: MAJ-1 (add
   flows), MAJ-5 (API map), MAJ-4 (commitment diagram), MAJ-3 (count auto-post), MAJ-2/7 (add WIP and CostVersion gap
   items + Phase 3 workstreams), MAJ-6 (period gate item or explicit deferral).

**Phase 0 (can start now):** installed-schema snapshot/backup, corrected `audit.before`, narrow kill switches, named
owners. It is non-destructive and does not depend on the D-decisions; collect the partition/volume evidence D-01 needs.
**Phase 1 (can start now, in parallel):** API contract cleanup and the flow-to-API fixes from MAJ-5; add the missing
WMS/quality/worksheet/special-order families and contract bodies; keep D-01/D-07/D-08/D-15 out of Phase 1 scope.
**Phase 2/3 (hold):** do not add uniqueness/FKs/immutability or repair writers until (i) the flow gaps above are in
the workstreams, (ii) D-01/D-07/D-08/D-15 and the phase-gating decisions are settled per `:285-323`, and (iii) the
missing flow specs (T-29/T-30/distribution/CostVersion) have acceptance fixtures.

**Conditions that remain assumptions, not verified facts:** installed constraints/orphans/row prevalence (Phase 0),
whether Phase 0's kill-switch code actually exists for every listed path, NetSuite coverage, and the prior reports'
API statistics (not re-derived here). None is a reason to delay the read-only baseline.

---

## 6. Coverage table

### 6.1 Model areas

| Area | Checked? | Result / notes |
|---|---|---|
| Entity/domain/table counts (52/10/86), kinds, meta | ✔ recomputed from JSON | PASS |
| 70 principal relationships | ✔ list inspected; validator resolves endpoints | PASS (not each FK re-derived) |
| FK appendix 114/101/43/35 | ✔ recomputed from JSON + mapping | PASS |
| 26 invariants | ✔ read all; cross-checked INV-06/14/15/19/21/23 against code/gap | 1 formula issue (MIN-1), 1 unreported gap (MAJ-6), rest target-consistent |
| 16 state machines | ✔ all read; count machines validator-verified; spot-checked code | 2 reachability defects (MAJ-7, MIN-7); rest align (as-built notes on TO/commitment/import/cogs/landed) |
| 15 decisions / D-15 | ✔ all read; D-15 checked in model/gap/flows | PASS |
| 23 enums | ✔ listed; T-code/value-only set compared to code+seed | PASS |
| CountSnapshot target uom_id/qty_class; ConsignmentConsumption natural key | ✔ JSON + catalogue + schema | PASS |
| Per-domain table arithmetic | ✔ | 87 vs 86 (MIN-4) |
| ERD 39 boxes / 55 relations / SVG | validator only | PASS structurally; not re-read row-by-row |
| ENTITY-CATALOGUE full attribute audit | sampled (8 entities + key sections) | not fully re-checked |
| As-built gap claims | ✔ spot-checked ~15 against service code | mostly accurate; MAJ-2/6/7 + MIN-2/3/8 |
| GAP ids referenced from DATA-FLOWS (49) | ✔ existence/meaning | all resolve; no manufacturing/period/CostVersion entries |
| GAP plan Rev 2 phase gates/decision matrix | ✔ read §4/§5 | Phase 0/1 coherent; gaps above not in scope |
| API headline 983/1261, 992/1270, 32 revisions | ✔ recomputed | PASS |
| Other API statistics (239 shapes, 277 aliases, 214/760, etc.) | ✘ not re-derived | rely on prior reports as leads |
| NetSuite coverage/traceability (1,829/1,348 etc.) | ✘ not re-checked | rely on prior 04 |
| `build_model.py` determinism | ✘ not run (writes artefacts) | validator only |

### 6.2 Flows F-01..F-18 (checked = catalogue row, narrative where present, code/API where stated)

| ID | Flow | What I checked | Result |
|---|---|---|---|
| F-01 | Master & stock context | catalogue row only; no dedicated narrative; master-data API families not enumerated | covered at high level; no posting claims |
| F-02 | PO receipt | catalogue, §3.1, `post_receipt`/`reverse_receipt`, T-01/T-02, paths | PASS; as-built "largely works" plausible (detail value 0 noted) |
| F-03 | Vendor bill / credit / variance / landed | catalogue, §3.1, `post_bill`, costing landed transition/allocations, T-04..06/26/27, paths | MAJ-5 (one bad path), MIN-2 (landed wording) |
| F-04 | Vendor return | catalogue, `approve/ship/credit/close`, T-03, T-05 link | PASS |
| F-05 | Inventory adjustment | catalogue, `create/post/void/reverse` adjustment, T-07, paths | guard hole not in as-built gap (MIN-8); no approve route |
| F-06 | Worksheet | catalogue, `post_worksheet`, T-08, worksheet paths | MAJ-5 ("worksheets boundary"), MIN-8 |
| F-07 | One-step transfer | catalogue, `post_transfer`, T-09, paths | PASS; MIN-8; costing "value moves" not re-audited end to end |
| F-08 | Transfer order | §3.2, `approve/fulfil/receive/close`, T-10/T-11, paths | PASS; stage links, receipt status, guards, ownership all confirmed missing |
| F-09 | Counts | §3.3, `start/capture/submit/approve/reject/post`, T-20, paths | MAJ-3 (auto-post); as-built count claims confirmed |
| F-10 | Commitment / allocation | §3.4, `commit/release/reallocate`, T-none | MAJ-4 (diagram); otherwise accurate |
| F-11 | Fulfilment / kit / drop-ship / return | §3.4/§3.5, `post_fulfillment/post_return/fulfil_dropship`, T-12/13/14/28 | T-14 no writer; T-28 family missing; event names (MIN-3) |
| F-12 | Manufacturing / WIP | catalogue, manufacturing issue/complete/build/unbuild/close/void, T-15..T-19 | **MAJ-2** |
| F-13 | Consignment | catalogue, `post_transfer` T-21/22/23, agreement machine | PASS except MIN-6/MIN-7 |
| F-14 | Revaluation / COGS | catalogue, §3.5, `transition_revaluation`/`transition_cogs_adjustment`, T-24/T-25 | **MAJ-7** (cost-version), MIN-3 (event), "cogs requires APPROVED in target" is actually as-built |
| F-15 | Import batch | §3.6, `create/validate/post/import_rows`, T-31 absence | PASS; all as-built claims confirmed |
| F-16 | Reversal / compensation | §3.7, `ledger.reverse`, T-02 | PASS; period gate absent (MAJ-6) |
| F-17 | Read / availability / report | catalogue + endpoint presence only (balances, availability, commitments, reports, exports) | partial; DTO/report-view claims not re-derived |
| F-18 | Outbox / jobs / reconcile | catalogue + `GAP-REMEDIATION-PLAN` claims | partial; scheduler/job/partition claims not independently re-audited |
| — | T-29 bin transfer | not in any F-row or §4 | **MAJ-1** |
| — | T-30 status change / quality hold | not in any F-row or §4 | **MAJ-1** |
| — | Bootstrap distribution (`InventoryDistribution`) | not in any F-row or §4 | **MAJ-1** |
| — | CostVersion / StandardCost activation | not in any F-row or §4 | **MAJ-7** |

### 6.3 Not checked in this review

- Database contents, installed constraints, orphans, row prevalence, period/partition state (static-only by design).
- NetSuite live pages/coverage accounting; `research/netsuite-reference.md` claims (prior 04 only).
- Full API statistics beyond 983/1,261 and path resolution; contract/runtime diff details; API schema typing.
- Every attribute of the 52 entities, all 70 relationship directions/cardinalities, all 155+ checks, all 43 migration
  FKs from DDL, ERD/SVG rendering or Mermaid parser output.
- `GAP-REMEDIATION-PLAN.md` C-01..C-18 SQL correctness, phase gate safety in detail, or RACI completeness.
- `build_model.py` output determinism (not run; would overwrite artefacts).

---

## 7. Bottom line

The entity/invariant model is complete enough to proceed. The flow document is a strong improvement and most of its
individual as-built claims survive direct code checks — but it is not yet complete (T-29/T-30/distribution/CostVersion
missing) and not yet fully correct (commitment diagram, count auto-post, API map, period gate, F-12). Fix the seven
MAJORs and the cheap MINORs, add the missing flow/gap items to Phase 0/3 scope, and Phase 0/1 can start without a
rewrite of the model. `validate_model.py` remains 51/51; that structural pass does not test any of the findings above.
