# Inventory entity catalogue

_Generated from `inventory-data-model.json` by `build_model.py`. 52 logical entities, 87 physical core tables._

A logical entity may own a header table plus child tables (for example `InventoryAdjustment` owns header + lines). `Source tables` is the as-built physical map; fields mirror the as-built schema unless the note marks them target-only/target addition. Global conventions (tenant column, surrogate id, audit fields, version, RLS) are in `INVENTORY-DATA-MODEL.md` §4.

## Item & unit context

What can be stocked, how it is classified, counted and costed; UoM conversion and per-item/per-location policy.

### Item

**Kind:** `master` · **Identity:** UUID id; tenant-scoped. Unique (tenant_id, id).

Stockable/non-stockable product identity; aggregates the 1:1 item settings and structure records.

| Field | Type | Notes |
|---|---|---|
| `item_number` | text | immutable human key; unique per tenant |
| `display_name` | text | display label; required on output |
| `item_type_id` | uuid | posting taxonomy; immutable after save |
| `base_uom_id` | uuid | stock UoM; all ledger quantities are base units |
| `units_type_id` | uuid | UoM family |
| `item_category_id` | uuid | reporting/planning classification |
| `matrix_parent_id` | uuid | self-FK for matrix child |
| `external_ref` | text | opaque external key; no FK |
| `is_active / inactive_at` | bool / timestamptz | master lifecycle; no hard delete |
| `created_from` | enum | MANUAL \| IMPORT \| MATRIX \| BOM |

**Natural keys:** `(tenant_id, item_number)`; `partial unique (tenant_id, upc_code) where set`

**Source tables:** `item_master.item`, `item_master.assembly_tracking`, `item_master.item_accounting`, `item_master.item_alias`, `item_master.item_barcode`, `item_master.item_matrix_member`, `item_master.item_matrix_option`, `item_master.item_matrix_option_value`, `item_master.item_purchasing`, `item_master.item_related`, `item_master.item_sales`, `item_master.kit_group_member`

**API surface:** `/api/v1/items`, `/api/v1/items/{item_id}`, `/api/v1/items/{item_id}/*`

**States (set, not a linear order):** `ACTIVE`, `INACTIVE`. Transitions are in `state_machines` in the JSON model.

**Notes:** Item carries no stock quantities. `item_inventory` is the 1:1 stock policy; purchasing/sales/accounting settings are part of the item aggregate but not inventory dimensions.

### ItemType

**Kind:** `reference` · **Identity:** UUID id; unique (tenant_id, code).

Posting taxonomy: stockable, numbered, WIP, kit/group, service, charge-only, etc.

| Field | Type | Notes |
|---|---|---|
| `code` | text | e.g. INVENTORY, SERIALIZED, LOT_NUMBERED, ASSEMBLY, KIT, SERVICE |
| `can_stock` | bool | may hold on-hand stock |
| `requires_bom / requires_numbering` | bool | manufacturing / lot-serial obligations |
| `is_charge_only` | bool | not stockable |

**Natural keys:** `(tenant_id, code)`

**Source tables:** `item_master.item_type_definition`

**API surface:** `/api/v1/item-types`, `/api/v1/item-types/{code}`

**Notes:** 24 seeded types; no CRUD surface (read-only).

### ItemCategory

**Kind:** `reference` · **Identity:** UUID id; unique (tenant_id, code). Membership key (tenant,item,category).

Hierarchical item classification for reporting, pricing and planning scope; many-to-many with a primary flag.

| Field | Type | Notes |
|---|---|---|
| `code / name` | text | category identity |
| `parent_id` | uuid | self-FK hierarchy |
| `is_active` | bool | no hard delete |
| `is_primary` | bool | membership flag; one primary per item |

**Natural keys:** `(tenant_id, code)`; `partial unique primary membership per item`

**Source tables:** `item_master.item_category`, `item_master.item_category_member`

**API surface:** `/api/v1/item-categories`, `/api/v1/item-categories/{category_id}`

### UnitOfMeasure

**Kind:** `reference` · **Identity:** UUID id; unique code per family.

UoM family, units and exact conversion factors; quantity arithmetic is always normalised to the item's base UoM.

| Field | Type | Notes |
|---|---|---|
| `uom.code` | text | EA, KG, L, ... |
| `uom.conversion_factor` | numeric(38,12) | > 0; exact units per base unit |
| `uom.is_base / rounding_precision` | bool / int | one base UoM per family |
| `uom_conversion.from_uom_id / to_uom_id / factor` | uuid / uuid / numeric | explicit override |

**Natural keys:** `uom: (tenant_id, uom_type_id, code)`; `uom_type: (tenant_id, code)`

**Source tables:** `item_master.uom`, `item_master.uom_type`, `item_master.uom_conversion`

**API surface:** `/api/v1/uoms`, `/api/v1/uom-types`, `/api/v1/uom-conversions`, `/api/v1/uom-conversions/resolve`

**Notes:** Quantities on the wire are decimal strings; store NUMERIC(38,12).

### ItemUom

**Kind:** `reference` · **Identity:** Composite primary key (tenant, item, uom, role).

Per-item UoM assignments and role defaults (STOCK/PURCHASE/SALE/CONSUMPTION/DEFAULT).

| Field | Type | Notes |
|---|---|---|
| `item_id / uom_id` | uuid | composite owner |
| `role` | enum | STOCK \| PURCHASE \| SALE \| CONSUMPTION \| DEFAULT |
| `conversion_override` | numeric | optional per-item override |
| `is_default_for_role` | bool | partial unique default per role |

**Natural keys:** `(tenant_id, item_id, uom_id, role)`

**Source tables:** `item_master.item_uom`

**API surface:** `/api/v1/items/{item_id}/uoms`

### ItemInventoryPolicy

**Kind:** `master` · **Identity:** Primary key (tenant_id, item_id).

1:1 inventory/costing policy for a stockable item: method, bin/status usage, negative-stock and tolerances.

| Field | Type | Notes |
|---|---|---|
| `costing_method` | enum | AVERAGE \| FIFO \| LIFO \| GROUP_AVERAGE \| STANDARD \| SPECIFIC; immutable after save |
| `costing_method_locked` | bool | blocks method change |
| `use_bins / bin_required_on_txn` | bool | bin-capture obligation |
| `use_statuses / default_status_id` | bool / uuid | status-capture obligation |
| `allow_negative_inventory` | bool | item-level negative policy |
| `allow_vendor_consignment` | bool | consignment eligibility |
| `is_wip / backflush_default` | bool | manufacturing policy |
| `yield_percent / must_be_whole_base_unit` | numeric / bool | quantity precision policy |
| `reorder_point / preferred_stock_level / safety_stock` | numeric(38,12) | planning defaults |
| `stock_uom_id / initial_cost` | uuid / numeric | base stock unit and initial cost |

**Natural keys:** `(tenant_id, item_id)`

**Source tables:** `item_master.item_inventory`

**API surface:** `/api/v1/items/{item_id}/inventory`

**Notes:** `costing_method_locked` is not sufficient by itself: the as-built DB also has an immutability trigger; treat method as immutable.

### ItemLocationPolicy

**Kind:** `master` · **Identity:** Composite primary key (tenant,item,location); item_bin (tenant,item,bin).

Per-item, per-location overrides and preferred/default bin assignments.

| Field | Type | Notes |
|---|---|---|
| `item_id / location_id` | uuid | owner and site |
| `is_preferred` | bool | one preferred location per item |
| `reorder_point / preferred_stock_level / safety_stock` | numeric(38,12) | per-site planning |
| `lead_time_days / seasonal_demand` | int / numeric | planning inputs |
| `default_bin_id / default_status_id` | uuid | posting defaults |
| `is_consigned_allowed` | bool | consignment eligibility at site |
| `item_bin.is_default_receiving / is_default_picking` | bool | bin defaults |

**Natural keys:** `one preferred location per item`; `one preferred bin per item/location`

**Source tables:** `item_master.item_location`, `item_master.item_bin`

**API surface:** `/api/v1/items/{item_id}/locations`, `/api/v1/items/{item_id}/locations/{location_id}`

## Storage & inventory status

Where stock sits and how status gates availability/commitment; the dimension registry every position references.

### Location

**Kind:** `master` · **Identity:** UUID id; unique (tenant_id, code).

Stocking/financial site in a hierarchy; carries bins/statuses/consignment feature flags and exactly one UNALLOCATED bootstrap sentinel.

| Field | Type | Notes |
|---|---|---|
| `code / name` | text | unique site code |
| `parent_id` | uuid | self-FK hierarchy (cycle-guarded) |
| `location_type` | enum | WAREHOUSE \| STORE \| RECEIVING \| TRANSIT \| CONSUMPTION \| UNALLOCATED |
| `is_bins_enabled / is_statuses_enabled` | bool | dimension obligations |
| `is_consignment_allowed` | bool | consignment gate |
| `allow_commit_from_non_available` | bool | commit exception policy |
| `timezone` | text | civil-day interpretation |
| `is_unallocated / is_inactive / inactive_at / inactive_reason` | bool / bool / timestamptz / text | sentinel and lifecycle |

**Natural keys:** `(tenant_id, code)`; `partial unique (tenant_id) WHERE is_unallocated`

**Source tables:** `traceability.location`

**API surface:** `/api/v1/locations`, `/api/v1/locations/{id}`, `/api/v1/locations/{id}/posting-eligibility`

**States (set, not a linear order):** `ACTIVE`, `INACTIVE`. Transitions are in `state_machines` in the JSON model.

**Notes:** `is_unallocated` is bootstrap-only: after distribution completes no balance may reference it and later postings may not use it.

### Zone

**Kind:** `reference` · **Identity:** UUID id; unique (tenant_id, location_id, code).

WMS zone grouping bins within a location (priority, type).

| Field | Type | Notes |
|---|---|---|
| `location_id` | uuid | owner location |
| `code / name` | text | zone identity |
| `zone_type` | enum | STORAGE \| RECEIVING \| STAGING \| PICKING \| SHIPPING |
| `priority / is_active` | int / bool | pick ordering and lifecycle |

**Natural keys:** `(tenant_id, location_id, code)`

**Source tables:** `traceability.zone`

**API surface:** `/api/v1/zones`, `/api/v1/zones/{id}`

### Bin

**Kind:** `master` · **Identity:** UUID id; unique (tenant_id, location_id, code).

Physical storage location within a Location; on-hand-only sub-position, never a cost/commitment key.

| Field | Type | Notes |
|---|---|---|
| `location_id / zone_id` | uuid | must share the same location |
| `code / name` | text | bin identity |
| `bin_type` | enum | STORAGE \| PICKING \| STAGING \| RECEIVING \| DOCK |
| `is_pickable / is_active` | bool | WMS eligibility and lifecycle |
| `capacity_qty / capacity_uom_id` | numeric / uuid | optional capacity constraint |
| `coordinates` | jsonb | optional physical coordinates |

**Natural keys:** `(tenant_id, location_id, code)`

**Source tables:** `traceability.bin`

**API surface:** `/api/v1/bins`, `/api/v1/bins/{id}`, `/api/v1/locations/{id}/bins`

**States (set, not a linear order):** `ACTIVE`, `INACTIVE`. Transitions are in `state_machines` in the JSON model.

**Notes:** NetSuite parity: bin tracks on-hand quantity only. `inventory_commitment_allocation.bin_id` is a repo extension (allocation hint); do not treat bin as a cost or availability dimension.

### InventoryStatus

**Kind:** `reference` · **Identity:** UUID id; unique (tenant_id, code).

Single source of availability/commit/sellability/consignment semantics for a stock position.

| Field | Type | Notes |
|---|---|---|
| `code / name` | text | e.g. AVAILABLE, HOLD, DAMAGED, RETURNED, CONSIGNED_GOOD |
| `is_available_for_allocation` | bool | eligible for allocation |
| `is_committable` | bool | eligible for commitment |
| `is_sellable` | bool | repo extension for selling |
| `is_consigned` | bool | consignment-owned status |
| `is_default / is_system / is_active` | bool | default is unique and non-consigned; system rows protected |

**Natural keys:** `(tenant_id, code)`; `partial unique default non-consigned status per tenant`

**Source tables:** `traceability.inventory_status`

**API surface:** `/api/v1/inventory-statuses`, `/api/v1/inventory-statuses/{id}`, `/api/v1/inventory-statuses/{id}/set-default`

**States (set, not a linear order):** `ACTIVE`, `INACTIVE`. Transitions are in `state_machines` in the JSON model.

**Notes:** Status flags are locked once used on a pending/completed transaction (NetSuite parity). Status changes are qty-neutral postings (T-30), never direct updates.

## Lot & serial traceability

Numbered identity for batches and individual units, plus append-only serial movement history.

### Lot

**Kind:** `master` · **Identity:** UUID id; unique (tenant_id, item_id, lot_number).

Literal lot/batch identity for one item; expiry and optional lot-specific cost.

| Field | Type | Notes |
|---|---|---|
| `item_id` | uuid | lot belongs to exactly one item |
| `lot_number` | text | literal supplier/batch code; preserve leading zeros |
| `manufacture_date / expiry_date` | date | FEFO inputs; expiry >= manufacture |
| `cost_basis` | numeric(38,12) | specific/lot cost when used |
| `is_active / inactive_at / inactive_reason` | bool / timestamptz / text | no renumbering; new identity instead |

**Natural keys:** `(tenant_id, item_id, lot_number)`

**Source tables:** `traceability.lot`

**API surface:** `/api/v1/lots`, `/api/v1/lots/{id}`, `/api/v1/items/{item_id}/lots`

**States (set, not a linear order):** `ACTIVE`, `INACTIVE`. Transitions are in `state_machines` in the JSON model.

### Serial

**Kind:** `master` · **Identity:** UUID id; unique (tenant_id, item_id, serial_number).

One physical unit identity with a current-state projection maintained by posting; serial qty is at most one per position.

| Field | Type | Notes |
|---|---|---|
| `item_id / serial_number` | uuid / text | identity; never renumber |
| `state` | enum | AVAILABLE \| COMMITTED \| IN_TRANSIT \| FULFILLED \| RETURNED \| SCRAPPED \| UNKNOWN |
| `current_location_id / current_bin_id / current_status_id` | uuid | projection of latest movement |
| `ownership` | enum | OWNED \| CONSIGNED |
| `specific_cost` | numeric(38,12) | specific-cost input |
| `last_transaction_id / customer_ref` | uuid / text | projection provenance and boundary reference |

**Natural keys:** `(tenant_id, item_id, serial_number)`

**Source tables:** `traceability.serial_number`

**API surface:** `/api/v1/serials`, `/api/v1/serials/{id}`, `/api/v1/serials/{id}/history`

**Notes:** Projection must equal latest serial history and ledger detail; direct updates are rejected by trigger.

### SerialEvent

**Kind:** `ledger_fact` · **Identity:** Append-only; key (id, occurred_at) for range partitioning.

Append-only serial movement/status history; supports traceability, returns and audit.

| Field | Type | Notes |
|---|---|---|
| `serial_id` | uuid | serial identity |
| `inventory_transaction_id / inventory_transaction_line_id` | uuid | logical ledger links |
| `event` | enum | RECEIVED \| MOVED \| COMMITTED \| RELEASED \| FULFILLED \| RETURNED \| ADJUSTED \| SCRAPPED |
| `from_location_id / from_bin_id / from_status_id` | uuid | previous projection |
| `to_location_id / to_bin_id / to_status_id` | uuid | next projection |
| `ownership / customer_ref / occurred_at` | enum / text / timestamptz | ownership snapshot and external reference |

**Natural keys:** `(tenant_id, id, occurred_at) partition PK; (serial_id, occurred_at, event) is a query key, not unique`

**Source tables:** `traceability.serial_number_history`

**API surface:** `/api/v1/serials/{serial_id}/history`

**Notes:** Partitioned monthly (as-built: six months created at migration; P4-4a/0043 adds a DEFAULT partition, month maintenance function and seeded job).

## Inventory ledger facts

Append-only physical quantity and value facts at header -> line -> detail grain.

### InventoryTransaction

**Kind:** `ledger_fact` · **Identity:** UUID id; unique (tenant_id, ledger_sequence); partial unique (tenant_id, reversal_of_transaction_id).

Immutable posting header: one posting command = one transaction, with source provenance, dates, totals and idempotency/reversal links.

| Field | Type | Notes |
|---|---|---|
| `transaction_type` | code | T-01..T-30 posting type; drives GL intent and document provenance |
| `transaction_date / posting_at` | date / timestamptz | business-effective date vs commit instant |
| `ledger_sequence` | integer | monotonic per tenant; costing order is (transaction_date, ledger_sequence) |
| `source_doc_type / source_doc_id` | text / uuid | polymorphic source: validated against platform.source_document_type since 0042 (legacy free-text columns retained during the compatibility window); source_line_ref lives on the line |
| `reversal_of_transaction_id / reversal_reason` | uuid / text | one reversal per transaction; corrections are replacement facts |
| `fiscal_period_id` | uuid | finance-boundary period gate |
| `currency_code / exchange_rate` | text / numeric(38,12) | valuation is base currency; txn currency preserved |
| `total_qty_base / total_value_base` | numeric(38,12) | header totals; must equal line sums |
| `is_backdated / backdated_original_date / period_shifted / cost_estimated` | bool / date / bool / bool | temporal and estimate flags |
| `idempotency_key / import_batch_id / correlation_id / memo` | text / uuid / uuid / text | replay, import, trace |

**Natural keys:** `(tenant_id, ledger_sequence)`; `partial unique (tenant_id, idempotency_key) when set`

**Source tables:** `inventory_ledger.inventory_transaction`

**API surface:** `/api/v1/inventory-transactions`, `/api/v1/inventory-transactions/{id}`

**Notes:** Append-only: UPDATE/DELETE denied. Posted document state is held by source doc, not this table.

### InventoryTransactionLine

**Kind:** `ledger_fact` · **Identity:** UUID id; unique (tenant_id, inventory_transaction_id, line_number).

Signed movement per posting dimension key: quantity, value, movement classification, item/location/status/ownership/lot/serial and source line.

| Field | Type | Notes |
|---|---|---|
| `inventory_transaction_id / line_number` | uuid / int | header + order |
| `item_id / location_id / inventory_status_id` | uuid | posting key dimensions |
| `ownership` | enum | canonical: OWNED \| CONSIGNED; as-built line CHECK also permits legacy IN_TRANSIT (normalise to qty_class) |
| `qty_class` | enum | ON_HAND \| IN_TRANSIT |
| `lot_id / serial_id` | uuid | numbered identity when applicable |
| `uom_id / qty_uom / conversion_factor / qty_base` | uuid / numeric / numeric / numeric | signed base quantity; base UoM is ledger unit |
| `value_base / value_txn / unit_cost` | numeric(38,12) | signed base/txn value and cost |
| `movement_type / movement_direction` | enum / enum | 30 movement types; IN \| OUT |
| `reason_code_id / source_line_ref` | uuid / text | adjustment reason and source-line trace |
| `cost_object_id / cost_estimated / transaction_date` | uuid / bool / date | cost scope, estimate flag, denormalised date for scans |

**Natural keys:** `(tenant_id, inventory_transaction_id, line_number)`

**Source tables:** `inventory_ledger.inventory_transaction_line`

**API surface:** `/api/v1/inventory-transactions/{id}/lines`

**Notes:** As-built: line ownership CHECK permits IN_TRANSIT; the model normalises in-transit to qty_class. Keep one interpretation in any target.

### InventoryTransactionDetail

**Kind:** `ledger_fact` · **Identity:** UUID id; as-built no natural unique key (target: unique per line + breakdown).

Physical breakdown of a line by bin/lot/serial/status/ownership. For bin-managed stock, detail sums to the line; detail is the only bin-level movement fact.

| Field | Type | Notes |
|---|---|---|
| `inventory_transaction_line_id / inventory_transaction_id` | uuid | parent line and header (header link is logical) |
| `bin_id / lot_id / serial_id / inventory_status_id / ownership` | uuid / uuid / uuid / uuid / enum | physical split dimensions |
| `qty_base / value_base` | numeric(38,12) | signed split; sum over details = line |
| `transaction_date` | date | denormalised for partition scans |

**Natural keys:** `target: (tenant_id, line_id, bin/lot/serial/status/ownership) NULLS NOT DISTINCT`

**Source tables:** `inventory_ledger.inventory_transaction_detail`

**API surface:** `/api/v1/inventory-transactions/{id}/details`

**Notes:** As-built lacks the unique detail key and detail-sum constraint; add both before relying on detail as the physical fact.

## Current positions & commitments

Materialised balances/availability, in-transit, and reservations with their allocations.

### InventoryBalance

**Kind:** `state_projection` · **Identity:** UUID id; unique NULLS NOT DISTINCT (tenant,item,location,status,ownership,qty_class,lot,serial).

Canonical on-hand position per stock key: materialised from ledger; availability and aggregate quantities

| Field | Type | Notes |
|---|---|---|
| `item_id / location_id / inventory_status_id` | uuid | stock key dimensions |
| `ownership / qty_class / lot_id / serial_id` | enum / enum / uuid / uuid | position key remainder |
| `qty_on_hand` | numeric(38,12) | signed; negative allowed only by policy (NetSuite warns/estimates) |
| `qty_committed / qty_available` | numeric(38,12) | committed >= 0; available = GREATEST(on_hand - committed, 0), DB-generated |
| `qty_on_order / qty_backordered` | numeric(38,12) | read-model values from documents/commitments |
| `value_base / last_ledger_sequence / last_posting_at` | numeric / integer / timestamptz | value cache; ledger attribution; as-built sequence is INTEGER (target BIGINT) |

**Natural keys:** `(tenant_id, item_id, location_id, inventory_status_id, ownership, qty_class, lot_id, serial_id)`

**Source tables:** `inventory_ledger.inventory_balance`

**API surface:** `/api/v1/inventory/balances`, `/api/v1/inventory/availability`

**Notes:** Read model, not source of truth. Rebuild rule: ON_HAND qty = sum(signed ledger lines) for key; committed = sum(qty_committed - qty_fulfilled - released_qty) over ACTIVE/PARTIALLY_FULFILLED commitments.

### InventoryBalanceBin

**Kind:** `state_projection` · **Identity:** UUID id; unique NULLS NOT DISTINCT (tenant,item,location,bin,status,ownership,lot,serial).

Per-bin on-hand projection, quantity only (no value, commitment, availability or cost).

| Field | Type | Notes |
|---|---|---|
| `item_id / location_id / bin_id` | uuid | bin position |
| `inventory_status_id / ownership / lot_id / serial_id` | uuid / enum / uuid / uuid | remaining dimensions |
| `qty_on_hand / last_ledger_sequence` | numeric / integer | on-hand only; derived from transaction_detail |

**Natural keys:** `(tenant_id, item_id, location_id, bin_id, inventory_status_id, ownership, lot_id, serial_id)`

**Source tables:** `inventory_ledger.inventory_balance_bin`

**API surface:** `/api/v1/inventory/balances/by-bin`

**Notes:** Sum over bins (by non-bin key) must equal the corresponding InventoryBalance on_hand.

### InventoryBalanceLot

**Kind:** `state_projection` · **Identity:** UUID id; unique (tenant,item,location,lot,status,ownership).

Per-lot quantity projection with expiry and committed qty; supports FEFO/expiry and lot availability reads.

| Field | Type | Notes |
|---|---|---|
| `item_id / location_id / lot_id / inventory_status_id / ownership` | uuid / uuid / uuid / uuid / enum | lot position key |
| `qty_on_hand / qty_committed` | numeric(38,12) | quantity projection |
| `expiry_date` | date | denormalised from lot for FEFO scans |

**Natural keys:** `(tenant_id, item_id, location_id, lot_id, inventory_status_id, ownership)`

**Source tables:** `inventory_ledger.inventory_balance_lot`

**API surface:** `/api/v1/inventory/balances/by-lot`, `/api/v1/numbered-inventory/fefo-plan`

**Notes:** As-built qty_committed update is incomplete; make one writer/rebuild rule.

### InventoryInTransit

**Kind:** `state_projection` · **Identity:** UUID id; unique (tenant, transfer_order_line_id).

Per-transfer-order-line in-transit read model (qty and value between fulfil and receipt).

| Field | Type | Notes |
|---|---|---|
| `transfer_order_line_id` | uuid | TO line identity |
| `item_id / from_location_id / to_location_id` | uuid | movement context |
| `qty_in_transit / value_base` | numeric(38,12) | must equal TO line fulfilled - received; value moves with stock |
| `fulfilled_at / expected_receipt_date / status` | timestamptz / date / enum | IN_TRANSIT \| PARTIALLY_RECEIVED \| RECEIVED |

**Natural keys:** `(tenant_id, transfer_order_line_id)`

**Source tables:** `inventory_ledger.inventory_in_transit`

**API surface:** `/api/v1/inventory/in-transit`, `/api/v1/transfer-orders/{id}`

**Notes:** As-built in-transit is represented both here and as InventoryBalance(qty_class=IN_TRANSIT). Pick one authoritative quantity (recommend ledger balance) and derive this row for TO views. As-built status writes are IN_TRANSIT and PARTIALLY_RECEIVED; RECEIVED is declared/design-only and is never set by current code.

### InventoryCommitment

**Kind:** `state_projection` · **Identity:** UUID id; zero or one ACTIVE commitment per (tenant, source_type, source_line_ref).

Reservation of stock to a demand line (sales/work order/transfer/other), with fulfilled/backordered/released quantities.

| Field | Type | Notes |
|---|---|---|
| `source_type / source_line_ref / external_ref` | enum / text / text | SALES_ORDER \| WORK_ORDER \| TRANSFER_ORDER \| OTHER; source line identity |
| `item_id / location_id / inventory_status_id / ownership` | uuid / uuid / uuid / enum | commitment key |
| `qty_committed / qty_fulfilled / qty_backordered / released_qty` | numeric(38,12) | commit qty > 0; fulfilled <= committed |
| `status` | enum | ACTIVE \| PARTIALLY_FULFILLED \| FULFILLED \| RELEASED |
| `priority / required_by_date` | int / date | allocation order and due date |
| `committed_at / released_at` | timestamptz | commitment timestamps |

**Natural keys:** `(tenant_id, source_type, source_line_ref)`

**Source tables:** `inventory_ledger.inventory_commitment`

**API surface:** `/api/v1/inventory/commitments`

**Notes:** As-built: `expires_at` and `source_ref` are accepted by DTO but not stored. Design before use.

### CommitmentAllocation

**Kind:** `state_projection` · **Identity:** Target primary key (tenant, commitment_id, allocation_seq); as-built this is a unique constraint with no PK.

Optional physical allocation of a commitment to bin/lot/serial (picking hint/reservation detail); not a cost or availability dimension.

| Field | Type | Notes |
|---|---|---|
| `commitment_id / allocation_seq` | uuid / int | owner + version of allocation plan |
| `bin_id / lot_id / serial_id` | uuid | optional physical allocation; serial unique while active |
| `qty` | numeric(38,12) | sum of active allocations <= commitment |
| `released_at` | timestamptz | release timestamp |

**Natural keys:** `(tenant_id, commitment_id, allocation_seq)`

**Source tables:** `inventory_ledger.inventory_commitment_allocation`

**API surface:** `not exposed: internal only`

**Notes:** NetSuite parity: allocation by bin is an extension. Keep as optional hint unless a documented requirement promotes it to a constrained reservation.

## Stock-control documents

Editable intent documents that post to the ledger: adjustments, transfers, worksheets, distribution and imports.

### InventoryAdjustment

**Kind:** `document` · **Identity:** Header UUID id; unique (tenant, document_number); line unique (tenant, header, line_number).

Incremental signed adjustment document (T-07) for quantity/value correction or write-off; required path for numbered items.

| Field | Type | Notes |
|---|---|---|
| `header.document_number / status / transaction_date` | text / enum / date | DRAFT \| PENDING_APPROVAL \| APPROVED \| POSTED \| REVERSED \| VOID |
| `header.posted_transaction_id` | uuid | one ledger transaction per document (unique in target) |
| `header.reason_code_id / adjustment_account_ref / adjustment_source` | uuid / text / enum | MANUAL \| IMPORT \| COUNT \| CONSIGNED |
| `line.item_id / location_id / inventory_status_id / ownership` | uuid / uuid / uuid / enum | posting key; ownership is OWNED \| CONSIGNED |
| `line.bin_id / lot_id / serial_id / uom_id` | uuid | physical split, numbering and UoM |
| `line.qty_delta / unit_cost / value_delta` | numeric(38,12) | signed qty; value computed or entered |
| `line.reason_code_id / memo` | uuid / text | line reason override / audit |

**Natural keys:** `(tenant_id, document_number)`

**Source tables:** `inventory_ledger.inventory_adjustment`, `inventory_ledger.inventory_adjustment_line`

**API surface:** `/api/v1/inventory-adjustments`, `/api/v1/inventory-adjustments/{id}/{submit,post,reverse,void}`

**Notes:** `qty_delta != 0` should be enforced. Serial/lot items must use incremental adjustments, never worksheets.

### InventoryTransfer

**Kind:** `document` · **Identity:** Header UUID id; unique (tenant, document_number); line unique (tenant, header, line_number).

One-step physical transfer between two locations (T-09), value conserved; no in-transit state.

| Field | Type | Notes |
|---|---|---|
| `header.status / transaction_date / posted_transaction_id` | enum / date / uuid | DRAFT..POSTED..REVERSED..VOID |
| `header.from_location_id / to_location_id` | uuid | distinct locations, same tenant/legal entity |
| `line.item_id / uom_id / qty` | uuid / uuid / numeric | qty > 0 |
| `line.bin_from_id / bin_to_id` | uuid | bin move within/at locations |
| `line.lot_id / serial_ids / inventory_status_id / ownership` | uuid / uuid[] / uuid / enum | numbered identity and status |

**Natural keys:** `(tenant_id, document_number)`

**Source tables:** `inventory_ledger.inventory_transfer`, `inventory_ledger.inventory_transfer_line`

**API surface:** `/api/v1/inventory-transfers`, `/api/v1/inventory-transfers/{id}/{post,reverse,void}`

**Notes:** A transfer posts offsetting source/destination lines; value nets zero; no COGS.

### TransferOrder

**Kind:** `document` · **Identity:** Header UUID id; unique (tenant, document_number); line unique (tenant, header, line_number).

Multi-step transfer order: approval commits source stock; fulfilment moves to in-transit; receipt moves to destination on-hand; no COGS.

| Field | Type | Notes |
|---|---|---|
| `header.status` | enum | as-built: DRAFT \| PENDING_APPROVAL \| APPROVED \| FULFILLED \| CLOSED \| CANCELLED; partial/header RECEIVED states are not written |
| `header.fulfilment_status` | enum | as-built: PENDING -> FULFILLED; PARTIALLY_FULFILLED is design/target only |
| `header.receipt_status` | enum | as-built: PENDING -> PARTIALLY_RECEIVED -> CLOSED; RECEIVED is design/target only |
| `header.from_location_id / to_location_id / in_transit_ownership` | uuid / uuid / enum | SOURCE \| DESTINATION |
| `header.posted_transaction_id / approved_at / closed_at` | uuid / timestamptz | column exists but no as-built writer sets posted_transaction_id; stage links must be added (M-14) |
| `line.item_id / uom_id / qty_requested` | uuid / uuid / numeric | requested quantity |
| `line.qty_committed / qty_fulfilled / qty_in_transit / qty_received / qty_closed` | numeric(38,12) | derived progression; in_transit = fulfilled - received |
| `line.bin_from_id / bin_to_id / lot_id / serial_ids / required_by_date` | uuid / array / date | physical identities and due date |
| `stage_link.role / line_number / inventory_transaction_id / qty` | link | M-14/D-09 (0037): one transfer_order_stage_link row per TO line and stage role (FULFILL/RECEIPT), linking the line to its T-10/T-11 transaction; source_doc_type/source_doc_id kept as provenance. Replaces the single posted_transaction_id as the multi-stage authority. |

**Natural keys:** `(tenant_id, document_number)`

**Source tables:** `inventory_ledger.transfer_order`, `inventory_ledger.transfer_order_line`, `inventory_ledger.transfer_order_stage_link`

**API surface:** `/api/v1/transfer-orders`, `/api/v1/transfer-orders/{id}/{submit,approve,fulfil,receive,close}`

**Notes:** As-built header status: DRAFT -> PENDING_APPROVAL -> APPROVED -> FULFILLED -> CLOSED; DRAFT or PENDING_APPROVAL -> CANCELLED. Any fulfil call sets header FULFILLED and fulfilment_status FULFILLED; PARTIALLY_FULFILLED is accepted by a guard but never written. Receipt sets receipt_status PARTIALLY_RECEIVED on every call; RECEIVED is never written. close has no status guard (any state -> CLOSED) and receive has no header-state guard either; close can leave in-transit qty > 0. As-built allows partial line fulfilment/receipt; NetSuite normally requires whole-line processing. Either constrain or record as a deliberate extension. No as-built writer sets transfer_order.posted_transaction_id; fulfilment and receipt transactions are only discoverable via source_doc_type='TRANSFER_ORDER' + source_doc_id. Add explicit stage links (M-14).

### InventoryWorksheet

**Kind:** `document` · **Identity:** Header UUID id; unique (tenant, document_number); line unique (tenant, header, line_number).

Absolute quantity reset document (T-08): system_qty vs new_qty; prohibited for numbered, consigned and inactive stock; group-average rejected at post.

| Field | Type | Notes |
|---|---|---|
| `header.status / transaction_date / posted_transaction_id` | enum / date / uuid | standard document lifecycle |
| `header.worksheet_type / default_account_ref / count_date` | text / text / date | worksheet_type is always ABSOLUTE (validated at create/PATCH/post; invalid -> 422 INVALID_WORKSHEET_TYPE) |
| `line.item_id / location_id / inventory_status_id / ownership / uom_id` | uuid / uuid / uuid / text / uuid | posting key; ownership exists since 0035 (NOT NULL default OWNED; API rejects CONSIGNED/non-OWNED; hidden from DTO); uom_id exists since 0035 (nullable, not populated by writer, omitted from DTO) |
| `line.bin_id / lot_id / serial_id` | uuid | physical identity; lot_id/serial_id must stay null (422 PROHIBITED_WORKSHEET_ITEM); bin_id accepted |
| `line.system_qty / new_qty / variance_qty` | numeric(38,12) | app-computed plain columns (variance_qty is NOT GENERATED STORED); new_qty >= 0; snapshot at line create; post re-reads live on-hand and rejects drift > tolerance (409 WORKSHEET_SNAPSHOT_DRIFT) |
| `line.unit_cost / reason_code_id` | numeric / uuid | valuation input and audit reason |

**Natural keys:** `(tenant_id, document_number)`

**Source tables:** `inventory_ledger.inventory_worksheet`, `inventory_ledger.inventory_worksheet_line`

**API surface:** `/api/v1/inventory-worksheets`, `/api/v1/inventory-worksheets/{id}/{submit,post,reverse,void}`

**Notes:** Do not treat as an alternative path for counts or serial/lot adjustments. As-built (P4-5a service/ledger guards, no DB trigger/CHECK): lot/serial lines and lot/serial-numbered items, consigned/non-OWNED ownership, inactive items and >1,000 lines are rejected at create/PATCH/post and in every non-reversal T-08 posting (422 PROHIBITED_WORKSHEET_ITEM / 422 WORKSHEET_LINE_LIMIT_EXCEEDED); worksheet_type is validated to ABSOLUTE. Single-step posting is allowed from DRAFT/PENDING_APPROVAL/APPROVED (submit is informational; no /approve route; inventory.worksheet.approve scope is unused - SoD residual). Post rejects snapshot drift (409 WORKSHEET_SNAPSHOT_DRIFT; optional tolerance default 1e-12; DRAFT refreshes via PATCH lines or void/recreate; no /refresh route). Group-average items remain rejected only at post (409 COSTING_ERROR); LIFO/FIFO worksheets use normal layer costing (no NetSuite-style averaging; FS-05 multi-layer cost-entry uniqueness limitation recorded). ownership is implicit OWNED in the API and uom_id is unpopulated; both are omitted from WorksheetLineOut (M-15 columns exist since 0035). Every quantity read still needs a UoM under INV-13.

### InventoryDistribution

**Kind:** `document` · **Identity:** Header UUID id; unique (tenant, document_number); line unique (tenant, header, line_number).

Bootstrap distribution of pre-existing UNALLOCATED stock to real locations; not a recurring transfer.

| Field | Type | Notes |
|---|---|---|
| `header.status / transaction_date / posted_transaction_id / posted_at` | enum / date / uuid / timestamptz | DRAFT..POSTED..REVERSED |
| `header.distribution_mode / bootstrap_mode` | enum / bool | SIMPLE \| MANUAL; bootstrap-only |
| `line.item_id / to_location_id / inventory_status_id` | uuid | destination key (source is UNALLOCATED) |
| `line.bin_id / lot_id / serial_id / qty / unit_cost` | uuid / numeric | destination physical identity, qty > 0 |

**Natural keys:** `(tenant_id, document_number)`

**Source tables:** `inventory_ledger.inventory_distribution`, `inventory_ledger.inventory_distribution_line`

**API surface:** `/api/v1/inventory/distributions`, `/api/v1/inventory/distributions/{id}/{approve,post,reverse}`

**Notes:** After completion, no balance may remain at UNALLOCATED and later postings must not use it.

### ImportBatch

**Kind:** `document` · **Identity:** Batch UUID id; unique (tenant, idempotency_key); row unique (tenant, batch, row_number).

Bulk import orchestration with per-row state/errors; target: each row produces one idempotent posting command and records its transaction id.

| Field | Type | Notes |
|---|---|---|
| `batch.import_type / status` | enum | OPENING_BALANCE \| ADJUSTMENT \| COUNT \| ITEM \| PRICE \| OPENING_SERIAL; UPLOADED..POSTED\|PARTIAL\|FAILED |
| `batch.row_count / success_count / error_count` | int | progress counters |
| `batch.idempotency_key / options / timestamps` | text / jsonb / timestamptz | replay and audit |
| `row.row_number / raw_row / status` | int / jsonb / enum | PENDING \| VALID \| INVALID \| POSTED \| FAILED |
| `row.error_code / error_detail / entity_type / entity_id` | text / text / text / uuid | per-row failure and resolution |
| `row.inventory_transaction_id` | uuid | must point to the row's posted transaction (currently unused) |

**Natural keys:** `(tenant_id, idempotency_key)`; `(tenant_id, batch_id, row_number)`

**Source tables:** `inventory_ledger.import_batch`, `inventory_ledger.import_batch_row`

**API surface:** `/api/v1/imports`, `/api/v1/imports/{id}/{validate,post,retry,rows}`

**Notes:** As-built `post_import` marks rows/batch POSTED after creating DRAFT adjustments without posting them. Treat as a must-fix before this entity can claim imported stock.

### InventoryReasonCode

**Kind:** `reference` · **Identity:** UUID id; unique (tenant, reason_type, code).

Coded adjustment/count/scrap/return/status/transfer reason with optional account reference.

| Field | Type | Notes |
|---|---|---|
| `code / name` | text | reason identity |
| `reason_type` | enum | ADJUSTMENT \| COUNT \| SCRAP \| RETURN \| STATUS_CHANGE \| TRANSFER |
| `account_ref` | text | opaque finance reference snapshotted into intent |
| `is_system / is_active` | bool | seed and lifecycle |

**Natural keys:** `(tenant_id, reason_type, code)`

**Source tables:** `inventory_ledger.inventory_reason_code`

**API surface:** `/api/v1/inventory-reason-codes`

## Counts & cycle counts

Count plans, count execution, immutable snapshots, recounts and the variance posting.

### CountPlan

**Kind:** `document` · **Identity:** UUID id; unique (tenant, code).

Recurring count template: cadence, filters, blind/approval flags; generates count executions.

| Field | Type | Notes |
|---|---|---|
| `code / name / status` | text / enum | ACTIVE \| PAUSED \| ARCHIVED |
| `frequency / next_run_date / last_run_at` | enum / date / timestamptz | DAILY \| WEEKLY \| MONTHLY \| QUARTERLY \| ADHOC |
| `blind_count / approval_required / include_zero_qty` | bool | execution defaults |
| `filter.filter_type / filter_operator / value_text / value_uuid / sort_order` | enum / enum / text / uuid / int | INCLUDE/EXCLUDE scope filters |

**Natural keys:** `(tenant_id, code)`

**Source tables:** `counts.count_plan`, `counts.count_plan_filter`

**API surface:** `/api/v1/count-plans`, `/api/v1/count-plans/{id}/{pause,resume,archive,generate}`

**Notes:** No time-of-day or work-window fields: plan cadence is date-based. The 11pm-1am / 8am ET instruction was a work-session window, not a count-plan requirement.

### InventoryCount

**Kind:** `document` · **Identity:** UUID id; unique (tenant, count_number); partial unique posted_transaction_id.

Count execution document: frozen snapshot, capture, review/approval, recount, variance posting.

| Field | Type | Notes |
|---|---|---|
| `count_number / count_plan_id / count_type` | text / uuid / enum | MANUAL \| CALCULATED \| CYCLE (CYCLE generated from plans) |
| `status` | enum | DRAFT \| OPEN \| COUNTING \| PENDING_REVIEW \| APPROVED \| REJECTED \| POSTED \| CANCELLED |
| `count_date / snapshot_at / count_round` | date / timestamptz / int | business date, snapshot instant, round |
| `blind_count / approval_required` | bool / bool | review policy (approval_request_id is a derived API field from platform.approval_request, not an inventory_count column) |
| `variance_account_ref / recalc_snapshot_on_reject` | text / bool | posting and reject behaviour |
| `approved_at / approved_by / posted_transaction_id / reason` | timestamptz / uuid / uuid / text | approval and posting evidence |

**Natural keys:** `(tenant_id, count_number)`

**Source tables:** `counts.inventory_count`

**API surface:** `/api/v1/inventory-counts`, `/api/v1/inventory-counts/{count_id}/{start,lines,recount,submit,approve,reject,post,snapshot,variance}`

**States (set, not a linear order):** `DRAFT`, `OPEN`, `COUNTING`, `PENDING_REVIEW`, `APPROVED`, `POSTED`, `REJECTED`, `CANCELLED`. Transitions are in `state_machines` in the JSON model.

**Notes:** As built (D-05/D-15): approval auto-posts when counts.post_on_approve=true (default); owned variance posts one signed T-20 COUNT_VARIANCE, consigned variance posts T-23 CONSIGNED_ADJUST (never T-20) in the same savepoint; a zero-variance count ends POSTED with posted_transaction_id = NULL. Group-average items are rejected for both T-20 and T-23 count posting (409 PROHIBITED_COUNT_TYPE, reason GROUP_AVERAGE_WORKSHEET_PROHIBITED). NetSuite may create one positive and one negative variance adjustment; the repo deliberately posts one signed transaction per ownership class (documented simplification).

### InventoryCountLine

**Kind:** `document` · **Identity:** UUID id; unique position per count NULLS NOT DISTINCT + line_number.

A count expectation + observed quantity for one exact stock position (item/location/bin/lot/serial/status/ownership).

| Field | Type | Notes |
|---|---|---|
| `inventory_count_id / line_number` | uuid / int | owner and order |
| `item_id / location_id / bin_id / lot_id / serial_id / inventory_status_id / ownership` | uuid / enum | position key |
| `qty_class` | enum | target addition: ON_HAND only; as-built count line/snapshot have no qty_class (M-17; GAP G-11) |
| `uom_id` | uuid | capture UoM (present in DB, missing from CountLineOut) |
| `snapshot_qty / counted_qty / variance_qty` | numeric(38,12) | variance generated = counted - snapshot; counted >= 0 |
| `count_status / counted_by / counted_at / notes` | enum / uuid / timestamptz / text | PENDING \| COUNTED \| RECOUNT_REQUIRED \| APPROVED \| REJECTED |

**Natural keys:** `(tenant_id, count_id, item, location, bin, lot, serial, status, ownership)`

**Source tables:** `counts.inventory_count_line`

**API surface:** `/api/v1/inventory-counts/{count_id}/lines`

**Notes:** No value fields on the line; value is derived at posting time from costing. Lot/serial positions are supported on counts (unlike worksheets); serial lines allow only counted qty 0 or 1. Keep UoM on every read.

### CountSnapshot

**Kind:** `ledger_fact` · **Identity:** Append-only rows; as-built unique (tenant_id, inventory_count_id, item_id, location_id, bin_id, lot_id, serial_id, inventory_status_id, ownership, snapshot_at). No monotonic revision column.

Immutable revision of the expected on-hand/value snapshot captured at count start or recalculation.

| Field | Type | Notes |
|---|---|---|
| `inventory_count_id / item_id / location_id / bin_id / lot_id / serial_id` | uuid | count and position |
| `inventory_status_id / ownership` | uuid / enum | remaining position dimensions |
| `qty_class` | enum | target addition: ON_HAND only; as-built snapshot has no qty_class (M-17; GAP G-11) |
| `uom_id` | uuid | target addition required by INV-13 and M-01: snapshot quantity must carry its capture UoM; absent in the as-built table |
| `snapshot_qty / snapshot_value_base` | numeric(38,12) | expected quantity and value |
| `snapshot_ledger_sequence / snapshot_at` | integer / timestamptz | ledger watermark and observation time (as-built INTEGER; target BIGINT) |
| `recalculated_from_id` | uuid | append-only revision chain |

**Natural keys:** `(tenant_id, count_id, item, location, bin, lot, serial, status, ownership, snapshot_at)`

**Source tables:** `counts.inventory_count_snapshot`

**API surface:** `/api/v1/inventory-counts/{count_id}/snapshot`

**Notes:** Do not mutate; recalculation inserts a new revision linked via recalculated_from_id. As-built has no uom_id and no explicit revision number; G-10/M-01 add uom_id. Backfill of historical rows conflicts with the append-only trigger — see the corrected Phase 2 exception path in the gap plan.

### CountRecount

**Kind:** `ledger_fact` · **Identity:** UUID id; unique (tenant, count_line_id, attempt).

Append-only recount attempt for a count line.

| Field | Type | Notes |
|---|---|---|
| `inventory_count_line_id / attempt` | uuid / int | owner and attempt number |
| `counted_qty / counted_by / counted_at` | numeric / uuid / timestamptz | recount observation |
| `variance_qty / notes` | numeric / text | variance and explanation |

**Natural keys:** `(tenant_id, count_line_id, attempt)`

**Source tables:** `counts.inventory_count_recount`

**API surface:** `/api/v1/inventory-counts/{count_id}/recount`

## Costing & valuation

Cost objects, layers, append-only cost journal, standards, landed cost, revaluations and variances.

### ItemCost

**Kind:** `state_projection` · **Identity:** UUID id; unique NULLS NOT DISTINCT (tenant,item,location,location_costing_group,lot,serial).

Current cost state for one cost object: item x (location or location-costing-group) x optional lot/serial.

| Field | Type | Notes |
|---|---|---|
| `costing_method` | enum | AVERAGE \| FIFO \| LIFO \| GROUP_AVERAGE \| STANDARD \| SPECIFIC \| LOT |
| `qty_on_hand / value_base / avg_cost` | numeric(38,12) | running quantity/value/unit cost |
| `last_purchase_price / last_cost_ledger_seq` | numeric / bigint | fallback estimate and ledger watermark |
| `status / cost_provisional` | enum / bool | CURRENT \| PENDING_RECALC \| UNDERWATER |
| `item_id / location_id / location_costing_group_id / lot_id / serial_id` | uuid | cost object identity |

**Natural keys:** `(tenant_id, item_id, location_id, location_costing_group_id, lot_id, serial_id)`

**Source tables:** `costing.item_cost`

**API surface:** `/api/v1/costs/item-costs`, `/api/v1/costs/valuation`, `/api/v1/group-average-balances`

**Notes:** Cost method vocabulary must be unified with ItemInventoryPolicy (as-built 7 vs 6: LOT missing from item master). P4-1 / D-07 (migration 0041): the group-average cost object is the canonical `(item, location_costing_group)` row with `location_id NULL`; `GET /api/v1/group-average-balances` is derived from these rows. The repo-only `group_average_balance` mirror entity/store was removed (NetSuite Group Average Costing keeps one average cost per item across the group locations; no group-balance record).

### CostLayer

**Kind:** `state_projection` · **Identity:** UUID id; unique (tenant, item_cost_id, layer_seq).

FIFO/LIFO/specific cost layer with remaining quantity/value and source transaction line.

| Field | Type | Notes |
|---|---|---|
| `item_cost_id / layer_seq / layer_date` | uuid / bigint / date | cost object, order and effective date |
| `source_inventory_transaction_line_id / derived_from_layer_id` | uuid | source fact / transferred layer |
| `qty_original / qty_remaining / unit_cost / value_remaining` | numeric(38,12) | 0 <= remaining <= original; value remaining >= 0 |
| `status / estimated` | enum / bool | OPEN \| EXHAUSTED \| REVALUED; estimate flag |

**Natural keys:** `(tenant_id, item_cost_id, layer_seq)`

**Source tables:** `costing.cost_layer`

**API surface:** `/api/v1/costs/item-costs/{item_cost_id}/layers`, `/api/v1/costs/valuation/by-layer`

**Notes:** Layer remaining must reconcile to ItemCost quantity/value; transfers move value without creating company-level value.

### CostLayerConsumption

**Kind:** `ledger_fact` · **Identity:** Append-only; (id, created_at) partition key; unique (tenant, cost_layer_id, consumption_seq, created_at) in as-built.

Append-only record of how a consuming transaction line consumed a cost layer.

| Field | Type | Notes |
|---|---|---|
| `cost_layer_id / consuming_transaction_line_id` | uuid | source layer and consuming fact |
| `qty / value / consumption_seq` | numeric / bigint | consumed quantity and value |
| `cost_ledger_entry_id` | uuid | value journal linkage (logical) |

**Natural keys:** `(tenant_id, cost_layer_id, consumption_seq, created_at)`

**Source tables:** `costing.cost_layer_consumption`

**API surface:** `/api/v1/costs/item-costs/{item_cost_id}/consumption`

### CostLedgerEntry

**Kind:** `ledger_fact` · **Identity:** Append-only; key (id, effective_date) for range partitioning; unique (tenant, entry_seq, effective_date) and (tenant, line, movement_type, cost_run_id, effective_date).

Append-only cost/value journal: one value effect per inventory movement (or value-only run), with layer and cost-object attribution.

| Field | Type | Notes |
|---|---|---|
| `inventory_transaction_id / inventory_transaction_line_id` | uuid | ledger fact linkage (logical) |
| `item_cost_id / layer_id / cost_run_id` | uuid | cost object, layer and optional recalculation run |
| `movement_type / qty_delta / unit_cost / value_delta` | enum / numeric | IN \| OUT \| ADJUST \| VARIANCE \| REVALUE \| LANDED \| COGS_ADJUST \| TRANSFER |
| `estimated / rounding_residual / effective_date` | bool / bool / date | estimate and temporal markers |
| `fiscal_period_id / period_shifted / reverses_entry_id` | uuid / bool / uuid | period and reversal |

**Natural keys:** `(tenant_id, entry_seq, effective_date)`

**Source tables:** `costing.cost_ledger_entry`

**API surface:** `/api/v1/costs/valuation`, `/api/v1/costs/pending-recalculations`

**Notes:** Journal must reconcile to ItemCost and to inventory_transaction_line value_base. No updates/deletes.

### LocationCostingGroup

**Kind:** `reference` · **Identity:** UUID id; unique (tenant, code); member unique (tenant, location_id).

Group of locations sharing one group-average cost; members must share base currency and one location belongs to at most one group.

| Field | Type | Notes |
|---|---|---|
| `code / name / currency_code` | text | group identity and shared base currency |
| `include_in_transit_value` | bool | valuation option |
| `status / is_active` | enum / bool | ACTIVE \| BALANCING \| INACTIVE |
| `member.location_id` | uuid | at most one group per location |

**Natural keys:** `(tenant_id, code)`

**Source tables:** `costing.location_costing_group`, `costing.location_costing_group_member`

**API surface:** `/api/v1/location-costing-groups`, `/api/v1/location-costing-groups/{id}/members`

### CostVersion

**Kind:** `document` · **Identity:** UUID id; unique (tenant, code).

Effective-dated standard cost set; owns planned standards, standard costs and rollup runs.

| Field | Type | Notes |
|---|---|---|
| `code / name / status` | enum / text | PLANNED \| ACTIVE \| SUPERSEDED |
| `effective_from / effective_to` | date | active window |
| `activated_at / activated_by` | timestamptz / uuid | activation evidence |

**Natural keys:** `(tenant_id, code)`

**Source tables:** `costing.cost_version`

**API surface:** `/api/v1/cost-versions`, `/api/v1/cost-versions/{id}/{approve,activate,planned-standards}`

**Notes:** `standard_cost` rows cannot overlap per item/category. As built, activation creates standard_cost rows and emits `standard_cost.revalued` but does NOT create a `cost_revaluation`/T-24; supersede is blocked by the single-ACTIVE guard (M-24).

### StandardCost

**Kind:** `state_projection` · **Identity:** UUID id; unique (tenant,item,category,version) for standard and planned rows.

Effective standard cost per item/cost category/version plus planned standards and rollup inputs.

| Field | Type | Notes |
|---|---|---|
| `item_id / cost_category_id / cost_version_id` | uuid | standard scope |
| `unit_cost / effective_from / effective_to / source` | numeric / date / enum | MANUAL \| ROLLUP \| IMPORT |
| `planned.is_approved / approved_at / source` | bool / timestamptz / enum | approval before activation |
| `rollup.bom_level / old_cost / new_cost / delta / breakdown` | int / numeric / jsonb | multi-level rollup result |

**Natural keys:** `(tenant_id, item_id, cost_category_id, cost_version_id)`

**Source tables:** `costing.standard_cost`, `costing.planned_standard_cost`, `costing.cost_rollup_run`, `costing.cost_rollup_line`

**API surface:** `/api/v1/standard-costs`, `/api/v1/cost-rollups`, `/api/v1/cost-categories`

### CostRevaluation

**Kind:** `document` · **Identity:** UUID id; unique (tenant, document_number) in target; line unique per scope.

Standard-change or cost-correction revaluation document (T-24); value-only posting per item/location/would-be WO.

| Field | Type | Notes |
|---|---|---|
| `revaluation_type / cost_version_id / scope` | enum / uuid / jsonb | STANDARD_CHANGE \| COST_CORRECTION |
| `status / posted_transaction_id / reason / document_number` | enum / uuid / text / text | document lifecycle and evidence |
| `line.item_id / location_id / work_order_id` | uuid | revaluation scope |
| `line.old_cost / new_cost / qty / value_delta` | numeric(38,12) | value-only delta |
| `line.inventory_transaction_id` | uuid | ledger link for the line |

**Natural keys:** `(tenant_id, document_number)`

**Source tables:** `costing.cost_revaluation`, `costing.cost_revaluation_line`

**API surface:** `/api/v1/cost-revaluations`, `/api/v1/cost-revaluations/{id}/{approve,post,reverse}`

**Notes:** As-built transition only flips status and emits an event; target requires a real T-24 posting path.

### LandedCost

**Kind:** `document` · **Identity:** UUID id; unique (tenant, document_number) in target; allocation unique (landed_line, receipt_line).

Actual or estimated landed-cost allocation to received quantities (T-26/T-27), by weight/quantity/amount/per-line; value only, no qty change.

| Field | Type | Notes |
|---|---|---|
| `vendor_id / vendor_bill_id / document_number / transaction_date` | uuid / text / date | source and date |
| `allocation_basis / status / total_amount / currency_code / estimated` | enum / enum / numeric / text / bool | WEIGHT \| QUANTITY \| AMOUNT \| PER_LINE; DRAFT..POSTED..REVERSED..VOID |
| `line.cost_category_id / description / amount / allocation_basis_override` | uuid / text / numeric / enum | landed cost component |
| `allocation.item_receipt_line_id / item_id / qty_basis / weight_basis / amount_basis / allocated_amount` | uuid / numeric | allocation result; total = line amount |
| `allocation.cost_layer_id / cost_ledger_entry_id` | uuid | resulting layer/journal link |

**Natural keys:** `(tenant_id, document_number)`

**Source tables:** `costing.landed_cost`, `costing.landed_cost_line`, `costing.landed_cost_allocation`, `costing.estimated_landed_cost_template`, `costing.estimated_landed_cost_template_line`

**API surface:** `/api/v1/landed-costs`, `/api/v1/landed-costs/{id}/allocations`, `/api/v1/estimated-landed-cost-templates`

**Notes:** Allocate only to posted receipt lines; allocation sum must equal line amount per currency. Estimated and actual should reconcile.

### CogsAdjustment

**Kind:** `document` · **Identity:** UUID id; unique (tenant, document_number) in target.

System COGS true-up/recalculation adjustment document (T-25): value-only, item/cost-object/period scoped.

| Field | Type | Notes |
|---|---|---|
| `adjustment_type / status / reason` | enum / enum / text | UNDERWATER_TRUE_UP \| RECALC \| ROUNDING \| RETURN_COST |
| `source_cost_run_id / posted_transaction_id / total_value_base / document_number` | uuid / uuid / numeric / text | source run and posting result |
| `line.item_id / item_cost_id / original_transaction_line_id / adjusts_period_id` | uuid | correction scope |
| `line.value_delta / estimated / posted_transaction_id` | numeric / bool / uuid | value correction and posting |

**Natural keys:** `(tenant_id, document_number)`

**Source tables:** `costing.cogs_adjustment`, `costing.cogs_adjustment_line`

**API surface:** `/api/v1/cogs-adjustments`, `/api/v1/cogs-adjustments/{id}/{approve,post,reverse}`

**Notes:** As-built transition does not post; target must route through one posting service.

### CostVariance

**Kind:** `ledger_fact` · **Identity:** UUID id; no natural key; source fact linkage logical.

Purchase-price, production, unbuild, WIP, landed or exchange variance record with amount, account and source references.

| Field | Type | Notes |
|---|---|---|
| `variance_type / amount_base / account_ref / fiscal_period_id` | enum / numeric / text / uuid | variance classification and finance refs |
| `item_id / inventory_transaction_id / inventory_transaction_line_id` | uuid | item and ledger fact |
| `vendor_bill_line_id / work_order_id` | uuid | boundary references (logical) |
| `status / detail` | enum / jsonb | OPEN \| CLOSED; structured evidence |

**Natural keys:** `target: (tenant, variance_type, source_fact, source_line)`

**Source tables:** `costing.cost_variance`

**API surface:** `/api/v1/cost-variances`

**Notes:** Variance rows are value facts, not stock quantities; link them to the same posting/period as the causing document.

### CostCategory

**Kind:** `reference` · **Identity:** UUID id; unique (tenant, code); template line unique (template, category).

Cost-element taxonomy (material, labour, machine, overhead, freight, duty, other) and templates assigning categories to items.

| Field | Type | Notes |
|---|---|---|
| `code / name / category_type` | text / enum | MATERIAL \| LABOR \| MACHINE \| OVERHEAD \| FREIGHT \| DUTY \| OTHER |
| `is_rollup_input / sort_order / is_active` | bool / int / bool | standard rollup inputs |
| `template_line.percentage / fixed_amount / sort_order` | numeric / int | template weights |

**Natural keys:** `(tenant_id, code)`

**Source tables:** `costing.cost_category`, `costing.cost_template`, `costing.cost_template_line`

**API surface:** `/api/v1/cost-categories`, `/api/v1/cost-templates`

## Consignment

Vendor consignment agreements and ownership-transfer/consumption evidence on the ownership dimension.

### ConsignmentAgreement

**Kind:** `document` · **Identity:** UUID id; unique (tenant, agreement_number); item scope unique (agreement,item,location).

Vendor consignment terms plus covered item/location and owned/consigned status pair; consigned qty is owned stock only on consumption/sale.

| Field | Type | Notes |
|---|---|---|
| `agreement_number / vendor_id / currency_code` | text / uuid / text | agreement identity and supplier |
| `status / start_date / end_date / payment_trigger` | enum / date / enum | DRAFT \| ACTIVE \| SUSPENDED \| TERMINATED; ON_CONSUMPTION \| ON_SALE |
| `terms / approved_by / approved_at` | jsonb / uuid / timestamptz | terms and approval evidence |
| `item.item_id / location_id / consigned_status_id / owned_status_id` | uuid | coverage and status pair |
| `item.unit_cost / min_qty / max_qty / is_active` | numeric / bool | commercial bounds |

**Natural keys:** `(tenant_id, agreement_number)`

**Source tables:** `consigned.consignment_agreement`, `consigned.consignment_agreement_item`

**API surface:** `/api/v1/consignment-agreements`, `/api/v1/consignment-agreements/{id}/{activate,suspend,terminate}`

**Notes:** Consigned stock is not a separate balance table: it is the ledger `ownership='CONSIGNED'` dimension with a consigned status. Never flip ownership via status change.

### ConsignmentOwnershipTransfer

**Kind:** `document` · **Identity:** UUID id; unique (tenant, document_number); line unique (tenant, header, line_number).

Ownership-event document: receipt into consignment (T-21), consume/sale ownership transfer (T-22) or consigned adjustment (T-23).

| Field | Type | Notes |
|---|---|---|
| `consignment_agreement_id / vendor_id / transfer_type` | uuid / enum | RECEIPT_TO_CONSIGNED \| CONSUME_ON_SALE \| RETURN_TO_VENDOR \| ADJUST |
| `status / transaction_date / external_ref / memo` | enum / date / text / text | standard document lifecycle |
| `vendor_bill_id / posted_transaction_id / reversal_of_transfer_id` | uuid | payable and reversal linkage |
| `line.item_id / location_id / bin_id / lot_id / serial_ids / uom_id` | uuid / array | physical identity |
| `line.from_ownership / to_ownership / from_status_id / to_status_id / qty / unit_cost / value_base` | enum / enum / uuid / numeric | ownership/status transition pair |

**Natural keys:** `(tenant_id, document_number)`

**Source tables:** `consigned.consignment_ownership_transfer`, `consigned.consignment_ownership_transfer_line`

**API surface:** `/api/v1/consignment-transfers`, `/api/v1/consignment-transfers/{id}/{submit,approve,post,reverse,void}`

### ConsignmentConsumption

**Kind:** `ledger_fact` · **Identity:** UUID id; unique (tenant_id, source_transfer_line_id) as built — one consumption row per source transfer line; not per agreement/item/location/period.

Consumption/value trail (and period key) for consigned stock, tied to ownership transfer, item, location and optional vendor bill.

| Field | Type | Notes |
|---|---|---|
| `consignment_agreement_id / item_id / location_id / consumption_date / period_key` | uuid / date / text | consumption scope and accounting period |
| `qty_consumed / value_base` | numeric(38,12) | actual consumed quantity/value |
| `source_transfer_id / source_transfer_line_id / vendor_bill_id` | uuid | causal transfer and payable |

**Natural keys:** `(tenant_id, source_transfer_line_id)`

**Source tables:** `consigned.consignment_consumption`

**API surface:** `/api/v1/consignment-consumption`, `/api/v1/consigned/balances`

**Notes:** Should be append-only (as-built: no append-only trigger). Make one source of truth for consigned consumed value. The as-built unique key makes a second consumption correction for the same line impossible without a new source line or schema change.

## Cross-cutting links & read models

Typed provenance between source documents and ledger facts; reporting views are read-only projections.

### DocumentLink

**Kind:** `link` · **Identity:** UUID id; unique (tenant, link_type, from_type, from_id, to_type, to_id).

Typed provenance edge between a source document/boundary record and a ledger posting or other document. As of P4-3 / 0042 the ledger writes LEDGER_SOURCE (registered source document -> INVENTORY_TRANSACTION) and LEDGER_REVERSAL (original transaction -> reversal transaction) edges; legacy free-text source columns remain during the compatibility window.

| Field | Type | Notes |
|---|---|---|
| `link_type` | enum | CONVERTED_FROM \| BILLS \| RECEIPT_FOR \| REVERSAL_OF \| APPLIED_TO \| LEDGER_SOURCE \| LEDGER_REVERSAL \| ... |
| `from_type / from_id / to_type / to_id` | text / uuid | polymorphic ends; LEDGER_SOURCE from_type is a registered source_document_type code; INVENTORY_TRANSACTION is the ledger target type |
| `qty / amount_base / created_by` | numeric / uuid | optional effect amount and actor; ledger edges carry absolute header totals (0 for balanced internal moves / value-only qty) |

**Natural keys:** `(tenant_id, link_type, from_type, from_id, to_type, to_id)`

**Source tables:** `platform.document_link`

**API surface:** `/api/v1/document-links`

**Notes:** As of 0042: LEDGER_SOURCE from (source_doc_type, source_doc_id) to the posted INVENTORY_TRANSACTION is written in the posting transaction (insert ON CONFLICT DO NOTHING on the natural key); LEDGER_REVERSAL from the original transaction to its reversal is written whenever reversal_of_transaction_id is set. Value-document reversals (COST_REVALUATION_REVERSAL, COGS_ADJUSTMENT_REVERSAL, LANDED_COST_REVERSAL) are compensating documents with their own LEDGER_SOURCE edge, not txn->txn reversals. Boundary modules adopt the DocumentLink helper (P4-3b): quality holds/releases, count variance/consigned-adjustment, procurement landed-cost bridges, pricing coupons and item type migration write typed links through the shared helper; a posting covered by a domain link gains the ledger provenance edge in addition. Legacy domain links/rows are retained. P4-3b completion: read-only registry API GET /api/v1/source-document-types and /{code}; tools/provenance_checks.py P-00..P-07 completeness gates; tools/provenance_backfill.py (read-only dry-run, deterministic pre-cutover links only, idempotent --apply); CI provenance-gates; legacy source columns and QUALITY_HOLD:<status> retained through the proposed deprecation window (earliest removal 2027-07-01); posted-link FK enforcement deliberately gate-only; per-tenant registry extension deferred. Generic link: its edges are (from_type,from_id) and (to_type,to_id), not a fixed ER relationship; it therefore appears as an isolated box in inventory-erd.mmd. Adopt it through the source registry and validated links, not as a static FK.

### SourceDocumentType

**Kind:** `reference` · **Identity:** code (text PK): exact legacy source_doc_type string, case-sensitive (e.g. ITEM_RECEIPT, TRANSFER_ORDER, quality.inspection).

Global source-document type registry (D-09 / P4-3, 0042): the registered vocabulary of source_doc_type codes used by ledger provenance edges and the legacy inventory_transaction header; system-seeded, read-only for tenants.

| Field | Type | Notes |
|---|---|---|
| `code` | code | registered source_doc_type string, 1-64 chars, same shape as the document-link entity-type pattern |
| `label / domain` | text | human label; owning domain INVENTORY \| PROCUREMENT \| COSTING \| MANUFACTURING \| WMS \| QUALITY \| CONSIGNED \| SALES |
| `description` | text | what document/posting writes this code (seed documentation) |
| `is_active` | bool | false retires a code for new provenance; historical rows/edges remain readable |
| `created_at / updated_at / version` | timestamptz / int | audit + optimistic version; touch trigger on update |

**Natural keys:** `code`

**Source tables:** `platform.source_document_type`

**API surface:** 

**Notes:** Global reference data like currency: no tenant_id, no RLS, no FKs; every tenant reads the same 35 seeded codes. Only the migration/owner writes (runtime role SELECT only when the role exists). Seeded by migration 0042 from the exhaustive source_doc_type literal inventory of app code at 0041, including quality.inspection and the six WMS_* codes. IMPORT is an adjustment_source, not a source_doc_type; STANDARD is a work-order/assembly type and costing method, not a source type. Validation: LedgerService.post rejects an unknown code (UNKNOWN_SOURCE_DOCUMENT_TYPE), an inactive code (SOURCE_DOCUMENT_TYPE_INACTIVE) and a source_doc_id without a type (SOURCE_DOCUMENT_TYPE_REQUIRED) with HTTP 422 before writing; a registered type without an id remains a legacy label with no edge. P4-3b adds the read-only registry API (GET /api/v1/source-document-types, /{code}, scope platform.reference.read); the global 35-code registry remains read-only for tenants, and per-tenant extension is deferred (re-open trigger/design recorded in phase4/provenance.md §11.4.2). Validation/consumption is in app/core/document_links.py; completeness is checked by tools/provenance_checks.py.

