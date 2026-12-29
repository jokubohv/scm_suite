# Phase 3 decisions — NetSuite SCM referenced

**Date:** 2026-12-24 · **Authority:** user direction to resolve Phase 3 decisions against Oracle NetSuite SCM docs.
**Root reference:** https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/set_N1734902.html (SCM — Supply Chain Management).
**Scope:** decisions D-02/03/04/05/07/12/15 that gate Phase 3, plus decisions used by the Phase 3 workstreams. This document records what the Oracle pages say, the decision for this repository, and deliberate differences. It does not change NetSuite; external docs are untrusted reference material.

## Sources consulted (all in the SCM set)

| Topic | Oracle URL |
|---|---|
| SCM root set | https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/set_N1734902.html |
| Inventory Transfer Orders | https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/section_N2308766.html |
| In-Transit Ownership (EXW/DAP) | https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/section_4813066512.html |
| Selling Inventory / commitments | https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/section_N2281482.html |
| Working with an Inventory Count | https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/section_N2299731.html |
| Consigned Inventory Management | https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/article_94502112.html |
| Consigned Inventory Counts | https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/section_0327125707.html |
| Costing Methods | https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/section_N2191818.html |
| Group Average Costing | https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/section_4345703444.html |
| Bin Management (local research; Oracle page) | https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/section_N2270284.html |
| Reviewing Negative Inventory (local research) | https://docs.oracle.com/en/cloud/saas/netsuite/ns-online-help/section_N2268458.html |

Additional local synthesis: [`../research/netsuite-reference.md`](../research/netsuite-reference.md) (page-by-page notes and documented gaps).

## Decisions

### D-02 — In-transit authority (C-09)
**NetSuite:** A transfer order approved commits source stock and raises destination On Order; fulfillment removes source On Hand and moves value from Inventory Asset to **Inventory in Transit**; receipt adds destination On Hand and lowers destination On Order. Transfers never post COGS. Incoterms decide ownership: **EXW** transfers ownership at shipping; **DAP** at receipt (`section_N2308766`, `section_4813066512`).
**Decision:** ledger `qty_class=IN_TRANSIT` is the quantity fact; `inventory_in_transit` is derived per transfer-order line/route (source location owned in transit for DAP); destination `qty_on_order` includes approved transfer orders; `transfer_order.in_transit_ownership` (EXW/DAP) controls when ownership changes. No COGS on transfer. Source/dest balances and value move must follow this chain.
**Deliberate extension:** the repo's `inventory_in_transit` row is a derived projection, not a NetSuite record; one stage-link row per T-10/T-11 is tracked (M-14).

### D-03 — Commitment source (C-06)
**NetSuite:** Selling commits available stock: qty committed ↑, qty available ↓; unavailable qty becomes backordered. Commit choices are Available Qty, Complete Qty and Do Not Commit; drop-ship/special-order items are not committed. Commitment is a quantity position, not a separate NetSuite allocation ledger (`section_N2281482`).
**Decision:** `inventory_commitment` rows plus `inventory_commitment_allocation` lines are the source of reservation state; `inventory_balance.qty_committed` is **derived from outstanding commitments** (ACTIVE/PARTIALLY_FULFILLED; `qty_committed − qty_fulfilled − released_qty`), not independently mutated. Implement the allocation writer/release/reallocate or explicitly retire allocation; fix over-release and backordered/on-order ownership. `Available = OnHand − Committed` remains generated.
**Deliberate extension:** the allocation table and commit-mode API are repo constructs; NetSuite exposes quantity committed and commit options, not this allocation record.

### D-04 — Transfer-order line partiality (C-18/TO)
**NetSuite:** “Lines on transfer orders cannot be partially fulfilled or partially received, the entire line must be processed at one time.” Only available stock can be committed to transfer orders (`section_N2308766`).
**Decision:** **enforce whole-line** fulfillment/receipt. A TO line is processed in full in one stage; header-level partial fulfillment/receipt across *different lines* remains possible. Keep `qty_fulfilled`/`qty_received` as facts but they must be `0` or the full `qty_requested`; do not promise line-level partial states. Multiple T-11 receipts may occur for one order across lines; represent each with a stage link. Remove/replace the current partial-line promise and tests; document if any legacy column remains.
**Deliberate deviation removed:** the previous repo comment/extension allowing partial line quantities is NOT carried forward.

### D-05 — Count variance posting (C-13)
**NetSuite:** An approved count may create up to two adjustment transactions: one positive, one negative. You **cannot approve a count that results in zero or negative inventory**. Start takes a snapshot; reject returns to Started/recount; snapshot recalculation preference may refresh quantity (`section_N2299731`).
**Decision:** one atomic **T-20** with signed lines for owned non-zero variance; **zero-variance count posts no T-20** and can finish POSTED with a NULL posted txn. Approval must guard against zero/negative resulting on-hand and surface a clear domain error; reject returns to recount and can recalculate snapshot. Document the one-T-20 signed-lines shape as a deliberate simplification of NetSuite's “may create” two adjustments.
**Policy deviation:** repo negative inventory policy remains `BLOCK` by default; NetSuite warns and permits negative at cost. Keep BLOCK for this remediation unless explicitly overridden; do not claim parity.

### D-06 — Bin allocation authority
**NetSuite:** Bins track only on-hand quantity; item costing is not per bin, and available/committed/backordered/ordered are not tracked per bin (`section_N2270284`).
**Decision:** `inventory_balance_bin` remains on-hand-only; bin fields on commitment/allocation rows are picking hints/extensions, not availability or cost authority. Do not calculate availability/valuation by bin.

### D-07 — Canonical cost store (C-10)
**NetSuite:** Group Average maintains one average cost for an item across all locations in a location costing group: total inventory value across group locations ÷ total quantity across locations; the cost is synced within the group and used by all group locations. Items aren't assigned to groups — locations are; a Group Average item not in a costing group falls back to Average. The method applies to inventory/assembly items; Group Average items cannot use Inventory Adjustment Worksheets. An optional preference includes in-transit value in group-average calculations (`section_4345703444`, `section_N2191818`).
**Decision:** `item_cost` is the canonical per-item cost projection; `cost_ledger_entry` + `cost_layer` / `cost_layer_consumption` are the value facts; `group_average_balance` is a **derived projection** at location-costing-group grain, not an independent source of truth. Resolve the group via location membership; recalculate group average over group locations; fallback to Average when the location has no group. Default group-average calculation excludes in-transit value unless the tenant preference is enabled; record the preference in the decision/tenant config. Do not let both stores drift.
**Deliberate extension:** cost ledger/layers/item_cost are repo design constructs (NetSuite exposes method/cost/value), not NetSuite record names.

**P4-1/0041 update (2026-12-25):** the derived mirror `group_average_balance` was removed by
`0041_group_average_consolidation`; the canonical `(item, location_costing_group)` `item_cost` row is the single
group-average cost store and `GET /api/v1/group-average-balances` derives from it. See
[../phase4/coststore.md](../phase4/coststore.md).

### D-08 — Costing methods
**NetSuite:** Seven methods: **Average, FIFO, Group Average, LIFO, Specific, Lot Numbered, Standard**; Average is the default; method cannot be changed after save; negative inventory uses last purchase price; LIFO is unavailable in AU (`section_N2191818`).
**Decision:** one 7-value method enum including `LOT`/Lot Numbered across item master and costing (add the missing value to item master). Keep method immutable after item save. Negative-inventory cost fallback remains last purchase price where the repo allows negative; `BLOCK` policy remains the stricter default.
**Deviation:** repo uses explicit UUID/cost-layer constructs and `NUMERIC(38,12)` rather than currency-format precision; Standard 7-dp exception is documented in design.

### D-09 — Provenance / stage links
**NetSuite:** Transfer orders are linked to related item fulfillments and item receipts (`section_N2308766`); source transactions are the audit trail. There is no NetSuite `DocumentLink` record for this repo's ledger.
**Decision:** M-14 uses an explicit stage-link table: one link per T-10/T-11 stage (role FULFILL/RECEIPT, qty, source doc/line); `transfer_order.posted_transaction_id` is not the multi-receipt authority. Keep `source_doc_type`/`source_doc_id` during compatibility; do not add `posted_transaction_id` FKs in Phase 3 unless the stage-link design is approved.

**P4-3/0042 update (2026-12-27):** the first D-09 provenance slice is implemented in
[../phase4/provenance.md](../phase4/provenance.md) (migration `0042_source_document_registry`): a global 35-code
`platform.source_document_type` registry validates new ledger source types, and `LedgerService.post` writes
`LEDGER_SOURCE` (registered source document → `INVENTORY_TRANSACTION`) and `LEDGER_REVERSAL` (original → reversal)
edges in `platform.document_link` idempotently. Legacy `source_doc_type`/`source_doc_id` columns and existing
boundary `document_link` writers are retained (open deprecation window; no free-text removal/backfill); stage links
remain the transfer-order line/role/qty authority (M-14). Boundary/free-text writer migration, backfill/repair, a
registry read endpoint, a provenance completeness gate and posted-transaction FK validation remain P4-3b.

### D-10 — Imports
**NetSuite:** Transaction imports create real transactions; a file/row must not be represented as POSTED without its transaction. (Repo plan default is consistent; no contrary Oracle rule found in the SCM set.)
**Decision:** orchestration over per-row commands; `POSTED` only when the row's inventory transaction exists and is linked; `import_batch_id`/row→adjustment identity; per-row idempotency; no fake POSTED; invalid rows cannot be under a POSTED batch. All import types must be explicitly defined or rejected.

### D-11 — Vendor consignment
**NetSuite:** Vendor consigned items can be received, stocked, transferred, adjusted, counted, and sold; consigned qty uses a dedicated consigned inventory status; ownership transfers automatically when sold; separate consigned/all-inventory quantities and values; limitations include no assembly/manufacturing, no Inventory Worksheet, no standalone Vendor Bill/VRA, no consigned↔non-consigned status flip; agreement/ownership-transfer documents are repo extensions (`article_94502112`, `section_0327125707`).
**Decision:** ownership is a first-class dimension; vendor consignment uses the procurement boundary and append-only/derived consumption; encode the limitation guards where behavior exists; keep agreement/ownership-transfer/consumption as clearly labelled repo extensions. Do not implement assembly/manufacturing for consigned items.

### D-12 — Counts create/cancel/negative
**NetSuite:** Documented count flow is Start (snapshot) → record → Complete → Approve or Reject; Reject returns to Started/recount. There is no public cancel state in the documented workflow. Approval is blocked when result would be zero or negative. Count types are manual and calculated (`section_N2299731`, `section_N2296970`).
**Decision:** `CYCLE` is a valid create type; `CANCELLED` remains an **internal stale-DRAFT cleanup extension only** (not a public NetSuite-like cancel endpoint); Reject returns to Started/recount; approval guards zero/negative; support manual/calculated/CYCLE counts. If a public cancel is later required, label it an extension.
**Deliberate deviation:** repo uses explicit state names (`DRAFT/OPEN/COUNTING/PENDING_REVIEW/APPROVED/POSTED/REJECTED/CANCELLED`); map them to NetSuite concepts and do not claim one-to-one state labels.

### D-15 — Consigned counts
**NetSuite:** Consigned Inventory Counts are supported: add consigned item quantities to an inventory count, specify the consigned inventory status to distinguish from non-consigned; an approved count may generate one adjustment to increase or decrease on-hand. Inventory Worksheet is **not** allowed for vendor-consigned items (`section_0327125707`, `article_94502112`).
**Decision:** **include CONSIGNED ownership in count scope** (using the consigned status/ownership dimension); post approved consigned variance through the **T-23 consigned adjustment path**, not T-20 (existing T-20 guard stays). Keep worksheet exclusion for consigned. This **overrides the GAP plan's recommended default "exclude CONSIGNED from count scope"** because the Oracle source explicitly supports consigned counts; document the override.

### Other decisions carried forward
- **D-01 partitioning:** internal, not defined by NetSuite. Keep the current 3 core DEFAULT partitions + monthly maintenance; do not partition the ledger (Phase 4). *Phase 4 P4-4a (0043) extends DEFAULT + monthly maintenance to all six partitioned parents (`platform.audit_event`, `platform.outbox_event`, `replenishment.demand_history` added); no ledger repartition.*
- **D-13 reporting:** NetSuite Stock Ledger is a period-summary report (`section_4521145431`); typed rows/freshness remain a repo design follow-up, not a Phase 3 blocker.
- **D-14 IDs/sequences/DDL:** internal; hold the one-DDL-source/I-05 follow-up; no NetSuite authority.

## Phase 3 acceptance framing (superseded 2026-12-25 by OPEN-DECISIONS.md)

The original framing above ("a fresh full copy ... no orphan/unowned projection ... scheduled job observed") is
**superseded** by the binding decision record [OPEN-DECISIONS.md](OPEN-DECISIONS.md) (task-38, migration
`0040_phase3_closure`): the user waived real-copy (SCM data disposable), so Phase 3 closes on the **fresh-rebuild
path**; W1 unowned projections are owned/retired, W3 records the worker run + F3 fix, W4 implements posted
immutability, W5 records each gate exception, and the remaining residuals are listed explicitly. The exit disposition
is in [PHASE3-EXIT.md](PHASE3-EXIT.md). Writer repairs and data rebuild are Phase 3; Phase 4 reorganisation is not
started. The repo's deliberate extensions/deviations above are labelled and must not be presented as NetSuite parity.
