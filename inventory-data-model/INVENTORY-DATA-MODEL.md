# SCM Suite Core Inventory Data Model

**Status:** Draft for review — v1.0.0-draft, 2026-12-22
**Baseline:** `/Users/jokubo/Documents/hive/scm_suite`, `main` @ `8058075` (matches `origin/master` after `git fetch`)
**Scope:** core inventory — 86 physical tables in six PostgreSQL schemas
**Machine-readable companion:** [`inventory-data-model.json`](inventory-data-model.json) · **ERD:** [`inventory-erd.mmd`](inventory-erd.mmd) ([rendered SVG](inventory-erd.svg)) · **Fields per entity:** [`ENTITY-CATALOGUE.md`](ENTITY-CATALOGUE.md)

> This is a **design-level logical model grounded in the as-built system**, not a new migration.
> It keeps the proven spines — tenant-first keys, append-only ledger, derived balances, numbered inventory,
> snapshot counts, cost sub-ledger, ownership as a dimension — and makes their rules explicit.
> It was originally reconciled to the runtime API at `8058075` and the 32-revision Alembic head
> `0032_currency_global_writes`; **current as-built is head `0047_vendor_credit_location` (47 revisions; 0046 adds outbox relay functions only, 0047 adds the vendor-credit-line location FK)** — see
> [STATUS.md](STATUS.md), [README.md](README.md) and [phase4/PHASE4-STATUS.md](phase4/PHASE4-STATUS.md) for the
> current counts and closure state. Where the product still needs a decision, the decision is in
> [`GAP-REMEDIATION-PLAN.md`](GAP-REMEDIATION-PLAN.md), not hidden in a table.

---

## 1. Executive summary

The inventory core is **52 logical entities across 10 domains** covering **86 physical tables** and
**69 named relationships**, with **26 invariants** and **16 state machines** captured in the JSON model.
Every physical core table is mapped exactly once in [`physical-coverage.md`](physical-coverage.md); the two
additional entities, `DocumentLink` and `SourceDocumentType`, name the existing `platform.document_link` and
the 0042 `platform.source_document_type` registry — the typed provenance mechanism that replaces the free-text
provenance seams (ledger slice 0042 + boundary/backfill/gate completion in P4-3b; see [phase4/provenance.md](phase4/provenance.md)).

Four planes replace the current ad-hoc collection of 86 tables:

| Plane | Entities | Rule |
|---|---|---|
| **Master/reference** | Item, ItemType, UnitOfMeasure, ItemInventoryPolicy, Location, Bin, InventoryStatus, Lot, Serial, reason/cost categories, agreements | No hard delete; stable identities; change of meaning requires a new identity (item type, costing method). |
| **Document intent** | Adjustments, transfers, transfer orders, worksheets, distributions, count plans/counts, cost versions, revaluations, landed costs, COGS adjustments, consignment transfers, imports | Editable until posted; **a document never owns stock quantity**. Posting is a command; posted documents are immutable and corrected by reversal. |
| **Append-only facts** | `InventoryTransaction` → `InventoryTransactionLine` → `InventoryTransactionDetail`; `CostLedgerEntry`; `CostLayerConsumption`; `SerialEvent`; `CountSnapshot`; `CountRecount` | Insert only. The ledger is the system of record; no updates/deletes, no client-set `posting_at`. |
| **Derived state / read models** | InventoryBalance(+bin/+lot), InventoryInTransit, commitments, ItemCost, CostLayer, serial projection, reports | Rebuildable from facts. Every row has a watermark (`last_ledger_sequence`/`last_cost_ledger_seq`); drift is an incident, never silently repaired into the ledger. |

Three rules carry most of the model:

1. **A stock position is an eight-column key** — `(tenant, item, location, inventory_status, ownership,
   qty_class, lot, serial)` with `NULLS NOT DISTINCT`. **Bin is not in that key**: it is an on-hand physical
   sub-position, tracked only in `InventoryTransactionDetail` and `InventoryBalanceBin`. Cost, availability
   and commitments are not bin-scoped (a bin-level allocation is an optional extension, not a fact).
2. **Quantity and value are separate ledgers with one cause.** `InventoryTransactionLine.qty_base`/`value_base`
   are signed; `CostLedgerEntry` records the value effect per movement; a pure movement (transfer, bin move,
   status change, ownership change) nets to zero at company level. `Available = GREATEST(On Hand − Committed, 0)`
   is derived, never an independently stored fact.
3. **Documents post once, facts never change.** `posted_transaction_id` identifies the one posting a document
   revision produced; correction is a compensating posting with `reversal_of_transaction_id` unique.
   Count snapshots are immutable revisions; recounts are append-only attempts; counts post one variance command.

**What the API review adds (historical baseline at `8058075`; current post-backlog state: 988 paths / 1,271 operations — see [BACKLOG-STATUS.md](BACKLOG-STATUS.md)):** the runtime OpenAPI is the usable client surface (983 paths / 1,261 operations at that baseline),
but it is not yet a safe contract to generate clients from. There are 239 duplicate normalised path shapes
(historical baseline review: 277 alias routes, 271 shadowed and 0 deprecated), idempotency was required on only 214 of 760 writes, 8 handlers
accept and discard `If-Match`, balance/commitment lists silently truncate at 100, 51 operations return untyped
master data, and the contract aggregate disagrees with runtime (1,270 vs 1,261 operations, 11 contract-only,
2 runtime-only `/mcp`). Full evidence: [`API-REVIEW.md`](API-REVIEW.md).

**What the NetSuite double-check adds:** the model matches documented inventory semantics (available/committed,
bin on-hand only, snapshot/variance counts, lot/serial, ownership, costing methods, immutability of method), but
three deliberate differences must be recorded: the repo allows partial transfer-order lines, one T-20 count
variance posting instead of up-to-two adjustments, and bin-level commitment allocations. The live Oracle TOC
also contains **more** inventory anchors than the repo's 1,348-topic catalogue: 1,829 SCM anchors excluding SCM
Mobile = 274 Item Record Management + 615 Inventory Management + 418 Manufacturing + 376 Vendors + 146 WMS; the
catalogue is 1,348 = 194 + 218 + 415 + 376 + 145. Per-area row sums give 1,335 overlap / 494 live-only / 13
catalogue-only (9 Item Record, 4 Inventory); **by distinct URL** the values are 1,337 / 492 / 8 because catalogue URLs
repeat across areas and two live Inventory URLs sit under Item. Most catalogue-only rows moved to another SCM book;
one has a same-title replacement and only one has no same-title live page. The earlier “1,348/1,348 accounted” claim
is internal accounting for an earlier snapshot, not evidence of live completeness. See
[`research/netsuite-reference.md`](research/netsuite-reference.md) and [`verification/04-netsuite.md`](verification/04-netsuite.md).

---

## 2. Scope and boundaries

**In scope:** `item_master` (21 tables), `traceability` registry + numbered inventory (7 physical tables in one
schema), `inventory_ledger` (22), `costing` (25), `counts` (6), `consigned` (5). These are the six modules
whose rows define what stock exists, where it is, who owns it, what it costs and what happened to it.

**Modelled as boundaries (referenced by IDs/labels, not re-created here):**

| Boundary | What it owns | How it meets the core |
|---|---|---|
| Procurement / receiving | purchase orders, item receipts, vendor returns, bills, landed-cost bridge | Receipts/returns call posting ports; produce T-01/T-02/T-03. `item_receipt` is not a stock balance. |
| Manufacturing | BOMs, work orders, assembly builds/unbuilds, WIP | Produces T-15..T-19 and component demand; uses inventory core for stock. |
| Warehouse management | tasks, waves, bins strategies, shipments | Never edits stock directly; tasks delegate to procurement/ledger/manufacturing; a completed task is not a ledger fact until the posting succeeds. |
| Replenishment / planning | demand/supply plans, ATP projections, allocation runs | Reads positions and produces projections/drafts; planning quantities are never posting authority. |
| Quality / pricing / extensions | inspections, pricing, warranty, UPC | Reference item/lot/location; quality hold is expressed through an `InventoryStatus`. |
| Platform | tenant, RBAC, approvals, number sequences, fiscal period, idempotency, outbox, audit, `document_link`, `source_document_type` | Cross-cutting owners; this model refers to them without redefining them. |

Boundary linkage is mostly **reference-data-strong and transaction-weak**: 82 boundary tables hold 166 FK
constraints into 10 core reference tables (item 54, location 43, UoM 22, bin 18, status 10, lot 8, cost category 4,
zone 3, reason code 2, category 2), but **no boundary table has an FK to a ledger transaction, cost entry, balance,
count or consignment document**. Fifteen boundary tables carry `posted_transaction_id` and 12 carry `serial_ids[]`
with no referential guarantee. That is the seam the `DocumentLink` entity and the source-document registry in
[`GAP-REMEDIATION-PLAN.md`](GAP-REMEDIATION-PLAN.md) are meant to close.

The 21 reporting views are read-only projections, not entities and not base tables; see §8.

---

## 3. How the model was derived

| Source | Use | Caveat |
|---|---|---|
| `deployment/runtime.openapi.json` (983 paths / 1,261 operations) + `app/api` | API-visible resource shapes, lifecycle actions, query/response conventions | Runtime spec is the client surface. Contract aggregate is governance only (1,270 ops; 11 contract-only, 2 runtime-only `/mcp`). |
| `app/modules/*/tables.py` + migrations `0004`–`0032` | As-built physical model: tables, keys, constraints, FKs, enums, triggers | Metadata and DDL disagree for `inventory_balance` (generated column, checks, names); migrations add 43 FKs absent from metadata (static installed total 218 + 43 = 261; 51 FK target tables). Treat migration DDL as runtime truth. |
| `design/DATA-MODEL.md` + `design/ARCHITECTURE.md` | Intended semantics, invariants, posting matrix | Intent, not evidence of what is running. Drift is listed in §9 and in `research/model-audit.md`. |
| Oracle NetSuite SCM help set `set_N1734902` | Reference vocabulary and normative behaviour | External reference, not a requirement to clone NetSuite. Live TOC has 1,829 anchors vs the repo catalogue's 1,348; the count gap is in §11. |
| `research/api-review.md`, `research/model-audit.md`, `research/netsuite-reference.md` | Detailed evidence behind every count in this document | Raw research is preserved under `research/`; this document is the review layer. |

**The three questions this model answers:** (1) what is the one authoritative shape of a stock position, its
movement and its cost; (2) which rows are facts versus documents versus rebuildable projections; (3) which
existing tables, names or writable paths must change before the model can be called coherent.

---

## 4. Conventions (binding on every entity)

| Topic | Rule |
|---|---|
| **Tenant** | Every entity is tenant-owned. All keys and natural uniques start with `tenant_id`; composite FKs are `(tenant_id, x_id) → (tenant_id, id)`; RLS applies on every table. FK-enforced edges cannot cross tenants even with raw SQL; logical references (`source_doc_id`, `posted_transaction_id`, cost links) are not yet protected until G-03/M-04 close them. `SYSTEM_TENANT_ID` reference rows are read-only to tenants. |
| **Identity** | Internal `id` is UUID (target UUIDv7; as-built code still uses UUID4) plus a tenant-scoped natural key: `item_number`, `document_number`, `count_number`, `code`, `lot_number`, `serial_number`. Business keys are immutable. |
| **Shared audit** | `created_at`/`updated_at` are timestamptz; `created_by`/`updated_by` reference app users; `version` increments on mutable aggregates. Append-only facts carry business timestamps (`posting_at`, `occurred_at`, `effective_date`) and no `version`. |
| **Soft delete** | Master data uses `is_active`/`is_inactive` or `inactive_at`; no hard deletes for masters/documents. Facts are append-only. A posted document is immutable; a reversal is a new fact. |
| **Quantity** | `NUMERIC(38,12)` in the item's base UoM. `qty_base = qty_uom × conversion_factor`; the source UoM, quantity and factor are stored on the line. Quantities are decimal strings on the wire; never floats. **Every read that exposes a quantity also exposes its UoM** (the current balance/count DTOs fail this). |
| **Value / money** | `NUMERIC(38,12)` in tenant base currency. The posting preserves `currency_code` + `exchange_rate` and transaction-currency value; valuation is base currency. No FX revaluation in Phase 1. Cost arithmetic uses Decimal, not floats. |
| **Time** | `transaction_date` is the business-effective `DATE`; `posting_at` is the immutable commit `TIMESTAMPTZ`; `snapshot_at`, `occurred_at`, `committed_at`, `effective_from/to` are separate concepts. The tenant timezone resolves civil-day/period boundaries. `ledger_sequence` is monotonic per tenant; costing order is `(transaction_date, ledger_sequence)`. No client-supplied `posting_at`. |
| **Enums and lookups** | Closed sets (document status, ownership, qty class, method, serial state) are TEXT + CHECK derived from one vocabulary; open tenant lookups are tables with `code/name/is_active` (reason, category, status, UoM, location). Don't add a new enum value in only one module (the 6-vs-7 `costing_method` split is the current example). |
| **Document numbers** | Human-facing per-tenant numbers when a doc type has them. Target: `NOT NULL` + `UNIQUE (tenant_id, document_number)`; as-built: nullable on all ledger/costing docs and non-unique on three costing docs — see G-09. |
| **Idempotency & concurrency** | **R-11 full policy (2026-12-28):** every mutating external write (`POST`/`PUT`/`PATCH`/`DELETE`) requires `Idempotency-Key` scoped by `(tenant, endpoint, key)`; stored-response replay on same key + same fingerprint and 409 on changed fingerprint are guaranteed for the 453 routes covered by R-11/tranche 2 (447 auto-wrapped + 6 manual; 448 R-11 + 5 tranche-2 writes); the 292 pre-R-11 handler-owned required routes keep their prior replay semantics (inventory-ledger legacy gaps: RESIDUAL-REGISTER §14, review 22 MAJOR-2); missing key is 400. 765 writes = 745 required / 0 optional / 20 documented exemptions (read-only POSTs, auth/session, MCP, single-use invitation accept, pre-tenant bootstrap). Mutable aggregates use optimistic `version`/`If-Match`; posting uses row-lock ordering plus cost-object advisory locks. **R-12 If-Match (tranche 2 + review 23 fixes, 2026-12-28):** optional `If-Match` is declared and enforced with atomic version guards on all spec-promised PATCH routes across FS-05/07/08/09/10/11/12/13/14, FS-04 worksheet refresh/reason-code/bulk PATCHes, and all FS-00 admin PATCH routes (users, roles, sso-connections, feature-flags/flags, tenant-settings; canonical + aliases); all 13 gap paths are closed (0 remain). Counts: 141 optional If-Match / 0 required, 107 paths, 232 schema-declared versioned GETs / 172 paths (GET 517), 97 versioned-GET paths without If-Match, 32 If-Match paths without a versioned GET (list-only/action/bulk surfaces). Stale → 412 `STALE_VERSION`; malformed/contradictory → 422 `PRECONDITION_INVALID` (existing per-module conventions retained; platform-extras 409 `VERSION_CONFLICT`). **Worksheet approval/SoD:** principal-bound approve/reject (no `approved_by` override) with default `INVENTORY_WORKSHEET` step role `admin`; **reporting refresh:** `SECURITY DEFINER` functions for the revenue feed under the non-owner app role. |
| **Provenance** | Every posted document has a unique `posted_transaction_id`; every transaction names a registered `source_doc_type` + `source_doc_id` (or explicitly `OPENING`/`GENERIC`). Cross-document links go through `DocumentLink`. As built at 0041: 32 ledger source literals + 3 event/boundary labels, free-text, no registry, no FKs on posted-transaction links. **P4-3/P4-3b (0042 + completion):** `platform.source_document_type` is the global 35-code registry; new ledger postings validate the source type and write `LEDGER_SOURCE` / `LEDGER_REVERSAL` edges; boundary writers adopt the DocumentLink helper; registry read API, `tools/provenance_checks.py` P-00..P-07, `tools/provenance_backfill.py` and CI wiring delivered. Legacy `source_doc_type`/`source_doc_id` columns and `QUALITY_HOLD:<status>` links are retained through the proposed deprecation window (earliest removal 2027-07-01, pending sign-off); posted-link FK enforcement is deliberately gate-only. |
| **Partitioning** | As-built at 0041: only `costing.cost_ledger_entry`, `cost_layer_consumption`, and `traceability.serial_number_history` were partitioned; the movement ledger is **not** (D-01: no ledger repartition without volume evidence). **At 0043 all six partitioned parents are covered** — including `platform.audit_event`, `platform.outbox_event`, `replenishment.demand_history` — each with a DEFAULT partition + monthly ensure function; `ledger`/`platform`/`replenishment.partition.maintenance` jobs are seeded/implemented and C-16/oracle/baseline accept contiguous extensions (minimum coverage 92 partitions at fresh head). Partition keys still leak into costing unique keys; maintenance needs the owner/migration DB role. |

---

## 5. Domain model at a glance

| Domain | Entities (n) | Physical tables | What it owns |
|---|---:|---:|---|
| Item & unit context | 7 | 21 | Item record + type/settings/UoM/matrix/kit/category identity |
| Storage & inventory status | 4 | 4 | Location hierarchy, zone, bin, status flags |
| Lot & serial traceability | 3 | 3 | Lot identity, serial projection, append-only serial history |
| Inventory ledger facts | 3 | 3 | Transaction header → line → detail |
| Current positions & commitments | 6 | 6 | Balance, bin/lot projections, in-transit, commitment + allocation |
| Stock-control documents | 7 | 13 | Adjustment, one-step transfer, transfer order, worksheet, distribution, import, reason |
| Counts & cycle counts | 5 | 6 | Plan, count, line, snapshot revision, recount |
| Costing & valuation | 13 | 25 | Cost objects/layers/journal, standards, revaluation, landed cost, COGS, variance |
| Consignment | 3 | 5 | Agreement + items, ownership transfer, consumption |
| Cross-cutting links & read models | 2 (+views) | 2* (`platform.document_link`, `platform.source_document_type`) | Typed provenance + source-document registry; reporting views are separate projections |

*`platform.document_link` and `platform.source_document_type` are existing platform tables outside the six-schema,
86-table core coverage; they are the 51st and 52nd entities. The left-hand counts above the line total **86 core tables
for 50 core entities**; adding both takes the model to 88 rows / 52 entities and is not part of the 86/86 coverage
claim. (Phase 4 P4-1 / `0041_group_average_consolidation` removed the repo-only `GroupAverageBalance` mirror
entity/table: the group-average cost object is the canonical `(item, location_costing_group)` `ItemCost` row and the
`/api/v1/group-average-balances` read derives from it. Phase 4 P4-3 / `0042_source_document_registry` added
`SourceDocumentType`: the global 35-code registry read by the ledger provenance path; `DocumentLink` now documents
the implemented `LEDGER_SOURCE` / `LEDGER_REVERSAL` edge semantics.)*

Full entity definitions, every key attribute, API surface and lifecycle are in
[`ENTITY-CATALOGUE.md`](ENTITY-CATALOGUE.md) and [`inventory-data-model.json`](inventory-data-model.json).
The core ERD in [`inventory-erd.mmd`](inventory-erd.mmd) shows 39 principal entities and 55 of the 69 principal
relationships (those whose supporting endpoints are omitted). The JSON's `relationships` list is **selective** and
carries enforcement labels (`fk`, `fk_migration`, `logical`, `derived`); the **complete as-built cross-entity FK
edge set** is in `foreign_key_appendix` — **151 edges over 135 entity pairs** (116 metadata + 35 migration), plus **43 migration-only constraints**
(35 of the 43 are cross-entity; 257 metadata + 43 = 300 installed core FKs at head 0047; the source registry and migrations 0043/0046 add no core FK and 0047 adds one non-core FK (`procurement.vendor_credit_line.location_id → traceability.location`), so the installed oracle total is 869; R-31 aligned metadata FK names to the installed 0044 DDL names, so `name_drifted_metadata_fks` is now empty — metadata-only alignment, no rename migration). The appendix is generated
from [`verification/fk_edges.json`](verification/fk_edges.json) and checked by the validator.

### 5.1 Item & unit context

`Item` is the stable identity; `ItemType` determines posting eligibility (`can_stock`, `requires_numbering`,
`requires_bom`, `is_charge_only`); `ItemInventoryPolicy` (1:1) owns costing method, bin/status obligations,
negative-stock policy and planning defaults; `ItemLocationPolicy` adds per-location overrides and bin defaults.
`ItemUom` binds the stock/purchase/sale/consumption roles and defaults; `UnitOfMeasure` is an exact conversion
family (`conversion_factor > 0`), never a per-transaction approximation. Categories, barcodes, aliases, matrix
members, kit/group and related items complete the aggregate (physical coverage marks all 21 tables).

Key rules: item type and costing method are immutable after stock exists; a stock posting requires a stockable
type; a kit/group parent is not stocked — its components are exploded to ledger lines; every item has one base
UoM and ledger quantities are always base units. `ItemInventoryPolicy.costing_method` and costing's vocabulary
must be the same seven-value enum (`AVERAGE, FIFO, LIFO, GROUP_AVERAGE, STANDARD, SPECIFIC, LOT`) — currently
item master omits `LOT`.

### 5.2 Storage & inventory status

`Location` is a tenant-owned hierarchy (`parent_id`, self-FK, cycle-guarded) with capability flags
(`is_bins_enabled`, `is_statuses_enabled`, `is_consignment_allowed`), timezone and exactly one bootstrap
`UNALLOCATED` sentinel. `Zone` groups bins (WMS concern); `Bin` belongs to one location and optionally one zone.
`InventoryStatus` is the single source for availability semantics: `is_committable`,
`is_available_for_allocation`, `is_sellable` (extension), `is_consigned`; exactly one default non-consigned status;
system statuses are protected.

Rules: a stock position carries `inventory_status_id`; a status change is qty-neutral (T-30), not a direct update;
a lot/serial/bin may not cross a location or status contrary to the line detail; unallocated stock is
bootstrap-only and must be fully distributed. **Bin is an on-hand-only dimension** — `InventoryBalanceBin` carries
quantity and last sequence only; `CommitmentAllocation.bin_id` is an explicit optional extension.

### 5.3 Lot & serial traceability

`Lot` is per item (`lot_number` unique per item, immutable, expiry >= manufacture, optional cost basis).
`Serial` is one physical unit per `(item, serial_number)` with a projection of state, location, bin, status,
ownership and last transaction; `SerialEvent` is append-only, partitioned by `occurred_at`, with from/to dimensions
and event type. A serial position has `qty_on_hand <= 1`; the projection must equal the latest event and serial
ledger detail; direct projection updates are blocked by trigger. Serial/lot are optional dimensions for their
tracked item types. Lot/serial adjustments are incremental (T-07), never absolute worksheets.

### 5.4 Inventory ledger facts

The posting substrate is always **one header → many signed lines → many physical details**:

- **Header** (`InventoryTransaction`): posting type `T-01..T-30`, business date, posting instant, per-tenant
  sequence, source document, reversal link, currency/rate, header totals, idempotency key, import/correlation.
- **Line** (`InventoryTransactionLine`): item × location × status × ownership × qty class × lot × serial, UoM
  presentation + base quantity, signed `value_base`/`value_txn`, `unit_cost`, movement type/direction, reason and
  source line. A line has either a non-zero qty movement or an explicit value-only movement type.
- **Detail** (`InventoryTransactionDetail`): bin/lot/serial/status/ownership split; detail sums to line.
  Target adds a unique detail key and a DB-checked non-zero line; as-built has neither.

`T-01..T-30` (30 codes) are the canonical posting vocabulary. T-04/05/06/19/24/25/26/27/28 are value-only; T-20 is
count variance; T-21–23 are consignment ownership events; T-29 bin transfer; T-30 status change. There is **no
T-31** in the DB check or runtime, despite the design and seed catalogue referencing an import type; imports must
be orchestrated as commands, not a phantom posting type. `movement_type` (30 values) classifies the line for
costing/GL; `movement_direction` is IN/OUT. See §9 and D-09/D-10.

**Ownership vs in-transit:** the canonical model uses ownership `OWNED | CONSIGNED` and expresses in-transit with
`qty_class='IN_TRANSIT'`. The as-built line CHECK also permits `ownership='IN_TRANSIT'` (legacy overlap) and
`inventory_balance` has no ownership CHECK. Normalise to the two-value ownership model; never use
`ownership='IN_TRANSIT'` alongside `qty_class='IN_TRANSIT'`.

### 5.5 Current positions & commitments

`InventoryBalance` is the position projection keyed by `(item, location, status, ownership, qty_class, lot?,
serial?)`, carrying `qty_on_hand`, `qty_committed`, generated `qty_available`, `qty_on_order`, `qty_backordered`,
`value_base`, `last_ledger_sequence`, `last_posting_at`. `InventoryBalanceBin` and `InventoryBalanceLot` are
separate quantity projections; `InventoryInTransit` is the per-transfer-order-line in-transit projection.
`InventoryCommitment` plus `CommitmentAllocation` hold reservations and optional physical allocation.

Rules: balances are rebuildable; **never read a balance as the authority for posting** — the posting engine must
lock and revalidate; every balance row has a last sequence and a reconcile definition. `qty_available` is generated
(`GREATEST(qty_on_hand - qty_committed, 0)`). `qty_committed` is the **outstanding** commitment: for each
`ACTIVE`/`PARTIALLY_FULFILLED` commitment at the key, `qty_committed − qty_fulfilled − released_qty`; `FULFILLED` and
`RELEASED` contribute zero. `qty_on_order` belongs to open supply documents **including approved purchase orders and
approved transfer orders**; `qty_backordered` belongs to commitments; `value_base` belongs to the cost sub-ledger. As
built, `qty_on_order` has no active writer, fulfilment does not decrement `balance.qty_committed`, and
`inventory_commitment_allocation` has no writer (G-09/G-10).
Commit only committable status and not underwater stock. Active commitments are unique per source line; target
allocations sum to no more than the commitment and serial allocation is unique while active. In-transit quantity is a
separate `qty_class` at destination (and a per-TO read row) — never on-hand at either location. See D-02/D-03/D-06.

### 5.6 Stock-control documents

| Document | Posting | Shape / purpose | Current speciality |
|---|---|---|---|
| `InventoryAdjustment` | T-07 incremental | header + lines; signed `qty_delta`; reason required; serial/lot use this path | Default correction/write-off path. |
| `InventoryTransfer` | T-09 one-step | source → destination offsetting pair; value conserved; no in-transit | Same-tenant, no COGS. |
| `TransferOrder` | T-10 fulfilment, T-11 receipt | approval → commit source + destination on-order; fulfilment → source on-hand out, destination in-transit; receipt → destination on-hand | As-built allows partial lines; NetSuite whole-line — open D-04. Header status is not linear: fulfilment and receipt have separate columns; no stage transaction link is stored (`posted_transaction_id` never written — M-14). |
| `InventoryWorksheet` | T-08 absolute | `system_qty` vs `new_qty`; delta posted | Prohibited for numbered, group-average, consigned stock (must be enforced). |
| `InventoryDistribution` | bootstrap distribution | move `UNALLOCATED` stock to real locations; SIMPLE or MANUAL | One-time bootstrap; must leave nothing at UNALLOCATED. |
| `ImportBatch` | orchestration, not a second ledger | batch + rows, per-row status/error; each row posts a command | As-built post path is broken — see G-06. |
| `InventoryReasonCode` | reference | code + type + account ref | Required for adjustment/count audit. |

All documents share one lifecycle in §6.3: edit in DRAFT, submit to PENDING_APPROVAL when required, APPROVED,
POSTED once, then REVERSED by a compensating posting. A document with `posted_transaction_id` is immutable.
`post` sets the transaction and document state in one DB transaction; no partial posting. See §6.1.

### 5.7 Counts & cycle counts

`CountPlan` is a recurring template (frequency, next_run_date, filters, blind/approval/zero flags; no time-of-day
fields). `InventoryCount` is one execution (MANUAL/CALCULATED/CYCLE), with `count_date`, `count_plan_id`, snapshot
instant, scope, blind/approval policy, variance account and approval/posting links. `InventoryCountLine` is keyed by
exact position (including bin/lot/serial/status/ownership) and stores snapshot + counted + generated variance.
`CountSnapshot` is an immutable snapshot revision (new row linked by `recalculated_from_id` on rejection; as-built
uniqueness includes `snapshot_at`, with no monotonic revision column); `CountRecount` is an append-only attempt; the
count has one `approved_at`/`approved_by` and one `posted_transaction_id` when a variance was posted.

Rules: counts cover **OWNED, ON_HAND** positions in the target (D-15; M-17/GAP G-11 adds `qty_class` and excludes
IN_TRANSIT; as-built counts have no qty_class and read IN_TRANSIT balances). Snapshot at start; never mutate snapshot
rows; captured counted quantity ≥ 0; cannot approve a count that would leave zero/negative stock under the blocking
policy; blind counts hide snapshot values until review. A posted count with non-zero variance has one T-20
transaction (open D-05 vs NetSuite's up-to-two adjustments); a zero-variance count may be POSTED with no
transaction. Count lines and target snapshots carry their capture `uom_id`; as-built snapshots lack it (M-01).
The as-built count engine is the most explicit state machine (it also has non-happy paths such as
`OPEN→CANCELLED`, `APPROVED→REJECTED` and `REJECTED→OPEN`); the JSON `inventory-count`, `count-line` and `count-plan`
machines mirror `COUNT_TRANSITIONS`, `LINE_TRANSITIONS` and `PLAN_TRANSITIONS` exactly, and the validator compares
them to the engine dicts. The service writes fewer edges than the engine declares (e.g. no line `APPROVED`), so
the engine is the transition allow-list, not proof that every action has a UI/API path.

### 5.8 Costing & valuation

Cost object = `(item, location or location-costing-group, optional lot/serial)`; `ItemCost` is the running
projection per object (method, qty, value, average, last purchase price, status); `CostLayer` holds FIFO/LIFO/
specific layers; `CostLayerConsumption` records layer usage; `CostLedgerEntry` is the append-only value journal;
`LocationCostingGroup` (+ member rows) defines the group; its group-average cost object is the
`(item, location_costing_group)` `ItemCost` row (`location_id NULL`, shared by the group's locations; no mirror
store since P4-1/0041); `CostVersion`/`StandardCost` hold
standards and rollups; `CostRevaluation` (T-24), `LandedCost` (T-26/T-27), `CogsAdjustment` (T-25), `CostVariance`
and `CostCategory` complete the sub-ledger.

Rules: value flows from the transaction that brings stock in (receipt cost, not vendor-bill cost); standard
changes revalue on-hand; recalculations append correction entries, never overwrite; layer remaining quantity/value
must reconcile to `ItemCost`; layer qty never negative; `CostLedgerEntry` is append-only; landed allocations sum to
their line amount, only on posted receipts, quantity never changes; exact `NUMERIC(38,12)` arithmetic no floats.
As-built gaps: FS-05 document transitions for revaluation/COGS only flip status and emit events (no T-24/T-25
posting), landed actuals post only from a procurement bridge; the former `GroupAverageBalance` mirror duplicate
was removed by P4-1/`0041_group_average_consolidation` (D-07). See G-07 and D-07.

### 5.9 Consignment

`ConsignmentAgreement` + item rows bind vendor, currency, status pair (consigned/owned) and item/location coverage.
`ConsignmentOwnershipTransfer` (T-21 receipt into consigned, T-22 consume-on-sale ownership transfer, T-23
adjustment) with lines carrying from/to ownership and status, quantity/value and serials; `ConsignmentConsumption`
records consumed qty/value per period and source transfer/vendor bill. Consigned stock is **not** a separate
balance table: it is the ledger `ownership='CONSIGNED'` dimension with a consigned `InventoryStatus`.

Rules: separate owned/consigned quantities and values; no worksheet for consigned; no assembly/manufacturing;
no status flip to transfer ownership — use T-22; ownership changes are always paired `-CONSIGNED/+OWNED`;
consumption source must tie to the transfer. G-08: consumption is not append-only and the module carries direct
procurement FKs (`vendor`, `vendor_bill`); move vendor-bill creation behind the boundary and consider making
consumption a fact.

### 5.10 Cross-cutting links and read models

`DocumentLink` is the typed provenance edge (`link_type`, from/to type+id, qty, amount). It replaces the
free-text `source_doc_type` literals, bare `source_doc_id`s, 15 boundary `posted_transaction_id` columns,
12 `serial_ids[]` arrays and non-FK lot references. In the current database `platform.document_link` exists, so
this is an adoption/integrity target, not a new table request. Because its ends are polymorphic
(`from_type,from_id` / `to_type,to_id`), it is an isolated box in the ERD — its edges are validated links, not a
fixed FK relationship.

**Implemented (P4-3 / 0042 + P4-3b completion, [phase4/provenance.md](phase4/provenance.md)):** `platform.source_document_type`
is the global 35-code vocabulary (no `tenant_id`/RLS/FK; system-seeded, read-only for tenants). `app/core/document_links.py`
validates codes and appends edges idempotently (`ON CONFLICT DO NOTHING` on `uq_document_link_key`). `LedgerService.post`
writes `LEDGER_SOURCE` (registered source document → `INVENTORY_TRANSACTION`, `qty`/`amount_base` = absolute header
totals) for every new posting with a source id and `LEDGER_REVERSAL` (original transaction → reversal transaction) when
`reversal_of_transaction_id` is set; unknown/inactive codes and an untyped `source_doc_id` are rejected 422. Value-document
reversals (`COST_REVALUATION_REVERSAL`, `COGS_ADJUSTMENT_REVERSAL`, `LANDED_COST_REVERSAL`) are compensating documents
with their own `LEDGER_SOURCE` edge. P4-3b added the registry read API (`GET /source-document-types`), boundary helper
adoption (counts, procurement, pricing, item master, quality), `tools/provenance_checks.py` P-00..P-07, an offline
`tools/provenance_backfill.py` (read-only dry-run default, deterministic links only, no ambiguous auto-match), CI wiring,
and the dated deprecation-window proposal. Legacy `inventory_transaction.source_doc_type/source_doc_id` columns and
`QUALITY_HOLD:<status>` links are retained through that window (earliest removal 2027-07-01, pending sign-off);
per-tenant registry extension is deferred; posted-link FK/validated-link enforcement is kept app-writer + read-only gate.

Reporting views are read-only projections. `v_stock_ledger` is a posting-line listing (not NetSuite's period
summary); `v_inventory_valuation_detail` is layer-based (not transaction-based); the report catalogue lacks the
export slug. Keep reports separate from authoritative reads; add `as_of`/freshness and pageable, typed rows
before treating them as public APIs. See §8 and G-11.

---

## 6. The inventory spine

> **End-to-end data flows are in [`DATA-FLOWS.md`](DATA-FLOWS.md)** — flow catalogue F-01..F-22, diagrams for posting/receipt/transfer/count/commitment/cost/import/standard-cost, read/outbox/reversal flows, flow-to-API map and as-built holes. This section is the normative posting spine; that file is the end-to-end map.

### 6.1 One posting path (normative)

1. **Command** — a document command (or an explicitly allowed generic posting/import row) authenticates the
   tenant principal, verifies scope and idempotency, locks the document, validates the state transition and
   resolves the posting plan (item type, location/bin/status obligations, UoM conversion, lot/serial, consignment,
   period).
2. **Plan** — explode kits/assemblies (if in boundary), normalise quantities to base UoM, compute signed movements
   over stock keys and detail splits. A posting has one header, sorted lines, and details whose sums equal lines.
3. **Value** — acquire cost-object advisory locks in deterministic order, compute unit costs and layer changes,
   produce signed `value_base` per line plus `CostLedgerEntry`/layer actions and finance intents.
4. **Append** — insert transaction, lines, details; update balances/bin/lot in deterministic order; update cost
   state; update document + source quantities/status; enqueue outbox/audit/finance intents; store idempotent
   response; commit once.
5. **After commit** — outbox relay, recalc jobs, projections, metrics. Jobs never make a posting valid; a failed
   job cannot unpost.
6. **Reverse** — only through a new transaction with `reversal_of_transaction_id` set; posted docs are never
   edited. Reversal checks dependants and period; if consumed layers require, a residual cost adjustment is a
   separate explicit fact.

The model requires **one posting service** for all value-only documents too (cost revaluation, COGS adjustment,
landed cost). The as-built partial paths violate this.

### 6.2 State equations

For every position key `k` (item/location/status/ownership/qty_class/lot/serial):

- `InventoryBalance.qty_on_hand(k) = Σ InventoryTransactionLine.qty_base (signed, matching k, movement is physical)`
- `InventoryBalance.qty_committed(k) = Σ (qty_committed − qty_fulfilled − released_qty)` over commitments at the
  key with status `ACTIVE` or `PARTIALLY_FULFILLED`; `FULFILLED`/`RELEASED` contribute zero — target. As built the
  balance is mutated directly and fulfilment does not decrement it; reconcile against the target (C-06).
- `InventoryBalance.qty_available = GREATEST(qty_on_hand − qty_committed, 0)` (generated).
- `Σ InventoryBalanceBin.qty_on_hand (same non-bin key) = InventoryBalance.qty_on_hand`.
- `Σ InventoryTransactionDetail.qty_base (line) = InventoryTransactionLine.qty_base`;
  `Σ line.qty_base = header.total_qty_base`; same for value.
- `Σ CostLedgerEntry.value_delta (cost object) = ItemCost.value_base = Σ open/closed layer value_remaining`; for
  group-average, the `(item, location_costing_group)` `ItemCost` row is the group-level projection
  (`/api/v1/group-average-balances` derives from it; no mirror store since P4-1/0041).
- `transfer_order_line.qty_in_transit = qty_fulfilled − qty_received`; per-line `InventoryInTransit` agrees.
- `InventoryCountLine.variance_qty = counted_qty − snapshot_qty`; a count's T-20 posting equals the approved
  variance for each key.
- `Serial` position: qty <= 1; projection equals latest `SerialEvent` and serial detail.
- Master truth: for every source line with an active commitment, `qty_fulfilled + released_qty + qty_backordered ≤
  qty_committed`; `released_qty` and backordered are mutually consistent.

These are **reconcile contracts**, not a license to compute in a request path. Any read model has one owner and a
watermark; reconcile repair rewrites read models only, never the ledger.

### 6.3 Document lifecycle

`DRAFT → PENDING_APPROVAL → APPROVED → POSTED → REVERSED` (plus `DRAFT/APPROVED → VOID` pre-posting and
`CANCELLED` for unapproved variants). Posting is allowed from DRAFT/PENDING_APPROVAL/APPROVED only when policy
permits no approval; the posting service still enforces the transitions. A posted document is immutable; only
reversal is allowed, and only if no un-reversed dependant exists. One `posted_transaction_id` per document and one
`reversal_of_transaction_id` per transaction. `TransferOrder` has **three separate state fields** — header
`status`, `fulfilment_status`, `receipt_status` — not one linear state; as built, header status never writes
`PARTIALLY_FULFILLED`/`RECEIVED`, and the receipt column never writes `RECEIVED`. `InventoryCount` has the graph in
§6.4; `CostVersion`, `ItemCost`, `ImportBatch`, `ConsignmentAgreement` and `InventoryCommitment` have the transitions
in the JSON `state_machines` array. Target-only states are labelled in the JSON machine notes; do not treat them
as as-built behaviour.

**Transition table is code, not prose.** Counts already use explicit transition dicts; the ledger's eight document
statuses should use the same pattern and a DB CHECK. As-built statuses have no CHECK on those columns.

### 6.4 Count lifecycle (the as-built reference state machine)

The count lifecycle is **not just the happy path**. The JSON `inventory-count` machine is an exact mirror of
`counts/engine.py` `COUNT_TRANSITIONS`: `DRAFT→OPEN/CANCELLED`; `OPEN→COUNTING/CANCELLED/OPEN`;
`COUNTING→PENDING_REVIEW/COUNTING/CANCELLED/REJECTED`; `PENDING_REVIEW→APPROVED/REJECTED/COUNTING`;
`APPROVED→POSTED/REJECTED/CANCELLED`; `REJECTED→OPEN/COUNTING/CANCELLED`; `POSTED` and `CANCELLED` are terminal.
The `count-line` machine mirrors `LINE_TRANSITIONS`: `PENDING→COUNTED/RECOUNT_REQUIRED`;
`COUNTED→PENDING/COUNTED/RECOUNT_REQUIRED`; `RECOUNT_REQUIRED→COUNTED/RECOUNT_REQUIRED`;
`REJECTED→RECOUNT_REQUIRED`; `APPROVED` has no incoming transition. `count-plan` mirrors `PLAN_TRANSITIONS`.
The service writes fewer edges than the engine allows (line approval/rejection are declared but not written by
current capture code), and `CANCELLED` has no public API path despite being allowed by the engine — do not mistake
the engine allow-list for delivered capability.

Recount rows are append-only and ordered by `attempt`. A snapshot recalculation inserts a new `CountSnapshot`
revision linked from `recalculated_from_id`; it never mutates prior rows. Blind counts must mask snapshot
quantities on reads; approval cannot yield zero/negative on-hand under blocking negative policy (as-built does
not test this at approval). These are the rules other document families should copy.

### 6.5 Cost and value flow

- Receipts bring value in at receipt cost; vendor bill is a value reclassification and never re-costs received
  inventory. Standard → standard cost + purchase-price variance; average → moving average; FIFO/LIFO → layers;
  specific/lot → layer per identity.
- Issues consume current method cost; pure moves carry value with no company-level gain/loss; returns at original
  cost when traceable; standard revaluation posts T-24; recalculations append T-25/COGS adjustments.
- Landed cost: allocate actual/estimate to posted receipt lines by WEIGHT/QUANTITY/AMOUNT/PER_LINE; sum exactly to
  line amount; quantity unchanged.
- Cost object identity: `(item, location)` for average/FIFO/LIFO/standard; `(item, location-costing-group)` for
  group average; plus lot/serial for specific/lot. One object has one method; method is immutable.
- Recalculation is append-only and ordered by `(transaction_date, ledger_sequence)`; it never rewrites history.

---

## 7. Invariants

The machine-readable JSON has full statements and enforcement notes; this is the review list. IDs are stable
across the model, API review and gap plan.

| ID | Invariant | Enforcement (target) |
|---|---|---|
| INV-01 | Tenant isolation on every key/FK/RLS | Composite FKs + RLS + tests |
| INV-02 | Stable UUID + immutable tenant-scoped natural key | UNIQUE + immutability rules |
| INV-03 | Stock key = item, location, status, ownership, qty_class, lot, serial (bin separate, on-hand only) | UNIQUE NULLS NOT DISTINCT + validation |
| INV-04 | Append-only txn→line→detail; sums reconcile; pure moves net zero | Append-only grants/triggers + posting + reconcile |
| INV-05 | Signed qty/value; cost journal agrees with line value | Posting plans + cost test + reconcile |
| INV-06 | Balance derived from ledger/commitments; available generated and non-negative; on-hand negative only by policy | Generated column + CHECK + reconcile |
| INV-07 | Sum bin on-hand = balance on-hand; bins have no cost/commitment | Detail posting + reconcile |
| INV-08 | Serial qty ≤ 1; projection = latest event/detail; no direct update | CHECK + trigger + append-only history |
| INV-09 | Lot per item, immutable unique number, expiry ≥ manufacture, FEFO active only | UNIQUE/CHECK + queries + reconcile |
| INV-10 | Post once; posted immutable; correction by reversal; unique reversal; dependant guard | Unique index + state machine + guards |
| INV-11 | Idempotent commands; replay same fingerprint; conflict on reuse; 7-day retention | Idempotency ledger + posted_txn unique |
| INV-12 | Reconcile all derived quantities; drift is incident; repair read models only | Jobs + audit + gate |
| INV-13 | NUMERIC(38,12) base UoM; qty_base = qty_uom × factor; UoM on every quantity read (count lines/snapshots carry uom_id) | NUMERIC + validation + DTO |
| INV-14 | business date vs commit instant; per-tenant sequence; costing order; period gate; no client posting_at | Sequence uniques + period gate + posting |
| INV-15 | Counts cover OWNED ON_HAND (D-15); immutable snapshot revisions; variance = counted − snapshot; POSTED non-zero variance has one T-20 (zero variance may have none); zero/negative guard; blind masking | Append-only + state machine + posting |
| INV-16 | Count plan template separate from count execution; generation copies scope; exact position key; UoM on line | FK + copy-on-generate + unique key |
| INV-17 | One ItemCost per cost object; layers reconcile; append-only cost journal; recalc appends only | Unique keys + checks + append-only + reconcile |
| INV-18 | Cost method immutable and one seven-value vocabulary across item + costing | Trigger + single enum source |
| INV-19 | Standards don't overlap; activation requires approval; standard changes post T-24; variances in cause period | Overlap guard + state + posting |
| INV-20 | Landed allocations sum to line amount, posted receipts only, no qty change, actual replaces estimate | Sum constraint + posting + reconcile |
| INV-21 | One active commitment per source line; active allocation sum ≤ committed; serial allocated once; derive balance qty_committed | Partial unique + checks + reconcile |
| INV-22 | One in-transit interpretation; qty_class=IN_TRANSIT at destination; TO line formula; no negative | Posting template + CHECK + reconcile |
| INV-23 | Ownership first-class; owned/consigned separate; T-21/22/23 for consignment; consigned count variance if enabled is T-23, never T-20; no status flip; no worksheet/manufacturing | Ledger templates + guards |
| INV-24 | Registered source-doc provenance + unique posted link + DocumentLink (P4-3/P4-3b: registry + ledger `LEDGER_SOURCE`/`LEDGER_REVERSAL` edges + boundary helper adoption + P-00..P-07 gate + backfill tool; legacy columns/`QUALITY_HOLD` retained, posted-link FK gate-only) | Registry + unique + link |
| INV-25 | Imports are per-row idempotent commands; record transaction id; no partial rollback | Row state machine + idempotency + link |
| INV-26 | Reporting read-only, fresh, non-authoritative; materialised views have owner + staleness | SELECT grants + freshness contract |

**How to test the model:** the model's gateable assertions are the `statement` text in
`inventory-data-model.json.invariants` plus the state machines. The minimum acceptance suite should cover:
tenant-pair isolation, duplicate posting/replay, reversal with dependants, ledger→balance rebuild, bin/lot/serial
conservation, count snapshot/recount/variance, cost layer/ItemCost reconciliation, landed allocation totals,
commitment/allocation conservation, consignment ownership, in-transit arithmetic and report freshness.

---

## 8. API alignment: what the review found

The complete review is [`API-REVIEW.md`](API-REVIEW.md) (curated) and [`research/api-review.md`](research/api-review.md)
(280 lines, evidence). The model is aligned to the **runtime** spec, not the contract aggregate.

**Conventions the model adopts from the API (and must carry into DTOs):**

- Base path `/api/v1`; tenant from JWT `tid` or X-API-Key row, never a request parameter; RLS `set_config`.
- `Idempotency-Key` on every mutating external write (R-11; read-only POSTs/auth/session/MCP/invitation-accept/pre-tenant-bootstrap exempt); canonical body fingerprint; replay + 409 on mismatch.
- Decimal quantities/money as decimal strings; `YYYY-MM-DD` dates, ISO timestamps; UUID ids.
- `application/problem+json` errors with stable `code`, `message`, `details`, correlation/trace ids.
- Cursor pagination for large ledgers; ledger sequence as value; explicit `next_cursor`; no silent caps.
- Command responses carry ids/statuses (and should echo the resulting transaction/document), but **the DTOs must
  not be the schema** — the model is authoritative.

**Most important API defects affecting the model (historical baseline — all verified at `8058075`; many are superseded by later phases/backlog tranche 1 — current residuals are in [RESIDUAL-REGISTER.md](RESIDUAL-REGISTER.md) §2, [BACKLOG-STATUS.md](BACKLOG-STATUS.md) and [BACKLOG-API-AUDIT.md](BACKLOG-API-AUDIT.md)):**

| # | Finding | Consequence for the model |
|---|---|---|
| A-01 | 239 duplicate normalised path shapes / 478 path templates; 277 alias routes, 271 shadowed by earlier handlers, 0 deprecated | One canonical path per operation; delete/alias-deprecate after codegen gate. Core IDs parse differently by resource. |
| A-02 | Contract 992 paths/1,270 ops vs runtime 983/1,261; 11 contract-only (5 malformed double-prefixed skeletons), 2 runtime-only `/mcp`; `Problem` schema disagrees. All 99 x-skeleton ops have placeholder 200 responses with no schema; 88 are mounted; 31 mounted item-master writes lack contract request bodies | Do not publish the aggregate as client spec. Replace placeholder/body gaps, not just flags. |
| A-03 | Idempotency: 214/760 writes require header, 262 optional, 284 absent; inventory-ledger and item-master declare optional but runtime dependency returns 400 when missing **(historical; R-11 full policy now requires `Idempotency-Key` on every mutating write; tranche 2 current: 765 writes = 745 required / 0 optional / 20 documented exemptions — read-only POSTs, auth/session, MCP, single-use invitation accept, pre-tenant bootstrap)** | Make model-mandated commands require the key in spec and code; align generated clients. |
| A-04 | `If-Match` on 39 writes, all optional; 8 item-master handlers `del if_match`; four different missing/malformed/mismatch outcomes; counts/consigned have none **(historical; tranche 2 enforces optional If-Match on all spec-promised PATCH routes across FS-05/07/08/09/10/11/12/13/14 + FS-04 refresh, closes all 5 gap paths, and reaches 129 optional / 0 required; per-module error conventions documented in BACKLOG-API-AUDIT §A.5 + RESIDUAL-REGISTER §15)** | Model requires optimistic version/If-Match on mutable aggregates; fix the handlers and standardize 412/428. |
| A-05 | Pagination: 39 cursor vs 25 offset ops; 160 page schemas; `/inventory/balances` and `/inventory/commitments` hard-cap at 100 with `next_cursor=null`; counts lists cannot page | Read-model API must be complete/paged; never present truncated results as `count`. |
| A-06 | 51 declared ops return untyped `TraceabilityResponse` (44 reachable) and 194 return `ManufacturingResponse` (128 reachable); 115 loose request schemas across 280 declared write ops (189 reachable); 419/870 schemas declare no required fields | Master data in the model needs typed DTOs; the model's fields cannot be inferred from many current schemas. |
| A-07 | Balances/availability/count lines omit UoM and currency; CountLineOut drops `uom_id`; balance DTOs are ID-only; no name fields except reports | Add `base_uom_id`/UoM and cost currency to reads; expose names via typed lookups or reporting contract. |
| A-08 | CountCreate allows only MANUAL/CALCULATED, while plan generation writes CYCLE; no count cancel endpoint; CountPlan has both `next_run_date` and computed `next_count_date` | Align count type enum, add cancel path or remove state; one date concept. |
| A-09 | Three transfer representations (one-step, transfer order, consignment transfers) + two in-transit representations; two absolute-stock documents (worksheet vs count); commitments duplicated; recalculation has 3 entry points | Resolve ownership/interpretation per D-02/03/05; name canonical journey per use case. |
| A-10 | `source_doc_type` free text (32 ledger literals + 3 event/boundary labels; registry added at 0042), 5 ledger docs' posted_transaction_id not unique (15/26 carrying tables lack a unique constraint), 15 boundary columns; report catalogue has no export slug | Add source registry + DocumentLink (first ledger slice at 0042); make posted links unique; fix report catalogue; migrate boundary/free-text writers in P4-3b. |
| A-11 | Contract loses security on 110/1,270 ops (99 runtime-authenticated); undefined `SuperAdminToken` scheme in 3 bootstrap ops; contract `GET /api/v1/reports/stock-ledger` requires `reporting.cost.view` but code enforces only `reporting.read` on a cost-visible view | Treat runtime security as authoritative for clients; fix contract security or the handler; add a cost-scope regression test. |

The **core inventory** endpoints are reasonably typed (ledger transactions/lines/details, counts, cost layers);
the weakest contracts are master data, consignment, procurement and manufacturing. The review's practical rule:
generate clients from `deployment/runtime.openapi.json` today; do not merge tags/error models from the aggregate.
Headline API counts are declaration counts and include 271 shadowed alias ops; the reachability-adjusted figures are in
[`API-REVIEW.md`](API-REVIEW.md) §1 and the verification report.

---

## 9. As-built gaps and target corrections

These are **actual differences** between the implementation at `8058075` and the intended model. The
prioritised remediation/reorganization plan is [`GAP-REMEDIATION-PLAN.md`](GAP-REMEDIATION-PLAN.md); the detailed
evidence is [`research/model-audit.md`](research/model-audit.md).

| # | As-built | Target / why it matters |
|---|---|---|
| G-01 | Ledger txn/line/detail are not partitioned; costing/serial history are partitioned with hard-coded windows and no maintenance worker | Decide D-01. If partitioned, add maintenance; if not, stop partitioning costing uniques around it. |
| G-02 | `inventory_balance` metadata vs 0010 DDL drift (generated column, missing/extra checks, different names) | One DDL source; regenerate metadata; re-run schema tests. |
| G-03 | Residual state projections have no FKs to item/location/status (balances, commitments, in-transit); 5 ledger docs' posted_transaction_id is not unique and no posted-transaction link is an FK (15/26 carrying tables lack a unique constraint) | Add composite FKs and unique posted links in an additive migration after backfill. |
| G-04 | Ledger docs have no immutable-after-posting trigger; append-only grants only on the three ledger tables; no line qty<>0 check; 8 status columns lack CHECK | Add checks/guards; derive status lists from one vocabulary. |
| G-05 | `inventory_commitment_allocation` has no PK; source uniqueness is unconditional + partial duplicate; duplicate serial indexes | Add PK; choose one active-source rule; dedupe indexes. |
| G-06 | Imports: no T-31; `post_import` creates DRAFT adjustments then marks rows/batch POSTED without posting; `inventory_transaction_id` unused | Rebuild import as batch-of-commands (INV-25); do not report posted until transactions exist. |
| G-07 | FS-05 revaluation/COGS "post" only flips status/emits event; landed actuals post only from procurement bridge; `GroupAverageBalance` duplicate (mirror removed by P4-1/0041) | One posting service for all value docs; single canonical cost store; reconcile. |
| G-08 | Consignment consumption not append-only; direct procurement FKs; transfer line lot/status/serial FKs missing | Boundary contract + append-only consumption or derive; add FKs. |
| G-09 | Document numbers nullable on 8 ledger/costing docs, non-unique on 3 costing docs; no COMMENT ON; UUID4; `ledger_sequence` INTEGER from max()+1 with only per-key lock | Decide target: UUIDv7/BIGINT sequence, non-null unique doc numbers, one generator; fix concurrency. |
| G-10 | Counts tautology `snapshot_qty = snapshot_qty`; counted_qty >= 0 unconditional; snapshot UoM absent; count/transfer lot-serial FKs absent | Fix check, add UoM on snapshot, add FKs; test negative approval guard. |
| G-11 | Reporting: `v_stock_ledger` is posting-line not period summary; `v_inventory_valuation_detail` layer-based not transaction-based; no Inventory Revenue/Revenue Detail; no report slug in catalogue | Rename/re-spec reports; add missing report or record deferral; add slug + typed rows. |
| G-12 | NetSuite reference: live TOC 1,829 anchors vs 1,348 catalogue; Inventory Status 404 gap stale; missing status cluster, quality/warranty/smart-count etc. | Re-crawl / explicitly bound source universe; do not claim live exhaustiveness. |
| G-13 | API contract issues A-01..A-10 above | Fix before SDK generation; model documents the target invariants, not the current permissive schema. |

**Independent verification additions (2026-12-23; full detail in [`GAP-REMEDIATION-PLAN.md`](GAP-REMEDIATION-PLAN.md) rev 2 and [`verification/03-gap-plan.md`](verification/03-gap-plan.md)):**
group-average costing is broken (adapter never passes the group id; `CostObject` rejects `GROUP_AVERAGE`; no
`GroupAverageBalance` writer); `inventory_commitment_allocation` has no application writer and `reallocate` is a
no-op; counts have no `qty_class`, read IN_TRANSIT balances and post them as ON_HAND; serial `current_bin_id` and
history bin fields are never written and IN_TRANSIT serial state never set; many projections are unowned (in-transit
value/expected date, balance-lot expiry, `qty_closed`, `qty_backordered`, `qty_on_order`); existing reconcile jobs/tests
use line- or incomplete-detail grain; the Phase 0 "freeze with existing flags" is not implementable without code
changes (no ledger flag; costing flag blocks reads and not jobs/bridge). Installed-FK count is **261** (218 metadata +
43 migration-only), 51 target tables. **Second independent review (06, 2026-12-23) added:** manufacturing/WIP
breakage (T-19 close cannot post; WO component commitments are never consumed/released; T-15..T-18 emit no events)
→ M-22; the fiscal-period gate is absent (`fiscal_period_id` never written/checked) → M-23; CostVersion activation
does not create T-24 and ACTIVE→SUPERSEDED is unreachable → M-24; T-29/T-30/bootstrap distribution and standard-cost
version flows were added to DATA-FLOWS (F-19..F-22).

**What not to change lightly:** the 4-plane split, the composite-tenant FK discipline, signed movements, generated
availability, immutable snapshots, cost journal append-only, ownership dimension, and the explicit count state
machine are good. The target keeps them.

---

## 10. Decisions needed before implementation

These are recorded with recommendation in the JSON `open_decisions`; the gap/reorg plan sequences them.

| ID | Decision | Recommendation |
|---|---|---|
| D-01 | Ledger partitioning and maintenance ownership | Decide explicitly; add maintenance or revert partition compromises. |
| D-02 | Authoritative in-transit representation | Ledger balance `qty_class=IN_TRANSIT`; `InventoryInTransit` is per-TO read model. |
| D-03 | Commitment source of truth | Commitment + allocation source; balance.qty_committed derived. |
| D-04 | Transfer-order partial lines | Keep only as explicit tested extension; otherwise enforce whole-line. |
| D-05 | Count variance one T-20 vs two adjustments | One atomic T-20 unless GL requires split; document/test. |
| D-06 | Bin-level allocations | Optional hint only; no availability/cost authority. |
| D-07 | Canonical cost store | ItemCost projection + cost journal/layers facts; group-average is group projection. |
| D-08 | Costing method vocabulary | One 7-value enum (incl. LOT); derive checks from it. |
| D-09 | Provenance / FK policy | Source-doc registry + DocumentLink; unique posted_transaction_id; validate logical links. **First slice implemented 0042:** 35-code `platform.source_document_type` + ledger `LEDGER_SOURCE`/`LEDGER_REVERSAL` edges; legacy columns retained; boundary/free-text migration, backfill and posted-transaction FK validation remain P4-3b. |
| D-10 | Imports | Orchestration over row commands; no fake POSTED. |
| D-11 | Consignment module seam | Ownership dimension in ledger; procurement boundary; append-only/derived consumption. |
| D-12 | Count create/cancel/negative policy | CYCLE valid; add cancel or remove state; approve guard. |
| D-13 | Reporting public contract | Typed schemas + freshness/as_of + slug; views internal. |
| D-14 | IDs/sequences and one DDL source | UUIDv7 + BIGINT per-tenant sequence; generate metadata/migrations from one source. |
| D-15 | Consigned positions in counts | Exclude CONSIGNED from count scope (owned ON_HAND only); if consigned counts are required, post variance through T-23, never T-20. |

---

## 11. NetSuite double-check (summary)

Checked live 2026-12-22 and independently re-verified 2026-12-23 from `set_N1734902`; full detail, **28-row**
traceability table and 44 page sources are in [`research/netsuite-reference.md`](research/netsuite-reference.md);
the independent recheck is [`verification/04-netsuite.md`](verification/04-netsuite.md).

**Confirmed semantics used by the model:** `Available = On Hand − Committed` (never negative, no commit when
underwater); on-hand includes committed; on-order from approved POs **and approved transfer orders**; backordered
from committed unfilled; bins track **on-hand only** (not cost/committed/available); inventory status has separate
available-for-commitment / available-for-allocation flags; statuses lock after use; count snapshot → approve/reject
→ variance; lot/serial rules and advanced detail sums to line; transfers: one-step vs transfer order (commit,
fulfil → in transit, receipt, no COGS); adjustments incremental vs worksheet absolute; costing methods immutable,
receipt cost timing, standard costing 7 dp; consignment ownership rules/limitations.

**Material additions from the independent recheck** (now recorded in the reference addendum; not all encoded as
guards in this model yet):

- **In-transit ownership/incoterms:** EXW-style ownership at shipping vs DAP-style ownership at receipt changes
  on-hand/in-transit/on-order and GL timing (`section_4813066512`). The model has
  `transfer_order.in_transit_ownership` (`SOURCE`/`DESTINATION`) but as-built fulfilment never applies it (G-14).
- **Group-average restrictions:** no Inventory Adjustment Worksheets for group-average items, Multi-Location
  required, a missing costing group falls back to Average (`section_4345703444`). As-built group-average posting is
  broken independently (G-08).
- **Worksheet restrictions:** LIFO/FIFO cost is averaged and costing history lost; inactive items excluded;
  1,000-line limit (`section_161981128590`). **As built at 0043 (P4-5a):** lot/serial/numbered, inactive and
  consigned/non-`OWNED` worksheet lines are rejected (`422 PROHIBITED_WORKSHEET_ITEM`), the 1,000-line cap is
  enforced (`422 WORKSHEET_LINE_LIMIT_EXCEEDED`), `worksheet_type` is validated (`422 INVALID_WORKSHEET_TYPE`),
  snapshot drift is rejected (`409 WORKSHEET_SNAPSHOT_DRIFT`, optional tolerance default 1e-12), and group-average
  items are rejected at posting (`409 COSTING_ERROR`). Service + post + ledger T-08 re-validation only (no DB
  trigger). **Post-closure 2026-12-28 (review 20):** FIFO/LIFO worksheets now **average cost and lose
  costing history** per NetSuite (`section_161981128590`): T-08 on FIFO/LIFO consumes all open layers
  fully, creates one new layer at the current average (target > 0) and posts one aggregate IN/OUT cost
  entry; T-07/T-20/T-23/transfers keep normal layer costing. The pre-existing multi-layer FIFO/LIFO
  outbound uniqueness defect (one OUT entry per consumed layer vs `uq_entry_line_run`) was fixed
  2026-12-28 (review 19): one aggregate OUT cost entry per ledger line/movement per INV-17
  (weighted-average unit cost), final layer state persisted from `new_layers`, per-layer
  `cost_layer_consumption` rows with monotonic `consumption_seq` linked to the aggregate entry;
  REVALUE/LANDED now update layer values. Follow-up fixes: exact consumed value is carried into paired
  transfer inbound legs and outbound reversals (T-09 header 0 exactly; partial reversal exact — no
  5e-12 drift); C-10 allows an underwater negative layer-method position only when layers sum 0 qty / 0
  value (new underwater metrics); layered postings take an explicit item-level `cost-object:{tenant}:{item}`
  advisory lock sorted before balance locks. Backlog tranche 1 (review 21): partial-layer takes now use
  the FS-05 §5.4 value ratio (no 1e-12 drift), paired-transfer estimated sources propagate `estimated=true`
  to destination entries/layers, and `inventory_transaction.cost_estimated` + line `cost_estimated` persist
  the costing result. Remaining notes: reversal restores value via a compensating entry not the original
  layer split (history not restored); reversal of an estimated WARN T-09 leaves source layers 12/90 vs
  item_cost 10/70 (pre-existing exact reversal carry + estimated remainder; positive-position layer
  projection mismatch on such a tenant — non-blocking note, owner costing); item-level lock is coarser
  than per-cost-object.
- **Consignment limits are broader than listed above:** no landed cost (actual or estimated), no vendor prepayment,
  no standalone vendor credits, no Bill in Advance of Receipt, no auto-generated POs for special/drop-ship/
  requisition demand; purchase contracts must be wholly consigned (`section_0218113017`). The model's list is
  partial; extend it before using consignment as a parity gate.
- **Landed cost:** documents and allocations are mapped, but the reference brief did not verify allocation
  behaviour, actual-vs-estimated treatment or cost-timing details. Treat those semantics as repo design pending a
  targeted NetSuite read; README no longer claims they are fully verified.

**Deliberate differences to decide or record (not silently copy NetSuite):**

1. **Transfer-order line atomicity** — repo allows partial fulfilment/receipt; NetSuite requires whole-line. (D-04)
2. **Count variance** — repo posts one T-20 variance transaction per count; NetSuite may create one positive and
   one negative adjustment. (D-05)
3. **Count approval** — repo does not itself reject zero/negative; NetSuite forbids approving a count leading to
   zero or negative stock. Add approval-time guard or document negative-policy delegation. Counts also cover
   CONSIGNED lines in the schema while T-20 rejects them; D-15 recommends owned-only scope.
4. **Bin-level allocations** — `inventory_commitment_allocation.bin_id` is an extension beyond on-hand-only bins.
   (D-06)
5. **Cost accounting status** — repo ItemCost CURRENT/PENDING_RECALC/UNDERWATER does not map one-to-one to
   NetSuite Pending/Processing/Complete/Failed; document the mapping or expose job-state.
6. **Reporting definitions** — `v_stock_ledger` is a posting-line listing, not NetSuite's period summary;
   `v_inventory_valuation_detail` is layer-based, not transaction-based; Inventory Revenue/Revenue Detail absent.
7. **Precision / negative policy** — NUMERIC(38,12) differs from NetSuite's currency-format precision. As built,
   `_negative_policy` ignores transaction type and tenant provisioning seeds **BLOCK for all posting types**; the
   design's default WARN for adjustments/imports is **not implemented**. NetSuite warns and estimates; `ALLOW` plus
   underwater true-up must be tested.
8. **Feature tiers** — repo treats bins/status/lots/serials/counts as independently enableable; NetSuite uses
   Advanced Bin/Numbered prerequisites. Record as deliberate simplification.
9. **Guard coverage** — originally only assembly/WMS status-flip/T-20 consigned guards were found. **At 0043
   (P4-5a/P4-5b) the worksheet guards exist** (lot/serial/numbered/inactive/consigned, 1,000-line cap,
   `worksheet_type`, snapshot drift, group-average post rejection — see above), implemented in service/post +
   ledger T-08 re-validation with no DB CHECK/trigger. Remaining gaps: approval/SoD (`inventory.worksheet.approve`
   unused; single-step post), `WorksheetLineOut` omitting `ownership`/`uom_id`, `variance_qty` app-computed.
   The FS-05 multi-layer FIFO/LIFO outbound uniqueness defect was fixed 2026-12-28 (review 19), and the
   follow-ups were fixed/implemented post-closure 2026-12-28 (review 20): zero-drift exact value carry for
   non-exact multi-layer transfers/reversals; C-10 underwater exception; explicit item-level advisory lock
   before balance locks; NetSuite-style worksheet LIFO/FIFO averaging (T-08 only); backlog tranche 1
   (review 21) fixed partial-layer splitting (FS-05 §5.4 ratio), paired-transfer estimated propagation and
   transaction header/line `cost_estimated`. Remaining notes: reversal restores value not layer history;
   item-level lock coarseness. See
   [phase4/fs05-multilayer-fix.md](phase4/fs05-multilayer-fix.md),
   [phase4/fs05-postclosure-fixes.md](phase4/fs05-postclosure-fixes.md), [phase4/fs05-concurrency-lock.md](phase4/fs05-concurrency-lock.md).
10. **On-order** includes approved transfer orders in NetSuite; the repo has no active writer for
    `inventory_balance.qty_on_order` (G-10).

**Reference coverage finding (important):** on 2026-12-23 the live TOC has **274 Item Record Management + 615
Inventory Management** anchors vs the repo catalogue's **194 + 218**. Excluding SCM Mobile, the live set is
**1,829 anchors** = 274+615+418+376+146 vs 1,348 catalogued = 194+218+415+376+145; the repo catalogue is 73.7% by
count. **Per-area row sums:** 1,335 overlap, 494 live-only, 13 catalogue-only (9 Item + 4 Inventory). **By distinct
URL:** 1,337 overlap, 492 live-only, 8 catalogue-only (3 catalogue URLs are duplicated across areas and 2 live
Inventory URLs are catalogued under Item; 89/399 per-book misses are truly absent from those books). Of the 13
catalogue-only rows, most moved to another SCM book and one has a same-title replacement page; only one has no
same-title live page. Top-level structure matches for Item Record (9/9), Inventory (12/12), Manufacturing (17/17)
and Vendors (2/2); **WMS is 7/8 (missing `article_3095931003`)**. The old “1,348/1,348 accounted” is internal
accounting for the earlier crawl, not a current complete count. Re-crawl or explicitly scope the model to the
earlier snapshot; the model remains grounded in verified pages and does not claim exhaustive live parity.

---

## 12. Deliverables and validation

| Artefact | Purpose |
|---|---|
| [`README.md`](README.md) | Start here: review path, decisions, what changed |
| `INVENTORY-DATA-MODEL.md` | This design document |
| [`ENTITY-CATALOGUE.md`](ENTITY-CATALOGUE.md) | Every entity, attributes, source tables, API surface, lifecycle |
| [`inventory-data-model.json`](inventory-data-model.json) | Machine-readable model: 52 entities, 69 relationships, 26 invariants, 16 state machines, enums, coverage, decisions |
| [`inventory-erd.mmd`](inventory-erd.mmd) · [`inventory-erd.svg`](inventory-erd.svg) | Mermaid ERD source (39 entity boxes, 55 drawn relations; 69 in the JSON) + rendered vector preview |
| [`physical-coverage.md`](physical-coverage.md) | One-to-one map from all 86 core tables to logical entities |
| [`API-REVIEW.md`](API-REVIEW.md) | Curated API review; full detail in [`research/api-review.md`](research/api-review.md) |
| [`GAP-REMEDIATION-PLAN.md`](GAP-REMEDIATION-PLAN.md) | Missing-data / reorganisation plan, sequenced: gates, phases, owner decisions, acceptance |
| [`research/model-audit.md`](research/model-audit.md) · [`research/netsuite-reference.md`](research/netsuite-reference.md) | Raw evidence behind the model |
| [`validate_model.py`](validate_model.py) · [`VALIDATION.md`](VALIDATION.md) | Reproducible validation and captured result |
| [`STATUS.md`](STATUS.md) | Work-window progress and next steps |

**Validation (run from repo root):** `python3 inventory-data-model/build_model.py && python3 inventory-data-model/validate_model.py`.
The validator checks entity/relationship/state-machine references, exact match of the count state machines to the
as-built engine transition dictionaries, JSON<->ERD consistency (including the expected relation count), complete
86-table coverage against SQLAlchemy metadata, unique core-table mapping, API-path family presence, platform
`document_link` metadata and deliverable presence. It is a **structural** check: it does not query a database or
call HTTP endpoints, and does not prove behavioural equivalence. Worktree status is checked separately with git.
See [`VALIDATION.md`](VALIDATION.md).
