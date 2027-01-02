# SCM Suite core inventory — data flows

**Status:** design baseline (target flows), Revision 3 — 2026-12-23 (independent review 06 corrections applied)
**Baseline:** `main` @ `8058075`, Alembic head `0032_currency_global_writes`, runtime OpenAPI 983 paths / 1,261 ops
**Companions:** [INVENTORY-DATA-MODEL.md](INVENTORY-DATA-MODEL.md) · [ENTITY-CATALOGUE.md](ENTITY-CATALOGUE.md) · [GAP-REMEDIATION-PLAN.md](GAP-REMEDIATION-PLAN.md) · [API-REVIEW.md](API-REVIEW.md)
**P4-1/0041 note (2026-12-25):** `costing.group_average_balance` was removed (D-07 consolidation); the
group-average cost object is the canonical `(item, location_costing_group)` `item_cost` row and
`GET /api/v1/group-average-balances` derives from it. The `GroupAverageBalance` box/mentions below are
historical design baseline; see [phase4/coststore.md](phase4/coststore.md).

**P4-3/0042 note (2026-12-27):** the D-09 provenance first slice adds the global 35-code
`platform.source_document_type` registry and validated, idempotent `platform.document_link` edges written by
`LedgerService.post`: `LEDGER_SOURCE` (registered source document → `INVENTORY_TRANSACTION`, absolute header
qty/amount) and `LEDGER_REVERSAL` (original → reversal when `reversal_of_transaction_id` is set). Legacy
`inventory_transaction.source_doc_type/source_doc_id` columns and boundary links are retained; see
[phase4/provenance.md](phase4/provenance.md).

This document closes the gap left by the model-only pack: the model defines **what** is stored and the invariants;
this document defines **how data moves** — from a command or boundary document through the posting spine to ledger
facts, cost, positions, events and read models. **F-01..F-22 cover every T-01..T-30 posting type plus bootstrap
distribution and standard-cost version activation**; T-14 is target-only because it has no command writer today.

> **Target, not as-built.** The flows below are the required end state. Where the current code does not yet implement
> a flow or a guard, the known hole is named by GAP id (for example `G-08`, `M-14`, `R-01`, `C-18`) and must be read
> together with [GAP-REMEDIATION-PLAN.md](GAP-REMEDIATION-PLAN.md) Revision 2. A drawn flow is not evidence that the
> flow currently works. No database was queried and no code was changed for this document.

---

## 1. Flow architecture

### 1.1 Planes, owners and write paths

| Plane | Main tables / stores | Owner of truth | Written by | Never used as authority for a posting |
|---|---|---|---|---|
| Master / reference | `item`, `uom*`, `location`, `bin`, `inventory_status`, `lot`, `serial`, `item_cost` setup, `location_costing_group` | `item_master` / `traceability` / `costing` | master-data commands and setup flows | no; posting revalidates eligibility and cost method |
| Document intent | adjustments, transfers, transfer orders, worksheets, counts, imports, cost docs, landed costs, consignment docs | owning domain module | document create/update/submit/approve commands | no; posted state is read-only |
| Ledger facts (append-only) | `inventory_transaction` → `inventory_transaction_line` → `inventory_transaction_detail`, `cost_ledger_entry`, `serial_number_history` | `inventory_ledger` / `costing` | **the one posting service only** | **yes — system of record for quantity and cost facts** |
| Positions and read models | `inventory_balance`, `_bin`, `_lot`, `inventory_in_transit`, commitments/allocations, `serial_number`, `item_cost`, `group_average_balance`, reports | ledger/costing projections (one owner each) | posting + rebuild/reconcile jobs only | no |
| Events / integration | outbox, audit events, finance intents (`CostIntent`/posting-rule), document links | platform/outbox | same DB transaction as the posting or command | no (replayable side effects) |

### 1.2 Actors and boundaries

| Actor | Sends / triggers | Receives |
|---|---|---|
| Operational user / UI | commands via runtime API (`/api/v1/...`) | typed reads, document state, exception messages |
| Approval / RBAC | approvals, `If-Match`, scopes, SoD | approval state, audit |
| Procurement | purchase orders, **item receipts** (T-01), **vendor bills/credits/variances** (T-04/05/06), **landed costs** (T-26/27) | receipt/landed status, cost intents, PO quantities |
| Sales / order boundary (EXT) | fulfillment requests (T-12/T-14), returns (T-13), drop-ship (T-28), commitments | availability/commit responses, COGS/GL intents |
| Manufacturing / WMS / Quality boundary | assembly builds/unbuilds (T-15/16), WIP issue/complete/close (T-17/18/19), bin transfers (T-29), status changes (T-30), holds/quality | stock, bin and in-transit state; exceptions |
| Consignment | agreement, ownership transfer (T-21/22), consigned consumption/adjustment (T-23) | consigned positions, vendor-bill intents |
| Scheduler / worker | count-plan generation, import validation/posting, outbox relay, recalc, reconcile, maintenance | job status, check results, alerts |
| Finance port (EXT) | posting-rule accounts and period state | `CostIntent` / GL instruction intents; **no GL tables here** |
| Reporting reader | queries and exports | typed pages with `as_of` / freshness; cost-scoped views |

### 1.3 Canonical write pipeline (all quantity and value postings)

**One posting = one DB transaction = all signed movements of one event + its cost effects + its outbox/audit
intents.** A posting either fully happens or does not happen. Projections/events after commit are never allowed to
change whether the posting is valid.

```mermaid
sequenceDiagram
    actor C as Client / boundary command
    participant API as API / command handler
    participant ID as Idempotency + auth
    participant DOC as Document service
    participant POST as Posting service (ledger + costing)
    participant DB as PostgreSQL
    participant OUT as Outbox relay / jobs
    C->>API: submit command (Idempotency-Key, If-Match)
    API->>ID: authenticate, scope, idempotency fingerprint
    ID->>DB: replay stored response? then return
    API->>DOC: load + lock document, validate state transition
    DOC->>POST: build posting plan (eligibility, UoM, lot/serial, ownership, period)
    POST->>DB: acquire advisory locks for cost objects (deterministic order)
    POST->>DB: revalidate availability / period / serial / negative policy
    POST->>DB: insert txn + lines + details, apply cost journal/layers
    POST->>DB: mutate the document + source quantities (one writer)
    POST->>DB: update/queue balance, bin, lot, serial, in-transit projections
    POST->>DB: append outbox, audit, finance intent, document link
    POST->>DB: store idempotent response, COMMIT
    POST-->>C: 200/201 posting result (txn id, document state)
    DB-->>OUT: committed outbox rows
    OUT->>OUT: relay/consume at-least-once, consumers dedupe by event id
    OUT->>DB: optional projection refresh/reconcile (cannot unpost)
```

**Normative steps**

1. **Command** — authenticate tenant/principal, check scope, validate `Idempotency-Key` and fingerprint; reject replay
   mismatches; load and lock the document. Only a service command can create ledger rows; direct SQL table writes are
   not a supported write path. Boundary modules must call the posting port, never write ledger tables.
2. **Plan** — validate document state → resolve item type/cost method, location/bin/status obligations, UoM
   conversion to base UoM, lot/serial, ownership, commitment links, cost object and fiscal period. Normalise signed
   movements per stock key and detail split (`bin` only in details; cost/commit not bin-scoped). Plan is pure data;
   nothing is written yet.
3. **Value** — acquire cost-object advisory locks in deterministic order; compute unit cost, layer actions, in-transit
   cost and value. Produce `CostLedgerEntry` rows and finance intents. Cost objects: `(item, location)` for
   average/FIFO/LIFO/standard, `(item, location-group)` for group average, plus lot/serial for specific/lot. One
   object has one immutable method.
4. **Append** — insert header/lines/details; append cost journal/layers; update balances and projections in
   deterministic key order; update the source document (`posted_transaction_id`, state, quantities); append
   outbox/audit/finance intents and document links; persist the idempotent response; commit once. **No projection is
   the source of truth**; any balance field read for validation must be revalidated under the posting locks.
5. **After commit** — outbox relay, recalc jobs, projection refresh/reconcile, notifications, metrics, cache. These are
   at-least-once and idempotent; a failed job is an incident, not a reason to mark a posting invalid.
6. **Reverse** — never edit/delete a posted fact. A reversal is a new transaction with
   `reversal_of_transaction_id` set, reversing the posted quantity/value effect under current period/negative/consumed-
   layer rules. Reversal may require a separate explicit cost adjustment if layers were already consumed. One
   reversal per transaction; a posted document cannot have a second live posting.

**Failure rules:** validation/availability/negative-policy/period failure returns 4xx and writes nothing; lock
timeout/deadlock is retried (bounded) then 503 `RETRYABLE`; after commit, client retries with the same
`Idempotency-Key` get the stored response; never expose a half-posted transaction.

---

## 2. Flow catalogue

Every flow below uses the pipeline in §1.3 unless a control flow explicitly says “no ledger rows”. “As-built gap” is
a known current deviation, not part of the target.

| ID | Flow | Trigger / command surface | Document & state | Ledger posting | Primary writes / outputs | As-built gap |
|---|---|---|---|---|---|---|
| **F-01** | Master & stock context | item/category/UoM, location/bin/status, lot/serial, costing groups | setup commands; item lifecycle | none | reference rows usable by posting; UoM factors, status flags, cost method, default bins | some ignored fields; item-master weak DTOs; `item_master` vs costing method vocab (M-09) |
| **F-02** | PO receipt | procurement `item_receipts` → `POST /item-receipts/{id}/post`; reverse via `/reverse` | `item_receipt` DRAFT→…→POSTED; reversal doc `POSTED→REVERSED` | **T-01** into ON_HAND at dest key; **T-02** reverse | txn+lines+details, balances/bin/lot/serial, PO `qty_received`, cost layer, `inventory.receipt.posted`, `po.receipted`; finance `RCPT` | as-built receipt path largely works; receipt value/timing handled by costing; verify links/partials |
| **F-03** | Vendor bill / credit / variance / landed | procurement `vendor_bills` (incl. `/vendor-bills/{id}/variances`), `vendor_credits`, `landed_costs`; landed `POST /landed-costs/{id}/post` | procurement docs + `landed_cost`; allocation approval | **T-04/05/06** value-only; **T-26/27** landed actual/estimate | value reclassification/landed allocation on receipt lines/layers; finance intents; no qty except non-AR bill mode; `landed_cost.applied`/`landed_cost.estimated` | landed actual bridge exists only in procurement; direct landed post writes allocations and emits an event but **no T-26/T-27 or cost journal**; detail value 0 (C-02b); group-average broken (G-08) |
| **F-04** | Vendor return | `vendor_returns` → approve/ship/credit/close | vendor return state machine | **T-03** out of ON_HAND; credit T-05 pairs | balances, cost layers consumed, RA shipped qty, finance `VRET` | boundary flow; verify link writer/partial receipt |
| **F-05** | Inventory adjustment | `inventory_adjustments` create → submit → post/reverse/void | adjustment DRAFT→PENDING_APPROVAL→APPROVED→POSTED→REVERSED; void pre-post | **T-07** signed ON_HAND (and cost) | txn/lines/details; balance/bin/lot/serial; cost layer; `inventory.adjusted`; reason account | post accepts DRAFT/PENDING_APPROVAL/APPROVED (no state guard) and there is no `/approve` route; adjustment value path partly stubbed; line ownership/type fixed in model; `stock-document` notes |
| **F-06** | Inventory worksheet (absolute) | `inventory_worksheets` create → submit → post/reverse/void | worksheet doc; count-line style absolute reset | **T-08** delta = counted − system at key | same as T-07 via delta; lot/serial/group-average/consigned prohibitions | post has no status guard; no `/approve` route; only design text for some prohibitions; use adjustment for lot/serial |
| **F-07** | One-step transfer | `inventory_transfers` → post/reverse | transfer doc; source/dest locations | **T-09** −source ON_HAND, +dest ON_HAND; value moves | paired lines/details; balances at both ends; cost object moves; no company gain/loss | post has no status guard; no `/approve` route; verify complete writer paths; one-step modelled |
| **F-08** | Transfer order (two-step) | `transfer_orders` create → submit → approve → fulfil → receive → close/cancel | header + `fulfilment_status` + `receipt_status`; stage links **target** (M-14) | **T-10** −source/+dest IN_TRANSIT; **T-11** in-transit→dest ON_HAND (may repeat) | source/dest balances; `inventory_in_transit` projection; TO quantities; commitments on approve; `to.fulfilled`/`to.received` | stage links missing; `posted_transaction_id` never written; close/receive guards absent; receipt never `RECEIVED`; `in_transit_ownership` unused; C-18 |
| **F-09** | Cycle/manual count | `count_plans` generate → `inventory_counts` create/start/snapshot/count/submit/approve/reject/post/recount | plan ↓; count DRAFT→OPEN→COUNTING→PENDING_REVIEW→APPROVED→POSTED (or REJECTED/CANCELLED); recount rows | **T-20** count variance (owned ON_HAND only); zero-variance may POST with no txn | immutable snapshot revisions, count lines, recount attempts, variance; balances/cost; `count.approved`, `inventory.adjusted` | counts lack `qty_class`/UoM; read IN_TRANSIT; approval guard absent; CANCELLED no public API; **`counts.post_on_approve` defaults True → `/approve` auto-posts and returns POSTED; separate `/post` only when disabled**; zero-variance txn exception; C-13 |
| **F-10** | Commitment / allocation (control) | `inventory_commitments` create, release, reallocate; source docs call commit/release | commitment ACTIVE→PARTIALLY_FULFILLED→FULFILLED/RELEASED; allocation rows | **no ledger rows** | `inventory_commitment`, `inventory_commitment_allocation`; derived `balance.qty_committed`; availability reads | allocation has no writer; `reallocate` no-op; release over-release; balance committed mutated directly and not decremented on fulfilment; qty_backordered unowned; target outstanding formula in §3.4 (G-09/G-10) |
| **F-11** | Fulfilment / kit / drop-ship / return | `/fulfillments`, `/returns`, `/special-order-links/{id}/fulfil`; order boundary EXT | fulfillment/return boundary docs | **T-12** issue (COGS); **T-13** return; **T-14** kit/group component issue (**no command surface** — facade only); **T-28** drop-ship no on-hand | balance, lot/serial, cost/COGS, fulfillment quantities; commitment consume; as-built events `inventory.fulfilled`/`inventory.issued`/`inventory.returned`/`inventory.value.posted`/`dropship.fulfilled` (`fulfillment.posted`/`cogs.recorded` are target-only, not emitted); return at original cost when traceable | boundary flow; T-14 has no producer; ensure commitment decrement and serial/lot; drop-ship value-only and never on-hand |
| **F-12** | Manufacturing / WIP | `/work-orders`, `/assembly-builds`, `/assembly-unbuilds`; issue/complete/backflush/close/reverse | WO and assembly docs; build snapshot | **T-15** build, **T-16** unbuild, **T-17** WIP issue, **T-18** WIP completion/backflush, **T-19** WO close | component balances; assembly/WIP output; cost layers/conversion/variance; build snapshot for unbuild; **target events** `assembly.built`, `component.consumed`, `wip.*` (T-15..T-18 emit none as built) | **broken (M-22; no gap item before review 06):** T-19 WIP close cannot post (value-only rejects qty 1e-12; generic WIP close sends qty); WO component commitments are never consumed/released; no manufacturing event emitters; boundary module; assembly cost values; C-19 |
| **F-13** | Consignment | agreements/items; `consignment_transfers`/`consignment_consumption` | agreement DRAFT/ACTIVE/SUSPENDED/TERMINATED; transfer; append-only consumption target | **T-21** consigned receipt; **T-22** ownership transfer to OWNED; **T-23** consigned adjustment/count | consigned balance/value; ownership dimension; vendor-bill intent on consume; `consigned.*` | ownership dimension present; T-20 cannot post consigned (D-15); consumption FKs exist (agreement/item/location/source transfer/line/vendor bill); transfer line lacks lot/status/serial-array FKs; consumption is not append-only; `SUSPENDED→ACTIVE` rejected by guard (targets reactivate); vendor-bill boundary |
| **F-14** | Standard revaluation / COGS adjustment | `cost_revaluations`, `cogs_adjustments` → submit/approve/post/reverse | cost docs; as-built transitions only flip status; cogs requires APPROVED (as-built and target) | **T-24** standard revaluation (0 qty); **T-25** COGS/cost true-up (0 qty) | cost journal, revalued on-hand/WIP at standard, COGS/inventory adjustment; as-built events `cost.revaluation.posted`/`cost.adjustment.posted` (not `cost.adjusted`); finance intents | **broken**: no T-24/T-25 posting or `posted_transaction_id`; standard-cost activation does not produce T-24 either (F-22/M-24); G-07/R-02 |
| **F-15** | Import batch | `imports` create → validate → post → retry; rows | `ImportBatch` UPLOADED→VALIDATED→PARTIAL→POSTED (+ FAILED rows), as-built | per row: T-01 opening/T-07 adjustment/T-08 worksheet (design T-31 wrapper; not in code `POSTING_TYPES`) | batch/rows; each row a real ledger txn; `import_batch_id` link target; per-row idempotency | **broken**: marks rows/batch POSTED after DRAFT adjustments; no row→adjustment link; retry skips FAILED and overwrites success_count (R-01/R-08/M-21) |
| **F-16** | Reversal / compensation | `/reverse` on posted docs; separate cost adjustment if needed | original stays POSTED; reversal links `reversal_of_transaction_id`; document reversal state | new compensating transaction; no UPDATE/DELETE of facts | reverse balances/layers; audit; document link; one reversal per txn | family-specific; check consuming layers and period (period gate absent, M-23); landed/revaluation reverse paths missing/broken |
| **F-17** | Read / availability / report | GET balances, availability, transactions, counts, reports, exports | read-only; no posting | none | DTOs/ReportPage with freshness/`as_of`; `qty_available = GREATEST(on_hand − committed, 0)`; report views | balances/commitments cap 100 no cursor; DTOs omit UoM/currency; reports not period summaries; cost-scope drift A-11 |
| **F-18** | Outbox / jobs / reconcile | after-commit relay; scheduler; count plans; recalc; reconcile | job/check records | none | events, projection refresh, `audit.before/after`, alerts | scheduler is a no-op; ~20 jobs not seeded; nightly reconcile uses line grain; partition maintenance absent; G-16 |
| **F-19** | Bin transfer / putaway / replenishment | WMS `putaway_tasks` → `/putaway-tasks/{id}/complete`; `replenishment_tasks` → `/replenishment-tasks/{id}/complete` | boundary tasks; completion writes task + posted_transaction_id | **T-29** −source bin/+dest bin within location; value unchanged; **target preserves lot/serial** | txn/lines/details, bin projection; `bin.transferred`; task terminal state | writers exist in WMS (putaway and replenishment); **omitted from first DATA-FLOWS**; **as built putaway drops `putaway_task_line.serial_ids` and replenishment carries neither lot nor serial (R-2)**; baseline/freeze include it; test lot/serial once fixed |
| **F-20** | Status change / quality hold | `/status-change-tasks/{id}/complete`; `/quality/inspections/{id}/hold` and `/release-hold` | boundary tasks/inspection; hold/release moves status via T-30 | **T-30** same qty moves status A→B (qty-neutral); availability/committable change | txn/lines/details, balance keys by status; `inventory.status_changed`, `inventory.availability.changed`; document link | writers exist in WMS and quality; **omitted from first DATA-FLOWS**; baseline/freeze include it; ensure document link + task state |
| **F-21** | Bootstrap multi-location distribution | `/inventory/distributions` create/approve/post/reverse | `InventoryDistribution` DRAFT→APPROVED→POSTED→REVERSED (target post guard; as-built has no guard) | **T-09** bootstrap move from `UNALLOCATED` to one location (simple) or split locations (manual); `allow_unallocated` as built | txn/lines/details; removes UNALLOCATED; `inventory.transferred`; cost moves; model §5.2: no UNALLOCATED after completion | **omitted from first DATA-FLOWS**; as-built `post_distribution` has no status guard; baseline/freeze include; bootstrap fixture + model §5.2 UNALLOCATED rule |
| **F-22** | Standard cost version activation | `/cost-versions/{id}/approve` → `/activate`; `/standard-costs` reads | `CostVersion` PLANNED→ACTIVE→(target SUPERSEDED); as-built second activation blocked | **T-24** target on-hand revaluation; **as built no ledger posting** | standard_cost rows; `standard_cost.revalued` event; target revaluation scope + cost journal; two-version fixture | **broken (M-24):** activation creates standard costs + emits event but no T-24/cost_revaluation; ACTIVE→SUPERSEDED unreachable (single-ACTIVE guard); baseline/freeze include |

### 2.1 Non-posting control flows (no ledger rows)

| Control | Trigger | Effect | Constraint |
|---|---|---|---|
| Transfer order submit/approve | `/transfer-orders/{id}/submit`, `/approve` | commit source stock, raise destination on-order; no ledger | approval state, location-role |
| Transfer order close/cancel | `/close`, `/cancel` | close short/unfulfilled lines; release commitments/on-order | must not close lines with in-transit qty; release arithmetic |
| Commit/release/reallocate | `inventory_commitments`; source doc | reservation records only; balance.qty_committed derived | allocations ≤ committed; serial unique while active |
| WO void / close | `/work-orders/...` | **Target:** release component commitments; WIP value true-up on close (T-19; value-only). **As built:** neither is done — commitments leak and T-19 close cannot post (M-22; C-19) | no stock impact on void unless posted effects reversed |
| Count approve/reject/recount | `/inventory-counts/...` | state + approval; **by default `/approve` auto-posts** (`counts.post_on_approve=True`, returns POSTED/auto_posted); otherwise a separate `/post`; recount/reject reopen | approval cannot make on-hand negative under blocking policy (as-built has no guard); snapshot immutable; D-12 |
| Period close / reopen | finance/platform | **Target:** gate posting/reversal by `fiscal_period_id`; **as built absent** — `fiscal_period_id`/backdate fields are never written or checked (M-23; C-20) | finance boundary; ledger period gate; no GL tables |

---

## 3. Detailed flows

### 3.1 Receipt → stock → bill/landed cost (F-02/F-03)

**0051 implementation update.** Supplier import changes the catalogue. No balance changes at import, carrier delivery or supplier confirmation. For an opted-in item, purchase approval pins an immutable receiving revision on each applicable line. The receipt references the PO line, which resolves the policy for every partial delivery. Existing counts and earlier approvals retain their original treatment. Blanket orders use the released order. Drop-shipped lines cannot generate a local controlled receipt.

The warehouse and procurement count paths converge before T-01. A controlled count reserves open quantity in PENDING_POSTING. Evidence belongs to a receipt line or inventory detail. A correction ends the previous check. Installed identities consume no component stock. Quality supplies inspection decisions. Acceptance permits the normal posting transaction to update the PO and inventory and create requested putaway tasks. Void releases the count, while reversal unwinds putaway and T-01 with T-02 and closes active evidence. Manufacturing owns linked operation output through a build. The [operating guide](../deployment/ASSEMBLY-RECEIVING.md) describes the exact limits and authorities.

```mermaid
sequenceDiagram
    participant PO as Purchase order (procurement)
    participant IR as item_receipt
    participant POST as Posting service
    participant L as Ledger + cost
    participant VB as vendor_bill / landed_cost
    PO->>IR: receive qty (partial allowed)
    IR->>POST: post T-01 (+qty ON_HAND, cost at receipt cost)
    POST->>L: append txn/lines/details, layer, balance/bin/lot/serial
    POST-->>IR: posted_transaction_id
    VB->>POST: post value-only T-04 (bill), T-06 (variance), T-26/27 (landed)
    POST->>L: append cost journal / adjust layers, NO qty change
    Note over POST,L: vendor bill never re-costs received stock, it reconciles to accrual
```

- Receipt value comes from the receipt's cost basis; vendor bill price/FX differences go to accrued purchases/variance
  (or inventory cost adjustment when the tenant policy says so), never a second receipt.
- Landed cost allocates by WEIGHT / QUANTITY / AMOUNT / PER_LINE; allocation sums exactly to the header amount;
  quantity stays unchanged.
- Reverse a receipt by T-02 when allowed; if value/layers were consumed, reversing consumes remaining layers or
  rejects and requires an explicit cost adjustment. Landed costs/revaluations must reverse their own value effect.
- **Known holes:** direct landed `post` **writes `landed_cost_allocation` rows and emits `landed_cost.applied`, but posts
  no T-26/T-27 and no `CostLedgerEntry`**; landed actual is bridged from procurement; detail `value_base` 0 for costed
  receipts (C-02b); group-average unsupported (G-08); fiscal-period gate absent (M-23).

### 3.2 Transfer order: commit → fulfil → in transit → receive → close (F-08)

```mermaid
sequenceDiagram
    participant U as User/API
    participant TO as transfer_order
    participant C as commitment
    participant POST as Posting service
    U->>TO: create/submit/approve
    TO->>C: commit source qty, dest on-order
    U->>TO: fulfil (source, bin/lot/serial, qty)
    TO->>POST: post T-10 (-source ON_HAND, +dest IN_TRANSIT)
    POST->>POST: update source/dest balances + InventoryInTransit
    U->>TO: receive (partial allowed, repeat)
    TO->>POST: post T-11 (IN_TRANSIT -> dest ON_HAND)
    POST->>POST: reduce in-transit, no revaluation, apply ownership/incoterms
    U->>TO: close when received/remaining released
    TO->>C: release unfilled commitment / on-order
```

- **Stage links are required (target, M-14):** one link row per T-10/T-11 with role (FULFIL/RECEIPT), source line,
  transaction id and quantity. A single `transfer_order.posted_transaction_id` cannot represent multiple receipts and
  must not be used for them. Source document id on the transaction is not a substitute.
- `to.qty_in_transit = qty_fulfilled − qty_received`; destination `qty_class=IN_TRANSIT` balance agrees with
  `InventoryInTransit`; no posting may close a line with in-transit qty.
- **In-transit ownership (target):** `in_transit_ownership` (`SOURCE`/`DESTINATION`, EXW-like vs DAP-like) changes
  where on-hand/in-transit/on-order sit and GL timing. As built, fulfilment never applies it.
- **Known holes:** close/receive have no header guard; receipt status never writes `RECEIVED`; `qty_closed` unowned;
  C-18 cannot pass before links and state fixes (G-14/M-14/M-16).

### 3.3 Count lifecycle (F-09)

```mermaid
sequenceDiagram
    participant S as Scheduler/user
    participant P as count_plan
    participant C as inventory_count
    participant E as counts engine
    participant POST as Posting service
    S->>P: generate (frequency, scope, blind policy)
    P->>C: create count (MANUAL/CALCULATED/CYCLE)
    C->>E: start → OPEN → COUNTING, snapshot rows (immutable)
    E->>C: capture counted qty → submit → PENDING_REVIEW
    alt approved
        E->>C: APPROVED, guard: no zero/negative under blocking policy
        opt auto-post default counts.post_on_approve=true, or explicit /post
            C->>POST: post variance T-20 (owned ON_HAND only)
            POST->>C: POSTED + posted_transaction_id if variance != 0
        end
    else rejected
        E->>C: REJECTED → reopen/recount, new snapshot revision via recalculated_from_id
    end
```

- **Scope (target, D-15):** counts cover **OWNED, ON_HAND** positions. CONSIGNED is excluded; if consigned counts are
  explicitly required, the variance is **T-23**, never T-20. IN_TRANSIT must not be loaded as ON_HAND (M-17).
- Snapshot rows are append-only; revisions insert a new snapshot linked from `recalculated_from_id`; recounts append
  attempts; count lines retain capture UoM (target snapshot `uom_id`, M-01).
- Variance = counted − snapshot by exact position; zero-variance counts may end POSTED with **no** transaction.
- **Approval auto-posts by default:** `counts.post_on_approve=true` is the as-built and engine default; `/approve` calls
  `post_variance` and returns `POSTED`/`auto_posted=true`. A separate `/post` is required only when the tenant
  disables that setting. Target may keep this setting or require explicit post — D-12 must decide; tests needed for
  both (review 06 MAJ-3).
- **Known holes:** snapshot lacks UoM/qty_class; `load_positions` includes IN_TRANSIT; approval does not enforce
  zero/negative itself (and auto-post makes that guard urgent); `CANCELLED` has no public path; engine allows edges
  not written (C-13).

### 3.4 Commitment → allocation → fulfilment/release (F-10/F-11)

```mermaid
flowchart LR
  A[Source line / demand] -->|commit qty| C[InventoryCommitment ACTIVE]
  C -->|allocate optional| AL[inventory_commitment_allocation]
  C -->|partial fulfilment| P[PARTIALLY_FULFILLED]
  C -->|full fulfilment| F[FULFILLED]
  P -->|remaining fulfilled| F
  C -->|release remaining| R[RELEASED]
  P -->|release remaining| R
  P -.->|as-built bug: release with remaining resets to ACTIVE| C
  F -.->|as-built bug: release without guard, remaining 0| R
  F -.->|as-built bug: release without guard, remaining > 0| C
  C -.->|derived target| B[balance.qty_committed]
  B -.-> AV["qty_available = GREATEST(on_hand - committed, 0)"]
```

- A commitment is against a stock key (status must be committable, stock not underwater, location policy). Source
  line quantities: `qty_fulfilled + released_qty + qty_backordered ≤ qty_committed`; active commitment is unique per
  source line; serial allocation unique while active.
- **Target formula:** `balance.qty_committed(k) = Σ (qty_committed − qty_fulfilled − released_qty)` over commitments at
  the key with status `ACTIVE` or `PARTIALLY_FULFILLED`; `FULFILLED`/`RELEASED` contribute zero. As built, fulfilment
  increments `qty_fulfilled` only and does **not** decrement `balance.qty_committed`; the balance is mutated separately
  and the current as-built oracle is `Σ(qty_committed − released_qty)` over `status <> RELEASED` (C-06). Target
  balance is derived from commitments, never independently mutated (D-03). Release must use remaining qty; repeated
  release currently over-releases (C-06).
- **Diagram is the as-built machine:** dotted edges are release-without-guard anomalies from `status` recomputation.
  The target must not reopen `FULFILLED`/`RELEASED` to `ACTIVE`; no `RELEASED→ACTIVE` transition exists in the model.
  Remove the anomalies and the two invented reopen edges from any target implementation (review 06 MAJ-4).
- Reallocate must move/resize allocations atomically; as-built `reallocate` is a no-op and allocation rows have no
  application writer (G-09).
- Active/pending qty semantics must be documented in the availability DTO (on-hand includes committed; available is
  generated; no commit when underwater).

### 3.5 Costing flows (F-03/F-14, plus T-24/25)

```mermaid
flowchart LR
  R[Receipt T-01] -->|receipt cost| CL[CostLayer / cost journal]
  I[Issue T-12 etc.] -->|consume method cost| CL
  CL --> IC[ItemCost projection]
  CL --> GAB[GroupAverageBalance group projection]
  R -->|standard| SV[standard + PPV]
  LC[Landed cost T-26/27] -->|allocate to receipt lines/layers| CL
  RECALC[Recalculation T-25 / T-24] -->|append-only revalue/adjust| CL
  CL --> GL[finance cost/GL intents]
  IC --> RPT[valuation / stock ledger]
```

- **Receipt cost timing:** stock enters at receipt cost; vendor bill never re-costs stock (except explicit price-only
  adjustment policy), it reclassifies accrual and variances.
- **Methods:** AVERAGE (moving average); FIFO/LIFO (layers); STANDARD (standard cost + purchase-price variance);
  SPECIFIC and LOT (identity layer per lot/serial); GROUP_AVERAGE (group projection; cost object is
  `(item, location-costing-group)`, group must include item/location).
- **Issues:** consume current method cost; pure moves/transfers carry value with no company gain/loss; return at
  original cost when traceable; stock revaluation (T-24) and COGS/cost true-up (T-25) are append-only adjustments.
- **Recalculation order:** `(transaction_date, ledger_sequence)`, never rewrite history; backdated receipts create
  recalculation/adjustment facts, not edits.
- **Known holes:** group average is broken (adapter never passes group; `CostObject` raises; `group_average_balance`
  has no writer); revaluation/COGS "post" only flips state and emits `cost.revaluation.posted`/`cost.adjustment.posted`;
  no T-24/T-25 or posted txn; standard-cost activation is a separate missing T-24 source (F-22/M-24); detail value
  allocation is missing (C-02b/G-08/M-20/R-02); landed-cost semantics only partially verified in NetSuite reference.

### 3.6 Import batch (F-15)

```mermaid
sequenceDiagram
    participant U as User
    participant IMP as import_batch/rows
    participant V as Validator
    participant CMD as Row command
    participant POST as Posting service
    U->>IMP: upload CSV/rows (opening/adjustment/worksheet)
    IMP->>V: validate rows (dimensions, UoM, cost, duplicates)
    V-->>IMP: VALIDATED / PARTIAL (+ row errors)
    U->>IMP: post
    loop each valid unposted row
        IMP->>CMD: create + post row as its real posting type
        CMD->>POST: one ledger transaction per row (+ import_batch_id link target)
        POST-->>IMP: row posted_transaction_id
    end
    IMP-->>U: POSTED only if all rows posted, PARTIAL otherwise
```

- As built, import post creates DRAFT adjustments, marks batch/rows POSTED, leaves `inventory_transaction_id` null, and
  has no row→draft link. Retry uses the same path, skips FAILED rows and overwrites `success_count` (R-01/R-08/M-21).
- Target: every POSTED row resolves to a real transaction; PARTIAL never reports all rows posted; failed rows remain
  retryable without re-posting successes; failures do not roll back already-posted rows; opening rows only in
  bootstrap mode; per-row idempotency persisted.
- Design T-31 is an import wrapper, not in `POSTING_TYPES` (T-01..T-30); actual row commands must be T-01/T-07/T-08
  or whichever real posting type the row represents.

### 3.7 Reversal and correction (F-16)

- A posted document is immutable. Reverse via a new transaction referencing `reversal_of_transaction_id`, with
  current-period/negative-policy checks; document moves to REVERSED (or its reversal state). **As built the period
  check does not exist** (`fiscal_period_id` is never written; reversal uses today's date) — M-23/C-20.
- If the original receipt's layer was consumed, reversal either consumes remaining layers or rejects; a remaining
  cost difference is a separate T-25/T-24 fact. Never edit layer values in place. Reversal of transfer orders must
  reverse the matching stage(s) only after later stage(s) are reversed.
- Idempotency keys and one-reversal-per-transaction are enforced; retries return the stored result. Document links
  show original ↔ reversal ↔ source.

### 3.8 Read path, reports and events (F-17/F-18)

- **Operational reads** (balances, availability, transactions, counts) return current projections with UoM/currency;
  availability is generated and must never go negative. Where a projection still needs a writer, read it from the
  derived truth per the gap plan rather than pretending the placeholder column is real.
- **Reports** (`stock-ledger`, `inventory-valuation`, `inventory-valuation-detail`, `inventory-snapshot`) are separate
  projections with `as_of`/freshness, typed rows and export slug. Report queries are cost-scoped; the contract
  requires `reporting.cost.view` on `GET /reports/stock-ledger` but code currently enforces only `reporting.read`
  (A-11).
- **Outbox/audit:** each posting writes events in the same transaction; relay is after commit and at-least-once;
  consumers dedupe by event id. Events include ledger posting, document transitions, inventory/cost changes,
  finance intents. Job side effects never alter posted facts; a failed projection refresh is retried/rebuilt.

### 3.9 Additional posting flows added after review 06 (F-19..F-22)

These were missing from the first data-flow pass. They are real posting families and must be in the Phase 0
baseline/freeze scope, not treated as out-of-scope product work.

**F-19 — bin transfer / putaway / replenishment (T-29).** WMS task completion is the writer: putaway
(`POST /putaway-tasks/{id}/complete`, `wms/service.py:1639`) and replenishment
(`POST /replenishment-tasks/{id}/complete`, `wms/service.py:2740`) call `post_bin_transfer`. The posting moves quantity
from source bin to destination bin **within one location** (qty/value unchanged; **target** preserves lot/serial) and emits
`bin.transferred`; the task stores its terminal state and `posted_transaction_id`. No product schema change is needed;
the flow must be in the baseline/freeze scope and tested for bin/lot/serial and task/link consistency. **As built, putaway drops `putaway_task_line.serial_ids` and replenishment carries neither lot nor serial (R-2); treat lot/serial preservation as target.**

**F-20 — status change / quality hold (T-30).** WMS `POST /status-change-tasks/{id}/complete` and quality
`POST /quality/inspections/{id}/hold` / `release-hold` post T-30. Quantity is unchanged; status A decreases and status B
increases at the same bin/lot/serial/ownership, so availability/committable flags change. Events are
`inventory.status_changed` + `inventory.availability.changed`; the task/inspection must be linked. This is a WMS/quality
boundary write into the ledger, not a direct status update.

**F-21 — bootstrap multi-location distribution (T-09).** Opening stock starts at `UNALLOCATED` (usually imported via
F-15). `/inventory/distributions` create → approve → post → reverse; `post_distribution` posts **T-09** with
`allow_unallocated=True` (as built has no status guard). Simple distribution moves 100% to one location; manual
distribution splits by location. After completion no balance may remain at `UNALLOCATED` (model §5.2; INV-08 is serial uniqueness, not this rule) and no
posting may use it afterwards; reverse/retry must preserve that rule.

**F-22 — standard cost version activation (T-24 target).** `/cost-versions/{id}/approve` then `/activate` creates the
effective `standard_cost` rows. **Target:** activating a newer version atomically supersedes the prior ACTIVE version,
posts a T-24 revaluation for on-hand stock, and emits/queues the resulting cost intent. **As built:** activation creates
standard costs and emits `standard_cost.revalued`, but no T-24/cost_revaluation is created; a second activation is
rejected by the single-ACTIVE guard, so ACTIVE→SUPERSEDED is unreachable (M-24). The model machine marks supersede as
target-only until fixed.

```mermaid
flowchart LR
  CV[CostVersion PLANNED] -->|"approve + activate"| ACT[CostVersion ACTIVE]
  ACT -->|"target: newer version activates; as built blocked"| SUP[SUPERSEDED]
  ACT -->|creates effective standard_cost rows| SC[StandardCost]
  SC -->|"target: T-24 when on-hand"| RL[CostRevaluation / cost journal]
  ACT -.->|"as built: standard_cost.revalued event, no T-24"| EV[no ledger posting]
```

---

## 4. Flow-to-model / API map

| Flow | Primary documents / tables | Ledger transaction types | Key stock keys and outputs | Main runtime command family |
|---|---|---|---|---|
| Receipt | `ItemReceipt` (boundary, unmodelled), `PurchaseOrder` (boundary) | T-01/T-02 | ON_HAND at dest; PO qty_received, on_order | `/item-receipts` |
| Bill/landed | `VendorBill` (boundary), `VendorCredit` (boundary), `VendorBillVariance` (boundary), `LandedCost` | T-04/05/06/26/27 | value only; layers; allocation | `/vendor-bills` (incl. `/vendor-bills/{id}/variances`), `/vendor-credits`, `/landed-costs` |
| Vendor return | `VendorReturn` (boundary) | T-03 | ON_HAND out; RA shipped | `/vendor-returns` |
| Adjustment | `InventoryAdjustment` | T-07 | ON_HAND signed at key | `/inventory-adjustments` |
| Worksheet | `InventoryWorksheet` | T-08 | absolute delta at key | `/inventory-worksheets` |
| Transfer | `InventoryTransfer` | T-09 | ON_HAND source→dest | `/inventory-transfers` |
| Transfer order | `TransferOrder`, `InventoryInTransit` | T-10/T-11 | source ON_HAND→IN_TRANSIT→dest ON_HAND | `/transfer-orders` |
| Count | `CountPlan`, `InventoryCount`, lines, snapshots, recounts | T-20 | OWNED ON_HAND variance | `/count-plans`, `/inventory-counts` |
| Commitment | `InventoryCommitment`, allocation | none | outstanding qty_committed/backordered/on_order | `/inventory/commitments` |
| Fulfilment/return | fulfilment/return boundary docs | T-12/13/14/28 | ON_HAND out/in; COGS; no on-hand for drop-ship | `/fulfillments`, `/returns`, `/special-order-links/{id}/fulfil`; **T-14 has no command surface (facade only)** |
| Manufacturing | `WorkOrder` (boundary), `AssemblyBuild` (boundary), `AssemblyUnbuild` (boundary) | T-15..T-19 | components/WIP/assembly | `/work-orders`, `/assembly-builds`, `/assembly-unbuilds` |
| Consignment | `ConsignmentAgreement`, transfer/consumption | T-21/22/23 | CONSIGNED↔OWNED | `/consignment-agreements`, `/consignment-transfers`, `/consignment-consumption` |
| Cost docs | `CostRevaluation`, `CogsAdjustment` | T-24/T-25 | value only | `/cost-revaluations`, `/cogs-adjustments` |
| Import | `ImportBatch`, `ImportBatchRow` (physical table) | real row type (design T-31 wrapper) | rows→transactions | `/imports` |
| Bin transfer (F-19) | WMS `putaway_task`, `replenishment_task` (boundary) | T-29 | bin−/bin+ within location; qty/value unchanged | `/putaway-tasks/{id}/complete`, `/replenishment-tasks/{id}/complete` |
| Status change (F-20) | WMS `status_change_task`, quality `quality.inspection` (boundary) | T-30 | status A−/B+ at same qty; availability changes | `/status-change-tasks/{id}/complete`, `/quality/inspections/{id}/hold`, `/release-hold` |
| Bootstrap distribution (F-21) | `InventoryDistribution` | T-09 bootstrap | `UNALLOCATED`→location(s); model §5.2 | `/inventory/distributions` |
| Standard cost version (F-22) | `CostVersion`, `StandardCost` | T-24 target; no posting as built | standard costs; revaluation | `/cost-versions/{id}/approve`, `/activate`, `/standard-costs` |

Cells naming boundary documents (`ItemReceipt`, `PurchaseOrder`, `VendorBill`, `VendorCredit`, `VendorBillVariance`,
`VendorReturn`, `WorkOrder`, `AssemblyBuild`, `AssemblyUnbuild`, WMS/quality tasks) are **boundary, unmodelled** entities;
`ImportBatchRow` is a physical table under the `ImportBatch` entity. `T-14` has no command surface in the current
runtime (facade only); T-28 is written by `/special-order-links/{id}/fulfil`. The `/vendor-bill-variances` path from
the first draft does not exist; variance reads are under `/vendor-bills/{bill_id}/variances` (or `/cost-variances`).
HTTP paths shown are the runtime `/api/v1` families; the runtime spec is the client surface. The full entity
attributes, keys and state machines are in [inventory-data-model.json](inventory-data-model.json) and
[ENTITY-CATALOGUE.md](ENTITY-CATALOGUE.md).

---

## 5. As-built flow gaps (do not mistake the drawing for delivery)

| Hole | Effect on the flow | Where |
|---|---|---|
| Imports mark POSTED after DRAFT adjustments; no row→draft link | F-15 cannot show a ledger transaction for a POSTED row; repair is heuristic/review | R-01/R-08/M-21, G-06 |
| Revaluation/COGS post only flips state/emits; no T-24/T-25 | F-14 value effects absent; posted doc link missing | R-02, G-07 |
| Direct landed-cost post writes allocations + emits `landed_cost.applied`, but no T-26/T-27 or cost journal; actuals only via procurement bridge | F-03 depends on boundary; POSTED can lack ledger/cost effect | R-02 |
| Group-average adapter does not pass group; CostObject raises; no group writer | F-05/F-14 group-average flows fail | G-08/M-20 |
| Allocation writer absent; `reallocate` no-op; release arithmetic | F-10 has no real allocation; commitments drift | G-09/G-10/M-10 |
| Counts lack qty_class/UoM, read IN_TRANSIT; approval guard absent; `/approve` **auto-posts by default** (`counts.post_on_approve=true`) | F-09 can mix qty_class, post wrong position, and post during approve before a guard; a two-call client is wrong | G-11/M-17/C-13, M-23 |
| TO stage links absent; receipt status never RECEIVED; guards absent; ownership unused | F-08 two-step flow cannot reconcile receipts/close | G-14/M-14/M-16/C-18 |
| Serial bin/current/IN_TRANSIT never written | F-02/F-11 serial projection incomplete | G-13/M-18 |
| **Manufacturing/WIP (M-22):** T-19 close cannot post; WO component commitments never consumed/released; T-15..T-18 emit no events | F-12 broken for WIP close; commitments leak and understate availability; no gap workstream before review 06 | M-22/C-19 |
| **Fiscal period gate absent (M-23):** `fiscal_period_id`/backdate fields never written or checked | F-16/reversal and posting accept closed/backdated periods; INV-14 target only | M-23/C-20 |
| **CostVersion activation (M-24):** creates standard costs + event only, no T-24; ACTIVE→SUPERSEDED unreachable | F-22 cannot revalue standard cost or roll versions | M-24/C-21 |
| **T-29/T-30/bootstrap distribution omitted in first draft** | F-19/F-20/F-21 are real WMS/quality/ledger writers; they need baseline/freeze scope and tests | review 06 MAJ-1 |
| **T-14 has no command surface** (facade only) | F-11 cannot deliver kit/group fulfilment through the API today | review 06 MAJ-1 |
| **F-05/F-06/F-07 post guard holes:** post accepts DRAFT/no state check; no `/approve` route | Target approval lifecycle cannot be enforced; DRAFT can post | `stock-document` notes; review 06 MIN-8 |
| **Consignment residuals:** consumption FKs exist; transfer line lacks lot/status/serial-array FKs; consumption not append-only; `SUSPENDED→ACTIVE` rejected | F-13 guards incomplete; reactivation target only | GAP I-01/I-03; review 06 MIN-6/MIN-7 |
| Projections unowned (value, backordered, on-order, expiry, qty_closed) | F-10/F-17 read models drift | M-08 |
| Existing reconcile jobs/tests use line grain/incomplete fields | F-18 checks can pass while projections drift | G-16/M-19 |
| Scheduler no-op; jobs/partitions not seeded/maintained | F-18 does not run automatically | G-17/M-12 |
| API pagination/security/UoM gaps | F-17 reads incomplete/inconsistent | A-02/A-05/A-06/A-07/A-11 |

---

## 6. Data-flow invariants and acceptance

The flow must keep the model invariants (`INV-01`..`INV-26`) and the corrected reconciliation suite (`C-01`..`C-21` in
the gap plan). Flow-level acceptance examples:

1. **Receipt:** posted T-01 has detail sums = line = header, balance at exact key, lot/serial projections, cost layer
   at receipt cost; vendor bill changes no quantity and never re-costs the receipt layer.
2. **Transfer order:** T-10 source on-hand↓ and dest in-transit↑; each T-11 reduces in-transit and adds dest on-hand;
   close refuses in-transit qty; stage links resolve each posting; C-18 passes.
3. **Count:** snapshot immutable; non-zero owned variance posts exactly one T-20 and sets `posted_transaction_id`;
   zero variance may POST with NULL txn; consigned/T-23 only if D-15 allows, never T-20; IN_TRANSIT never counted.
   Test both `counts.post_on_approve=true` (approve auto-posts) and `false` (separate `/post`), including the
   zero/negative guard before either path.
4. **Commitment:** `qty_fulfilled + released_qty + qty_backordered ≤ qty_committed`; repeated release does not
   over-release; target `balance.qty_committed` = Σ outstanding `(qty_committed − qty_fulfilled − released_qty)` over
   ACTIVE/PARTIALLY_FULFILLED, not the as-built `qty_committed`; allocation sum ≤ commitment.
5. **Cost:** FIFO/LIFO layers sum to item cost; group average resolves via group; landed allocation sums to header;
   recalculation appends, never rewrites.
6. **Import:** every POSTED row has a real transaction; PARTIAL only when some rows failed; retry preserves
   successes; batch never reports POSTED with failed rows.
7. **Reverse:** one reversal per txn; original facts remain; consumed layers handled explicitly; audit/document
   link chains resolve.
8. **Read/event:** availability not negative; balances have UoM/currency; report freshness present; outbox event
   produced once per posting intent and deduped by consumer.
9. **T-29/T-30 (F-19/F-20):** bin move preserves qty/value (lot/serial target until R-2 is fixed), bin projection changes; status move is
   qty-neutral and changes availability/committable at the new status; task/inspection + posted txn link resolve.
10. **Bootstrap distribution (F-21):** `UNALLOCATED` decreases to zero exactly once; destination balances/sum match;
    model §5.2 UNALLOCATED rule holds; reverse/retry cannot resurrect or double-move UNALLOCATED.
11. **Cost version (F-22):** only one ACTIVE per scope; new activation supersedes prior and posts T-24 for on-hand (or
    the documented single-version rule); `standard_cost.revalued` is consumed; C-21 passes.
12. **Manufacturing/WIP (F-12):** release→issue→complete→close; T-19 is value-only (qty 0) and posts; WO component
    commitments do not leak; fixtures assert C-19.

These tests are the flow-level complement to the seeded fixture matrix in the gap plan §2.3. Until the fixture suite
exists, phrase “flow passes” as “target defined, not yet tested”.

---

## 7. What remains a decision or unknown

- **Decisions:** D-01 partitioning, D-02 in-transit authority, D-03 commitment source, D-04 partial TO lines, D-05
  count variance shape, D-06 bin allocations, D-07 canonical cost store, D-08 costing vocabulary, D-09 provenance,
  D-10 imports, D-11 consignment seam, D-12 count create/cancel/negative, D-13 reporting contract, D-14 IDs/sequence
  and DDL source, D-15 consigned counts. The defaults and phase mappings are in the plan.
- **Unknown until Phase 0:** actual installed constraints, row prevalence, orphan/duplicate counts, whether broken
  flows have left POSTED-without-effect rows, and whether existing data can be repaired unambiguously.
- **Out of scope:** GL accounting implementation, UI, external EDI/carrier/e-commerce, full DRP/MRP algorithms,
  Batch/serial regulatory extensions, and intercompany transfer pricing — boundaries are shown only where inventory
  data crosses them.

**Bottom line:** the model says what must be true; this file says how data is supposed to move and where the current
code breaks that path. This revision maps F-01..F-22, covering all T-01..T-30 posting types plus bootstrap
distribution and standard-cost activation (T-14 is target-only — no command writer). Together with the model it is the
baseline for Phase 0/1; the seven MAJOR findings of review 06 are corrected here, while their implementation is
tracked by M-22..M-24 and Phase 3/Phase 0 baseline scope. The implementation sequence, blockers and
acceptance remain [GAP-REMEDIATION-PLAN.md](GAP-REMEDIATION-PLAN.md) Revision 2.
