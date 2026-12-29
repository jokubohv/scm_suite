# Inventory data model — as-built audit

**Commit:** `8058075` (`main`). **Method:** static only — no database was queried. Counts come from
loading every `app/modules/*/tables.py` with `importlib` and walking the SQLAlchemy `MetaData`, reading
migrations `0004–0014` and `0015–0032`, and using `design/DATA-MODEL.md` §1, §6–§16, §22.2 as intent.
Service code was read only where it changes what the schema means. "Metadata" = declared SQLAlchemy
model; "DDL" = what migrations create; the installed schema is the union. **Audited groups (86 tables):**
`item_master` 21 · `traceability` 7 (4 registry + 3 numbered) · `inventory_ledger` 22 · `costing` 25 ·
`counts` 6 · `consigned` 5.

---

## 1. How to read the schema

### 1.1 Footprint

| Group | Module(s) | PG schema | Tables | Cols | FK | UQ | CK | IX |
|---|---|---|---|---:|---:|---:|---:|---:|
| Item master | `item_master` | `item_master` | 21 | 296 | 51 | 26 | 20 | 25 |
| Traceability registry | `traceability` | `traceability` | 4 | 68 | 9 | 8 | 10 | 8 |
| Numbered inventory | `traceability_numbered` | `traceability` | 3 | 48 | 9 | 5 | 8 | 8 |
| Inventory ledger | `inventory_ledger` | `inventory_ledger` | 22 | 410 | 31 | 42 | 29 | 35 |
| Costing & valuation | `costing` | `costing` | 25 | 366 | 70 | 48 | 52 | 39 |
| Counts | `counts` | `counts` | 6 | 107 | 21 | 13 | 19 | 11 |
| Consignment | `consigned` | `consigned` | 5 | 92 | 27 | 11 | 14 | 11 |
| **Total** | **7 modules** | **6 schemas** | **86** | **1,387** | **218** | **153** | **152** | **137** |

86 tables, 1,387 columns; 218 FK constraints, 153 UQ, 152 CHECKs (63 enum/in-list), 137 indexes (12 unique, all partial). `traceability_numbered` is a Python grouping only: both modules set `schema="traceability"` (`traceability/tables.py:30`, `traceability_numbered/tables.py:31`); there is no `numbered_inventory` schema. Table names and counts match the design for all six groups (`design/DATA-MODEL.md:113-126`). Metadata is not the whole installed schema: 0010 hand-writes the three balance tables as SQL (`0010_ledger_balances.py:16`), and migrations add 43 FKs, partial indexes, checks and triggers absent from `tables.py` (see §1.3, §1.5). Counts below are metadata unless labelled DDL/migration.

### 1.2 Shared columns: strong baseline, real exceptions

- **Tenancy is universal**: 86/86 tables carry `tenant_id` plus a FK to `platform.tenant.id` (`mk`/`_tenant_fk`, e.g. `inventory_ledger/tables.py:62-74`); none is global-scope.
- **PKs are four-way**: 73 use `id` UUID PK; 12 use composite PKs (`item_inventory`, `item_purchasing`, `item_sales`, `item_accounting`, `item_location`, `item_bin`, `item_category_member`, `item_matrix_member`, `item_uom`, `serial_number_history`, `cost_layer_consumption`, `cost_ledger_entry`); **1 has no PK** — `inventory_commitment_allocation`'s `pk_alloc` is only a `UniqueConstraint` (`inventory_ledger/tables.py:300-325`). 13 tables therefore lack the design's universal `UNIQUE (tenant_id, id)` (`design/DATA-MODEL.md:38`).
- **Audit block is near-universal**: `created_at/updated_at` are missing only on `cost_ledger_entry` and `serial_number_history`; `version` is missing on those two plus `cost_layer_consumption` and `inventory_count_snapshot`; `created_by/updated_by` also on `item_category_member` and `item_matrix_member`. Append-only tables swap audit columns for business timestamps (`occurred_at`, `created_at`, `effective_date`): `cost_ledger_entry` has **no insertion timestamp**.
- **Types are disciplined**: 116 numeric columns, all `NUMERIC(38,12)`, no floats; dates `DATE`, stamps timezone-aware. But `ledger_sequence` and `last_ledger_sequence` are `INTEGER` (`inventory_ledger/tables.py:84,207`), as are `allocation_seq` and `snapshot_ledger_sequence`; costing `entry_seq`/`layer_seq`/`consumption_seq` are `BIGINT`.
- **Activity/soft-delete flags are inconsistent**: `inactive_at` only on `item`, `location`, `lot`; `inactive_reason` only on `location`, `lot`; `is_inactive` only on `location`, `cost_template`; `is_active` on ten others. No CHECK ties `is_active` to `inactive_at`.
- **Conventions not followed**: ids are `uuid.uuid4()` in inventory services (`inventory_ledger/service.py:390,396,446`), not UUIDv7 (`design/DATA-MODEL.md:30`); no `COMMENT ON` exists in any migration and no table/column comments despite `design/DATA-MODEL.md:24`.

### 1.3 Tenancy/FK style and the metadata-vs-DDL gap

128 FKs are composite `(tenant_id, x_id) → (tenant_id, id)`; 86 are tenant-only; 4 are currency FKs (`landed_cost`, `estimated_landed_cost_template`, `location_costing_group`, `consignment_agreement` → `platform.currency.code`). All are `NO ACTION` except `fk_landed_cost_vendor` (`ON DELETE SET NULL`, `0017_procurement_billing.py:59`) and `fk_item_purchasing_preferred_vendor` (`ON DELETE SET NULL`, `0015_procurement_vendors.py:214-216`). 51 distinct tables are FK targets. **43 FKs exist only in migrations**: 1 `uom_type.base_uom_id` (`0005_item_master_uom.py:59-60`); 3 `item_sales`→pricing FKs (`0006_pricing.py:30-34,247-269,294`); 6 deferred item-master FKs (`0007_traceability_registry.py:37-44`, closed :257); 8 ledger→item/uom/location/bin/status FKs (`0008_ledger_core.py:133-169`); 21 of 22 lot/serial deferred FKs (`0013_numbered_inventory.py:50-73`, closed :525; only `inventory_transfer_line.serial_id` has no column — it uses `serial_ids UUID[]`); `item_purchasing.preferred_vendor_id` (`0015_procurement_vendors.py:214`); 3 costing→procurement FKs (`0017_procurement_billing.py:58-67`). So the static installed chain is **218 + 43 = 261** FKs, not 218, and a metadata-only reader will wrongly report the migration-closed FKs as missing.

FK closure is deliberately partial but has no single written rule. Core current-state tables get almost none (see §2.3). **`posted_transaction_id` is logical everywhere**: 11 core + 15 boundary tables carry it; the only FK into `inventory_transaction` from any table is `inventory_transaction_line.fk_line_txn` (`inventory_ledger/tables.py:158`). `source_doc_type` / `source_doc_id`, `movement_type`, line `reason_code_id`, and the copied `transaction_date` on line/detail are likewise unprotected; they exist for the design's (unbuilt) partitioned shape.

### 1.4 The three data planes and their enforcement

1. **Append-only facts (8 tables, DB-enforced)**: `inventory_transaction`, `_line`, `_detail` (0008 reject trigger + REVOKE UPDATE/DELETE, `0008_ledger_core.py:68-83,126`), `cost_ledger_entry`, `cost_layer_consumption` (`0011_costing.py:156-160`), `serial_number_history` (`0013_numbered_inventory.py:330-331`), `inventory_count_snapshot`, `inventory_count_recount` (`0014_counts.py:113-116`).
2. **Mutable current state/read models**: `inventory_balance`, `_bin`, `_lot`, `inventory_in_transit`, `inventory_commitment`, `_allocation`; `item_cost`, `cost_layer`, `group_average_balance`; the `serial_number` projection; all document headers/lines.
3. **Masters/reference**: the 21 item-master tables, `location/zone/bin/inventory_status`, `lot`, `inventory_reason_code`, cost categories/templates, etc.

Enforcement is uneven: only the 3 ledger facts lose `UPDATE/DELETE` by grant; costing/counts/serial append-only tables keep grants and rely on triggers (`0011_costing.py:196-203`, `0014_counts.py:158-168`). **There is no "immutable after posting" trigger on ledger documents** — adjustments, worksheets, transfers, transfer orders and distributions have no DB guard once `posted_transaction_id` is set; only the service blocks re-posting. Costing has a narrow `trg_cost_version_guard` and a weak `trg_revaluation_posted_guard` (`0012_costing_standard.py:74-105`); counts has `trg_inventory_count_posted_immutable` (`0014_counts.py:90-100,119`); `item`/`item_inventory` protect immutable columns (`0004_item_master.py:113-151`); `serial_number` only lets the posting trigger rewrite its projection (`0013_numbered_inventory.py:157-168,326-327`). `inventory_commitment` is one mutable row with no history rows; `consignment_consumption` is not append-only.

### 1.5 Partitioning: three parents, one documented ledger deviation

Only `costing.cost_ledger_entry` (RANGE `effective_date`), `costing.cost_layer_consumption` (RANGE `created_at`) and `traceability.serial_number_history` (RANGE `occurred_at`) are partitioned (`costing/tables.py:229,275`, `traceability_numbered/tables.py:183`). 0011 creates 24 monthly partitions per costing parent (2026-01..2027-12; `0011_costing.py:67-69,96-106`); 0013 creates **6** months of history partitions at run time (`0013...py:106-121`). **The ledger is not partitioned**, contrary to `design/DATA-MODEL.md:93`: the 0008 docstring calls it a development simplification (`0008_ledger_core.py:8-11`) and `ledger.partition.maintenance` is a no-op ("no partitioned ledger parent tables exist", `app/core/jobs/handlers.py:966-969`); this is an accepted residual (`verification/evidence/RESIDUALS/REMEDIATION-REPORT.md:53`). Partition keys were forced into costing uniqueness (`uq_entry_seq` and `uq_entry_line_run` include `effective_date`; `uq_consumption_seq` includes `created_at`; PKs are `(id, date)` — `costing/tables.py:224-231,257-263`). Costing partitions stop at 2027-12 and history starts at migration time for 6 months; **no worker maintains either** (the only partition job is the no-op ledger one), so inserts past those windows will fail.

### 1.6 Naming and generated-constraint caveats

Tables are singular and match design names 1:1, but the naming convention is applied on top of already-named constraints, yielding `ck_item_inventory_item_inventory_costing_method`, `ck_inventory_transaction_line_ck_line_qty_class`, `ck_uom_uom_factor_positive`; 0010's DDL constraint names differ from the metadata for the same balance constraints. `pk_alloc` names a unique constraint; `DOC_STATUSES` is defined but unused (`inventory_ledger/tables.py:43`); `document_number` is nullable on all 5 ledger + 3 costing docs; the 5 ledger tables have a unique document_number constraint, the 3 costing tables do not; `counts` settings sit in namespace `inventory` (`counts.*`) because FS-00's CHECK was frozen (`0014_counts.py:29-34`).

---

## 2. Core entity/table maps

### 2.1 `item_master` — 21 tables, 296 columns (FS-01)

**Purpose.** Item identity/taxonomy, UoM engine, per-item inventory/purchasing/sales/accounting settings,
location/bin defaults, matrix/kit/group structure, barcodes/aliases/categories. **Tables (21):**
`item_type_definition`, `uom_type`, `uom`, `item`, `item_category`, `item_category_member`,
`item_inventory`, `item_purchasing`, `item_sales`, `item_accounting`, `item_location`, `item_bin`,
`item_matrix_option`, `item_matrix_option_value`, `item_matrix_member`, `item_barcode`, `item_alias`,
`item_related`, `kit_group_member`, `uom_conversion`, `item_uom`.

**Keys/graph.** `item` → `item_type_definition`, `uom` (base_uom_id), `uom_type` (units_type_id),
`item_category`, self (`matrix_parent_id`) (`item_master/tables.py:121-151`). `uom` → `uom_type`;
`uom_conversion` → uom/uom_type; 1:1 extensions (`item_inventory`, `item_purchasing`, `item_sales`,
`item_accounting`, `item_location`, `item_bin`) and `item_uom`/`item_category_member`/`kit_group_member`
→ item; matrix option/value/member; barcode/alias/related → item. 0007 closes
`item_location.location_id/default_bin_id/default_status_id`, `item_bin.location_id/bin_id`,
`item_inventory.default_status_id`; 0015 closes `item_purchasing.preferred_vendor_id`. **Never closed**:
`item_inventory.stock_uom_id`, `item_purchasing.purchase_uom_id`, `item_sales.sale_uom_id`, `item_location.cost_group_override_id`,
`item_barcode.uom_id`, `kit_group_member.uom_id`. (0005 and 0006 close `uom_type.base_uom_id` and the three `item_sales` pricing links.)

**Constraints/enums.** `uq_item_number`; `uq_item_barcode_value`; `uq_item_alias_scope`;
`uq_item_related_scope`; `uq_uom_type_code`; `uq_uom_type_code_scope`; 6 partial unique indexes (primary
barcode/category/UoM, preferred location/bin, item UPC). 20 CHECKs, 8 enum:
`item_inventory.costing_method` (6 values, **no `LOT`**; `item_master/tables.py:226`), `created_from`,
barcode_type, alias_type, relation_type, member_type, `item_uom.role`. No `GROUP_AVERAGE ⇒ location_has_group` check, no `requires_expiry` column; `item_type_id` immutability is a 0004 trigger,
not a CHECK.

**Lifecycle.** No status column. `item.is_active` + `inactive_at` (no `inactive_reason`); other lookups
use `is_active` (`cost_template` uses `is_inactive`). `item_type_definition` is the 24-type posting
taxonomy; `uom_type`, `uom` are seeded per tenant. No ledger state here.

**Drift.** Costing-method vocabulary differs from `item_cost`/`cost_ledger_entry` (6 vs 7 incl. `LOT`);
many designed deferred FKs unclosed; a `GROUP_AVERAGE` item can exist without a costing group
(`group_worksheet_guard` is defined at `costing/service.py:917` but never called).

### 2.2 `traceability` — 7 tables across two modules, 116 columns (FS-03 + FS-06)

**Purpose.** Storage topology (`location` hierarchy, `zone`, `bin`), inventory-status registry
(availability/committable/sellable/consigned flags); numbered identity (`lot`, `serial_number`) plus
append-only serial movement/status `serial_number_history`. **Tables.** Registry: `location`, `zone`,
`bin`, `inventory_status` (`traceability/tables.py:63-190`). Numbered: `lot`, `serial_number`,
`serial_number_history` (`traceability_numbered/tables.py:76-186`).

**Keys/graph.** `id` PK except `serial_number_history` `(id, occurred_at)`. `location.parent_id` →
location; `zone.location_id` → location; `bin.location_id/zone_id` → location/zone, `capacity_uom_id` →
uom; `lot` → item; `serial_number` → item + current location/bin/status; `serial_number_history` → serial
only. Transaction/location/bin/status columns on history are logical (partition rule);
`serial_number.last_transaction_id` is logical. 0013 adds the lot/serial FKs onto ledger/cost tables.

**Constraints/enums.** Unique: `uq_location_code` + partial `uq_location_unallocated`; `uq_zone_code`;
`uq_bin_code`; `uq_status_code` + partial `uq_status_default` (`is_default AND NOT is_consigned`);
`uq_lot_number`; `uq_serial_number`; `uq_serial_number_history` incl. occurred_at. CHECKs:
`location_type` (6), `zone_type` (5), `bin_type` (5), serial `state` (7), serial `ownership` (2), history
`event` (8), `is_unallocated ⇒ type=UNALLOCATED`, expiry≥manufacture, cost≥0, non-empty codes. 0007 seeds
7 statuses: `AVAILABLE`, `HOLD`, `DAMAGED`, `RETURNED`, `CONSIGNED_GOOD`, `USED`, `REFURB`
(`0007...py:47-55`). `inventory_status` flags are the single availability source.

**Lifecycle / state.** `serial_number.state` is a projection; `serial_number_history` append-only;
triggers derive both from inserted ledger detail and commitment allocations and enforce
`traceability.projection_write` on direct update (`0013...py:157-168,326-345`); 0007 triggers guard
location cycles, UNALLOCATED sentinel identity and bin-zone/location match. `lot.is_active` +
`inactive_at`; `location.is_inactive` + `inactive_at` + `inactive_reason`. No ledger effect.

**Drift.** Design's 7 traceability tables become two Python modules but one schema — implementation split
only. History's location/bin/status FKs are absent (partition rule); `location`/`lot` have
extra `inactive_reason`; `serial_number` has no `inactive_at`; history has only 6 months of partitions
and no maintenance (§1.5).

### 2.3 `inventory_ledger` — 22 tables, 410 columns (FS-04)

**Purpose.** System of record: immutable posting header/line/detail, materialised balances, commitments,
stock transfers (one-step and staged TO), adjustments, absolute worksheets, bootstrap distributions,
reason codes, import batches. **Tables (22).** Posting: `inventory_transaction`, `_line`, `_detail`.
Positions: `inventory_balance`, `inventory_balance_bin`, `inventory_balance_lot`, `inventory_in_transit`.
Commitments: `inventory_commitment`, `inventory_commitment_allocation`. Documents: `inventory_transfer`
(+`_line`), `transfer_order` (+`_line`), `inventory_adjustment` (+`_line`), `inventory_worksheet`
(+`_line`), `inventory_distribution` (+`_line`). Reference/tooling: `inventory_reason_code`,
`import_batch`, `import_batch_row`.

**Keys/graph (as installed).** `line → transaction` (the only FK into a transaction); `detail → line` (no
header FK); 0013 adds lot/serial on detail. 0008 adds line→item/location/status/uom,
adjustment_line→item, transfer_line→item, transfer_order_line→item, distribution_line→item (but **not**
worksheet_line→item) — and no balance FKs. Current-state FKs: `inventory_balance` only tenant+lot+serial
(no item/location/status FK); `inventory_balance_bin` lot/serial only; `inventory_balance_lot` lot only;
`inventory_commitment` tenant only; `inventory_in_transit` tenant only (no `transfer_order_line` FK);
document headers have no from/to-location FK. `inventory_commitment_allocation` has commitment FK only
and **no PK**.

**Constraints/enums (29 CHECKs, 12 enum domains).** `uq_txn_ledger_sequence`; partial
`uq_txn_idempotency`, `uq_txn_reversal`; `uq_line_number`; 3 balance keys (8/8/6 cols, NULLS NOT
DISTINCT); `uq_commitment_source` (unconditional) plus 0009 partial `uq_commitment_active_source`; 0009
`uq_alloc_serial` + duplicate 0013 `uq_alloc_active_serial`; `uq_in_transit_line`; per-document
number/line uniques; `uq_import_idem`/`uq_import_row`. Enums: `transaction_type` **T-01..T-30** (30;
`inventory_ledger/tables.py:35`); line `movement_type` (30); `qty_class` (2); line `ownership` (3, incl.
`IN_TRANSIT`); commitment status(4)/source_type(4); adjustment_source(4); distribution_mode(2);
reason_type(6); import status/type/row (7/6/5). Bounds and `qty_in_transit=qty_fulfilled−qty_received`
trigger (`0009...py:29-46`). **Missing vs design**: line `qty_base<>0 OR movement_type IN (...)` check
(`design/DATA-MODEL.md:330`; only `validate_command`, `service.py:147-197`); any `movement_direction`
check; **8 ledger `status` columns have no CHECK** (`inventory_transfer`, `transfer_order` ×3,
`inventory_in_transit`, `inventory_adjustment`, `inventory_worksheet`, `inventory_distribution`) despite
`DOC_STATUSES`.

**Lifecycle.** Ad-hoc service transitions: DRAFT → `submit` → PENDING_APPROVAL; adjust/worksheet/
transfer post from DRAFT/PENDING_APPROVAL/APPROVED → POSTED + `posted_transaction_id`; reverse →
REVERSED; pre-post void → VOID (`inventory_ledger/documents.py:396-500`). `transfer_order` also has
`fulfilment_status` (PENDING/PARTIALLY_FULFILLED/FULFILLED) and `receipt_status`
(PENDING/PARTIALLY_RECEIVED/RECEIVED/CLOSED); its `status` goes
DRAFT→PENDING_APPROVAL→APPROVED→FULFILLED→CLOSED|CANCELLED (`documents.py:764-1038`). No explicit
transition table (counts has one — §2.5). `inventory_commitment` is
ACTIVE/PARTIALLY_FULFILLED/FULFILLED/RELEASED with `released_qty`; `import_batch` is
UPLOADED→VALIDATING→VALIDATED→POSTING→POSTED|PARTIAL|FAILED.

**Ledger vs current state.** Only transaction/line/detail are append-only facts; balances, commitments,
in-transit and all documents are mutable. Posting upserts balances from detail dimensions
(`service.py:517-584`) but hard-codes `value_base=0`, `qty_on_order=0`, `qty_backordered=0` on insert and
only updates `qty_on_hand`, `last_ledger_sequence`, `last_posting_at`. `qty_on_order` has one extra
writer (`facade.py:170-184`), `qty_committed` is written by commitment code, but **`value_base` and
`qty_backordered` have no writer in `app/modules`**. `inventory_balance_lot` never updates
`qty_committed` despite the column (`service.py:574-584`). `qty_available` is GENERATED in 0010
(`0010...py:39`) but a plain default-0 column in metadata (`inventory_ledger/tables.py:209`).

**Drift / gaps (high-signal).**
- **Balance metadata ≠ DDL**: metadata's `ck_balance_on_hand` (`tables.py:217`) is not in 0010; 0010's `ck_balance_lot_committed` (`0010...py:96`) is not in metadata; names differ (`uq_balance_key` vs DDL `uq_inventory_balance_key`, `ck_balance_committed` vs `ck_inventory_balance_ck_balance_committed`). `service.py:545`'s `ON CONFLICT ON CONSTRAINT uq_inventory_balance_key` relies on the DDL name. Qty bounds and the design's covering/partial indexes are not all present.
- `inventory_transaction_detail` has **no unique detail key**, PK `(id)` only, no nonzero check, no BRIN, no header FK; `line` lacks `ix_line_lot`/`ix_line_serial`; header has no BRIN or fiscal-period FK.
- `posted_transaction_id` is **not unique** on the five ledger docs (design says unique) and is never an FK. `uq_commitment_source` (unconditional) forbids re-committing a source line after release, contradicting 0009's "ACTIVE only" comment and making `uq_commitment_active_source` redundant; `uq_alloc_serial` and `uq_alloc_active_serial` are exact duplicates.
- **Imports never post**: `post_import` calls `create_adjustment` (DRAFT only), then marks rows and batch `POSTED` without calling `post_adjustment`; `import_batch_row.inventory_transaction_id` is never set (`documents.py:1560-1621`). Design's T-31 does not exist.
- `inventory_commitment_allocation` has no PK; worksheet prohibitions and "detail sums = line qty" are not DB-enforced; `inventory_worksheet_line` lacks item/location/status FKs.

### 2.4 `costing` — 25 tables, 366 columns (FS-05)

**Purpose.** Cost-object state, FIFO/LIFO/specific layers and consumption, append-only cost journal,
standard costing (versions, planned, rollup, revaluation), variances, COGS true-ups, landed cost and
estimated landed-cost templates, location costing groups, categories/templates. **Tables (25).** State:
`item_cost`, `cost_layer`, `cost_layer_consumption`, `cost_ledger_entry`, `group_average_balance`,
`location_costing_group`, `location_costing_group_member`. Standards: `cost_version`,
`planned_standard_cost`, `standard_cost`, `cost_rollup_run`, `cost_rollup_line`, `cost_revaluation`,
`cost_revaluation_line`. Variances/adjustments: `cost_variance`, `cogs_adjustment`,
`cogs_adjustment_line`. Landed: `landed_cost`, `landed_cost_line`, `landed_cost_allocation`,
`estimated_landed_cost_template`, `estimated_landed_cost_template_line`. Catalog: `cost_category`,
`cost_template`, `cost_template_line`.

**Keys/graph.** `item_cost` has a 6-part NULLS-NOT-DISTINCT key (tenant,item,location,
location_costing_group,lot,serial; `costing/tables.py:145-149`) and FKs to item, location, group
(+lot/serial 0013). `cost_layer → item_cost` + self `derived_from_layer_id`;
`source_inventory_transaction_line_id` is logical. `cost_layer_consumption → cost_layer`;
`consuming_transaction_line_id`/`cost_ledger_entry_id` logical. `cost_ledger_entry → item_cost`,
`cost_layer`; txn/line, `cost_run_id`, `fiscal_period_id`, reversal/adjusts ids are logical.
`cost_variance → item, fiscal_period` + 0017 vendor_bill_line; txn ids and `work_order_id` logical.
`cogs_adjustment_line → cogs_adjustment,item,item_cost,adjusts_period`; `landed_cost → currency` + 0017
vendor; `landed_cost_allocation → landed_cost_line,item` + 0017 item_receipt_line (its `landed_cost_id`,
`cost_layer_id`, `cost_ledger_entry_id` have no FK); `cost_revaluation_line → revaluation,item,location`;
`work_order_id` logical. Standards → item/category/version; rollup lines → run/item/category;
`location_costing_group_member → group,location`; group → currency; `cost_template` →
item_type/item_category.

**Constraints/enums (52 CHECKs).** `uq_item_cost_key`; `uq_layer_seq`; `uq_consumption_seq` (incl.
created_at); `uq_entry_seq`, `uq_entry_line_run` (both incl. effective_date, nulls not distinct);
`uq_landed_alloc` (nulls not distinct); `uq_standard_cost`, `uq_planned_standard`, `uq_rollup_line`,
`uq_group_balance`, `uq_*_posted` (cogs/landed/revaluation), partial `uq_elc_template_default`, and
`uq_location_costing_group_member.location_id` (≤1 group per location). Enums: item_cost status
(CURRENT/PENDING_RECALC/UNDERWATER), costing_method (7 incl. LOT), layer status
(OPEN/EXHAUSTED/REVALUED), cost entry movement (8), cost category type (7), `variance_type` (11),
variance/COGS/landed/costing-group/version/rollup/revaluation/template statuses. Checks include
`ck_item_cost_value_exists = qty_on_hand <> 0 OR value_base = 0` (weaker than design's "value exists ⇔
qty≠0"), `ck_cost_layer_status_consistent`, layer qty bounds, `landed_cost.total_amount >= 0`,
`ck_cogs_adjustment_reason <> ''`.

**Lifecycle.** `item_cost.status` CURRENT/PENDING_RECALC/UNDERWATER; `cost_layer.status` consistent with
qty_remaining; `cost_version` PLANNED→ACTIVE→SUPERSEDED; `cogs_adjustment` DRAFT/PENDING_APPROVAL/
APPROVED/POSTED/REVERSED, `cost_revaluation` and `landed_cost` add VOID; `cost_variance` OPEN/CLOSED;
rollup QUEUED/RUNNING/SUCCEEDED/FAILED; `group_average_balance` CURRENT/BALANCING/UNDERWATER.
`standard_cost` windows cannot overlap (trigger `reject_standard_cost_overlap`, 0012:52-75 — it creates
`btree_gist` but no exclusion constraint). Transitions are hard-coded in `costing/service.py:510-539,583-640,791-821`.

**Ledger vs state.** `cost_ledger_entry` + `cost_layer_consumption` are append-only value facts
(partitioned); item_cost/layers/group balance/standard/variance/doc rows are mutable state. Cost journal
and layer→ledger-line links are logical, not FKs.

**Drift / gaps.** **FS-05 document "post" does not post**: `transition_revaluation` and
`transition_cogs_adjustment` only flip `status='POSTED'` + emit an event; `posted_transaction_id` stays
NULL and no ledger/cost entry is written (`costing/service.py:510-538,791-820`). `transition_landed_cost`
writes allocations + events but no `PostingPort` call; the real T-26/T-27 value-only posting is done only
by procurement's bridge (`procurement/service.py:4442-4520`). No listener consumes
`cost.revaluation.posted`/`cost.adjustment.posted`. Partitioning weakens `uq_entry_seq` and
`uq_entry_line_run` to date-scoped, `uq_consumption_seq` to created_at-scoped
(`costing/tables.py:258-263,225-231`). `cost_ledger_entry` has no `created_at`; `adjusts_period_id` is on
both entry and adjustment line; `group_average_balance` duplicates `item_cost` for group items with no
reconciliation; `cost_variance.work_order_id` / `cost_revaluation_line.work_order_id` remain logical;
`landed_cost.vendor_bill_id` is logical.

### 2.5 `counts` — 6 tables, 107 columns (FS-07)

**Purpose.** Cycle-count plans/filters, count documents, position-keyed lines, immutable snapshot
revisions, recount attempts; approved variances post as ledger T-20. **Tables (6).** `count_plan`,
`count_plan_filter`, `inventory_count`, `inventory_count_line`, `inventory_count_snapshot`,
`inventory_count_recount`. **Keys/graph.** All `id` PK. `count_plan_filter → count_plan`;
`inventory_count → count_plan, platform.app_user`; `inventory_count_line → count,item,bin,location,uom,inventory_status` (0014 closes all metadata FKs); `snapshot → count,item,location,status,self(recalc)`; `recount → line`. **Lot/serial columns on line and snapshot
have no FK** — declared deliberate in the module docstring (`counts/tables.py:1-8`) although design §7
lists them. **Constraints/enums (19 CHECKs, 9 enum domains).** `uq_count_plan_code`;
`uq_count_plan_filter_order`; `uq_inventory_count_number`; position uniques on line/snapshot (NULLS NOT
DISTINCT) + line number; recount attempt. Enums: plan status(3), frequency(5), filter
type(7)/operator(2), count type(3), count status(8:
DRAFT/OPEN/COUNTING/PENDING_REVIEW/APPROVED/REJECTED/POSTED/CANCELLED), line count_status(5),
ownership(2). `variance_qty` is `GENERATED counted_qty − snapshot_qty` (`counts/tables.py:218`);
`ck_inventory_count_line_snapshot` is the tautology `snapshot_qty = snapshot_qty` (`tables.py:232`). 0031
replaces the old NULLS-NOT-DISTINCT unique constraint with partial index `uq_inventory_count_posted_txn`
(`0031_count_post_txn_idx.py:33-47`); metadata already carries it (`counts/tables.py:185-190`), so a
fresh DB gets the fix directly. **Lifecycle / state.** Explicit state machines at
`counts/engine.py:43-63`: count DRAFT→OPEN→COUNTING→PENDING_REVIEW→APPROVED→POSTED (REJECTED/CANCELLED
branches); line PENDING→COUNTED/RECOUNT_REQUIRED, REJECTED→RECOUNT_REQUIRED; plan ACTIVE↔PAUSED→ARCHIVED.
Snapshot and recount are append-only by trigger (`0014:113-116`); `inventory_count` has a
posted-immutability trigger (`0014:90-100,119`); recalculation appends a new snapshot via
`recalculated_from_id`. Counts are operational docs + derived snapshot; the only ledger effect is T-20
via `counts/engine.py:430-490`. **Drift.** Tautological check; unconditional `counted_qty>=0` vs design's
negative policy; snapshot has no `uom_id` (line does) and no bin/lot/serial FKs; DDL counts settings in
`inventory` namespace (`0014:29-34`); `counted_qty>=0` and `count_round`/`scope`/`reason` are actual
extras.

### 2.6 `consigned` — 5 tables, 92 columns (FS-13, migration **0027**)

**Purpose.** Vendor consignment: agreements/covered items, ownership transfers (T-21/T-22/T-23),
consumption audit. Consigned stock is **not a separate position table** — it is ledger
`ownership='CONSIGNED'` with `inventory_status.is_consigned=true`. **Tables (5).**
`consignment_agreement`, `consignment_agreement_item`, `consignment_ownership_transfer`,
`consignment_ownership_transfer_line`, `consignment_consumption` (migration `0027_consigned.py`, not the
0007–0014 block). **Keys/graph.** All `id` PK. `agreement → procurement.vendor, platform.currency`;
`agreement_item → agreement,item,location,two inventory_status`; `transfer → agreement, procurement.vendor, procurement.vendor_bill, self(reversal_of_transfer_id)`; `transfer_line → transfer,item,location,uom,bin` (**no FK to lot/status/serial_ids**); `consumption → agreement,item,location,vendor_bill,source transfer,source transfer line`. These 4 constraints (8 refs)
are the only core→boundary FKs in metadata. **Constraints/enums (14 CHECKs).** agreement number;
agreement_item scope; transfer number; `uq_consignment_transfer_posted`; line number;
`uq_consignment_consumption_source`. Enums: agreement status (DRAFT/ACTIVE/SUSPENDED/TERMINATED),
payment_trigger (ON_CONSUMPTION/ON_SALE), transfer status
(DRAFT/PENDING_APPROVAL/APPROVED/POSTED/REVERSED/VOID), transfer_type (RECEIPT_TO_CONSIGNED/
CONSUME_ON_SALE/RETURN_TO_VENDOR/ADJUST), from/to ownership with `from <> to`; period regex, qty>0,
cost≥0. A 0027 trigger enforces `consigned_status.is_consigned=true` and owned=false
(`0027_consigned.py:81-102`). **Lifecycle/state.** Agreement DRAFT→ACTIVE↔SUSPENDED→TERMINATED; ownership
transfer document states; consumption rows have no status and **no append-only trigger** (only
touch/agreement guards, 0027:104-116). T-21/22/23 are posted via `inventory_ledger.facade`
(`consigned/service.py:899-1027`) and recorded in the ledger's ownership dimension. **Drift.** Migration
0027 (design M13), not 0007–0014; extra `reversal_of_transfer_id`, `approved_by/approved_at`,
`external_ref`, line `bin_id`; design §15's status row omits `APPROVED` though §19 expects it (actual has
it); consumption not append-only; lot/status/serial FKs missing; direct procurement FKs blur the
boundary.

---

## 3. Boundary references (seams only)

**Inbound (boundary → core).** 82 boundary tables carry **166 composite FKs** (332 column refs) into just **10 core tables** — all master/reference data, never ledger or costing state. No boundary module (pricing, procurement, manufacturing, wms, replenishment, quality, extensions) has a FK to `inventory_transaction*`, `item_cost`, `cost_ledger_entry`, balances, counts or consignment documents.

| Core target | FK constraints | Boundary tables | Modules (boundary tables) |
|---|---:|---:|---|
| `item_master.item` | 54 | 54 | extensions 6, manufacturing 12, pricing 5, procurement 11, replenishment 9, wms 11 |
| `traceability.location` | 43 | 41 | extensions 1, manufacturing 8, procurement 5, replenishment 10, wms 17 |
| `item_master.uom` | 22 | 22 | manufacturing 9, procurement 8, wms 5 |
| `traceability.bin` | 18 | 11 | manufacturing 1, wms 10 |
| `traceability.inventory_status` | 10 | 9 | manufacturing 3, procurement 1, wms 5 |
| `traceability.lot` | 8 | 8 | manufacturing 4, wms 4 |
| `costing.cost_category` | 4 | 4 | manufacturing 4 |
| `traceability.zone` | 3 | 3 | wms 3 |
| `inventory_ledger.inventory_reason_code` | 2 | 2 | manufacturing 2 |
| `item_master.item_category` | 2 | 2 | pricing 2 |

**Outbound (core → boundary).** Metadata: 4 FK constraints (8 column refs), all `consigned → procurement` (`vendor` ×2, `vendor_bill` ×2). Migration-only: `item_purchasing.preferred_vendor_id → procurement.vendor` (0015:214), `costing.landed_cost.vendor_id → procurement.vendor` (0017:58), `landed_cost_allocation.item_receipt_line_id → procurement.item_receipt_line` (0017:62), `cost_variance.vendor_bill_line_id → procurement.vendor_bill_line` (0017:66). **8 total.** `cost_variance.work_order_id`, `cost_revaluation_line.work_order_id` and `cost_ledger_entry.inventory_transaction_line_id` stay logical (no FKs).

**Logical seams.** 15 boundary tables carry `posted_transaction_id` (procurement 6, manufacturing 4, wms 5); 12 carry `serial_ids UUID[]`; 8 carry a non-FK `lot_id`; core counts/consigned also use `posted_transaction_id`. `inventory_transaction.source_doc_type`/`source_doc_id` are polymorphic: 26 distinct `source_doc_type` literals appear in `app/modules`/`app/api` (e.g. `ITEM_RECEIPT`, `ASSEMBLY_BUILD`, `WMS_PICK_TASK`, `VENDOR_BILL`), with no registry or CHECK and a bare UUID id. Design §22.2 also lists a `cost_ledger_entry → inventory_transaction_line` edge, never closed. The seam is deliberately reference-data-strong and transaction-weak.

---

## 4. Comparison with `design/DATA-MODEL.md` (sections 6–10, 12–16)

**Migration facts.** 32 linear revisions, single head `0032_currency_global_writes` (chain guard: 32 revisions, no errors). Core block: `0007` 4 registry tables → `0008` 19 ledger tables → `0009` guards → `0010` 3 raw-DDL balance tables → `0011` 18 costing → `0012` 7 standard costing → `0013` 3 numbered (6 history partitions, 21 deferred FKs) → `0014` 6 counts; `0031_count_post_txn_idx` is a data-shape fix (`0032` is platform currency only). `item_master`'s 21 are `0004` (19) + `0005` (2); the 5 `consigned` tables came from `0027_consigned`, not 0007–0014. All table counts/names match design §2/§4/§6/§7/§8/§9/§15 exactly; differences are constraints, partitioning, lifecycle and vocabulary:

| # | Design says | As-built |
|---|---|---|
| 1 | `inventory_transaction_line`/`_detail` partitioned by month (`:93`) | Not partitioned; only 0011's 2 costing journals + `serial_number_history` are. Job is a no-op (`handlers.py:966-969`); accepted residual (`RESIDUALS/REMEDIATION-REPORT.md:53`). |
| 2 | T-01..T-31 incl. import T-31 (`:329,848`) | T-01..T-30 only (`inventory_ledger/tables.py:35`, `service.py:32`); imports create DRAFT adjustments and never post (`documents.py:1560-1621`). |
| 3 | `ledger_sequence`/`last_ledger_sequence` BIGINT (`:329,332`) | both INTEGER (`inventory_ledger/tables.py:84,207`). |
| 4 | detail PK `(id,transaction_date)` + 7-col unique + nonzero CHECK (`:331`) | PK `(id)`, no unique, no nonzero check, no header FK, no BRIN. |
| 5 | line lot/serial indexes, txn BRIN, covering/partial balance indexes, line nonzero CHECK (`:330,332`) | Absent. Only service validation (`service.py:147-197`); value-only movement types wider than design's check. |
| 6 | `ck(status)` on every ledger doc (`:337-346,882-884`) | 8 ledger status columns have no CHECK; `DOC_STATUSES` unused. |
| 7 | `posted_transaction_id UUID NULL UNIQUE` (`:50`) | Not unique on 15 of 26 carrying tables: the 5 ledger docs + 6 procurement + 3 manufacturing + 1 costing line; never an FK. The 3 costing document headers, counts, consignment transfer, WIP transaction and 5 WMS task tables do have unique constraints. |
| 8 | balance checks incl. qty_committed≥0, qty_available≥0; value/on-order/backorder columns; covering index (`:332`) | 0010 adds generated qty_available but not qty_on_hand check; metadata adds on-hand that DDL lacks; DDL lot check absent from metadata; names differ; `value_base`/`qty_backordered` never written. |
| 9 | balance/commitment FK deps to item/location/status; item-master deferred FKs (`:216-230`) | No such FKs (balance lot/serial only, commitment none); many item_master FKs never closed; counts line/snapshot lot/serial FKs intentionally absent per module docstring (`counts/tables.py:1-8`). |
| 10 | item_inventory `costing_method` includes LOT (`:216`) | 6 values, no LOT (`item_master/tables.py:226`); item_cost/cost_ledger_entry have 7 incl. LOT. |
| 11 | `uq(tenant, entry_seq)` and line/movement/run unique (`:380`) | Both include `effective_date`; consumption unique includes `created_at` (`costing/tables.py:258-263,225-231`); documented partition consequence (`0011_costing.py:8-12`). |
| 12 | item_cost `value exists ⇔ qty<>0`; T-24/T-25/T-26 via document post (`:377-380,894-895`) | Weaker `qty<>0 OR value=0`; revaluation/COGS/landed document transitions add no ledger post, `posted_transaction_id` stays NULL (`costing/service.py:510-538,791-820`). |
| 13 | counts `counted_qty>=0 OR item allows negative`; snapshot checks (`:431-432`) | Unconditional `counted_qty>=0`; `ck_inventory_count_line_snapshot` is `snapshot_qty=snapshot_qty`; lot/serial FKs absent. |
| 14 | consigned created at M13 with `status` incl. APPROVED (§19, :896) but §15 row omits it (`:727`) | 0027; actual includes APPROVED; extra `reversal_of_transfer_id`, approvals, `external_ref`, line `bin_id`; consumption not append-only. |
| 15 | comments required (`:24`), UUIDv7 (`:30`), unique doc numbers (`:50`) | No `COMMENT ON`; `uuid4`; `document_number` nullable on all 8 ledger/costing docs that have it; unique on all 5 ledger docs and absent on the 3 costing docs. |
| 16 | append-only tables lose UPDATE/DELETE by grant (`:76`) | Only 3 ledger tables do (`0008:126`); everything else trigger-only; `inventory_commitment` history rows and `consignment_consumption` are not append-only. |
| 17 | worksheet prohibited for numbered/group-average/consigned; serial count=qty trigger (`:344-345`) | Neither a DB trigger nor ledger validation; `group_worksheet_guard` helper unused (`costing/service.py:917`); worksheet_line lacks item/location/status FKs. |

---

## 5. Highest-value observations for the clean model

| # | Observation |
|---|---|
| 1 | **Keep the two-plane spine, name it explicitly.** 8 append-only fact tables vs mutable current state. Preserve the split, but give each derived table a stated "rebuildable from ledger_sequence" contract. |
| 2 | **Keep the composite-tenant FK discipline, finish it.** 86/86 tenant_id + 128 composite FKs is excellent, but current-state tables are where it stops (balance has no item/location/status FK; commitment/in-transit none; `posted_transaction_id` zero FKs across 26 tables). |
| 3 | **One DDL source of truth.** Metadata vs 0010 DDL drift (`qty_available` generated vs plain, missing/extra checks, different names, `service.py:545` conflict target) is a live bug vector. Generate both from one definition. |
| 4 | **Decide partitioning or drop it.** The movement ledger is not partitioned while costing journals/serial history are, with hard-coded windows and no maintenance. Partition keys already leak into costing unique keys. |
| 5 | **One sequence/ID decision.** `ledger_sequence` is INTEGER from `max()+1` with only a per-idempotency-key lock (`service.py:298-301`); concurrent distinct postings can collide. Use a DB sequence or UUIDv7 and BIGINT. |
| 6 | **The transaction-type × movement-type matrix is overloaded.** 30 T-codes + 30 movement types + 9 value-only types + free-text `movement_direction` + missing `qty_base<>0` check. Model `movement_kind` (physical vs value-only) as first-class and derive transaction type. |
| 7 | **Ownership vs qty_class vs in-transit is three representations.** Line ownership includes IN_TRANSIT; qty_class includes IN_TRANSIT; `inventory_in_transit` is a third table. Pick one in-transit semantics and one ownership enum (consignment already works well as ownership). |
| 8 | **Don't let document state machines be prose.** 8 ledger status columns unchecked; posting from DRAFT/PENDING_APPROVAL/APPROVED differs from design; transfer-order states are a subset. Counts' explicit transition dicts (`counts/engine.py:43-63`) are the template. |
| 9 | **Close the post-posting guard gap.** No immutable-after-posting trigger on ledger documents; only 3 posting tables reject mutation at DB. Make posted docs/lines immutable, correction by reversal only, and make `posted_transaction_id` unique. |
| 10 | **Commitments are the weakest state model.** One mutable row, no history, unconditional source unique + redundant partial, duplicate serial unique indexes, no PK on allocation. Decide history-vs-state and add the PK. |
| 11 | **Make balance a deliberate read model.** Three half-populated projections: only balance written on posting; `value_base`/`qty_backordered` never written; `qty_committed` only on balance/lot; bin/lot via separate upserts. Pick one canonical position key and derive, or document exactly what exists. |
| 12 | **Detail is currently wasted.** No unique key (duplicate physical rows possible), no header FK, no qty nonzero check, no BRIN, no bin/status FKs. Either make it the real physical fact with key + sum invariant or fold it into the line. |
| 13 | **Costing needs one posting path.** FS-05 document posts only flip status + emit events (T-24/T-25 absent, posted_transaction_id NULL); only procurement's bridge posts landed cost. Route every value document through one idempotent posting service. |
| 14 | **Unify cost-object and standard-cost semantics.** Weak item_cost check, logical layer↔line links, item_cost + group_average_balance for group items, versions + effective rows + trigger overlap guard. Pick one representation, specify what is derived. |
| 15 | **Version the enum vocabulary.** 63 enum CHECKs; cost method 6 vs 7, ownership 2 vs 3, eight status sets. Derive CHECK lists from one Python enum module; keep open lookups only where tenants add values. |
| 16 | **Counts is the template; copy it.** Explicit transitions, immutable snapshots, append-only recounts, generated variance, T-20 via ledger. Fix the tautology, negative policy, missing snapshot UoM and use a proper snapshot revision key. |
| 17 | **Consignment blurs the boundary.** Ownership as ledger dimension is right, but `consigned → procurement` FKs and non-append-only consumption blur it. Move vendor-bill creation behind a contract and make consumption an append-only fact or derive it. |
| 18 | **A typed document link removes most logical seams.** 27 free-text `source_doc_type` values, bare UUID `source_doc_id`, 26 `posted_transaction_id` columns, `serial_ids[]`, non-FK `lot_id`s. A generic link (design's `platform.document_link`) would centralize provenance and reversal chains. |
| 19 | **Imports need a real orchestration model.** T-31 is gone; `post_import` creates DRAFT adjustments then marks rows/batch POSTED without posting or setting `inventory_transaction_id` (`documents.py:1560-1621`). Treat import as batch-of-commands with per-row idempotency + persisted txn id. |
| 20 | **Use one document-number convention.** Nullable on all 8 ledger/costing docs; unique on all 5 ledger docs, none on the 3 costing docs; `count_number` and consignment transfer number are unique. Either `NOT NULL UNIQUE(tenant,type,number)` or drop human numbers. |
| 21 | **Master-data lifecycle needs one shape.** Only `item` among 21 item_master tables has `inactive_at` (no `inactive_reason`); `is_inactive` used twice; lookups use `is_active`. Pick one tuple; item inactivation can currently leave open commitments (DM-ITEM-12 not DB-enforced). |
| 22 | **Cheap high-payoff fixes to carry forward.** Add T-31 or drop import type; add line nonzero CHECK; add 8 status CHECKs; add allocation PK; drop duplicate serial/commitment indexes; fix count tautology; add `qty_on_hand>=0` to balance DDL; one DDL source. |

---

## 6. Candidate core entity list for the new model (input, not a final model)

| Candidate entity | Source tables (as built) | Purpose | Key relations |
|---|---|---|---|
| Item | `item`, `item_type_definition`, `item_inventory`, `uom`, `item_uom` | identity, type/posting flags, stock settings, UoM | item→type/base_uom; 1:1 settings; 1:N item_uom |
| Item classification | `item_category`, `item_category_member`, `item_type_definition` | taxonomy/reporting scope | item↔category (primary), category self-parent |
| Item identifiers | `item_barcode`, `item_alias` | scanner/WMS/alternate identifiers | →item |
| Item structure | `kit_group_member`, `item_matrix_option`, `_value`, `item_matrix_member`, `item_related` | kit/group composition, matrix variants, relations | parent/member→item; option→item |
| Item site/commercial policy | `item_purchasing`, `item_sales`, `item_accounting`, `item_location`, `item_bin` | per-site/authoring item settings | →item; →location/bin/vendor/UoM where closed |
| Location | `location` | stocking/financial site, hierarchy, flags | self-parent; 1:N zone/bin |
| Zone / Bin | `zone`, `bin` | storage layout within a location | zone→location; bin→location/zone/uom |
| Inventory status | `inventory_status` | availability/committable/sellable/consigned flags | referenced by every position; seeded |
| Lot | `lot` | lot identity, expiry, cost basis | →item |
| Serial / serial event | `serial_number`, `serial_number_history` | serial identity/projection + append-only events | →item/location/bin/status; history→serial |
| Stock movement | `inventory_transaction`, `_line`, `_detail` | append-only movement/value fact at 3 granularities | header→lines→details; line→item/location/status/uom/lot/serial; detail→bin/lot/serial/status |
| Inventory position | `inventory_balance`, `_bin`, `_lot`, `inventory_in_transit` | current quantity/value by position + projections | position key item/location/status/ownership/qty_class/lot/serial (+bin); ledger seq attribution |
| Commitment / allocation | `inventory_commitment`, `inventory_commitment_allocation` | stock reservation state + bin/lot/serial allocation | →item/location/status; allocation→commitment/bin/lot/serial |
| Stock transfer | `inventory_transfer`(+line), `transfer_order`(+line), `inventory_in_transit` | one-step transfer and staged TO/in-transit | from/to location; lines→item/bin/lot/serial |
| Stock adjustment | `inventory_adjustment`(+line), `inventory_worksheet`(+line), `inventory_distribution`(+line) | incremental/absolute/bootstrap corrections | →item/location/status/bin/lot/serial; reason code |
| Reason code | `inventory_reason_code` | coded reason + account ref | open lookup |
| Cost object | `item_cost`, `group_average_balance`, `location_costing_group`(+member) | running cost per cost key | →item/location/group/lot/serial; group↔location |
| Cost layer / consumption | `cost_layer`, `cost_layer_consumption` | FIFO/LIFO/specific layers and append-only consumption | →item_cost; consumption→layer; line refs logical |
| Cost journal | `cost_ledger_entry` | append-only value movement | →item_cost/layer; txn/line/run/period logical |
| Standard cost | `cost_version`, `planned_standard_cost`, `standard_cost`, `cost_rollup_run`, `_line`, `cost_category`, `cost_template`, `_line` | standards, rollups, cost elements/templates | →item/category/version; rollup→run |
| Cost revaluation | `cost_revaluation`, `cost_revaluation_line` | standard-change/correction document | →cost_version; line→item/location |
| Cost variance | `cost_variance` | purchase/production/WIP/landed/COGS variance | →item/fiscal_period/vendor_bill_line |
| COGS adjustment | `cogs_adjustment`, `cogs_adjustment_line` | true-up/recalc/rounding/return-cost document | →item/item_cost/period |
| Landed cost | `landed_cost`, `_line`, `_allocation`, `estimated_landed_cost_template`, `_line` | landed allocation + estimated templates | →vendor/currency/receipt line/item/layer |
| Count plan / count | `count_plan`, `count_plan_filter`, `inventory_count`, `_line`, `_snapshot`, `_recount` | cycle-count plan, count, snapshot revisions, recount | count→plan; line→count/item/location/bin/uom/status; snapshot; recount |
| Consignment agreement | `consignment_agreement`, `consignment_agreement_item` | vendor consignment terms + covered items | →vendor/currency; item→agreement/item/location/statuses |
| Ownership transfer / consumption | `consignment_ownership_transfer`(+line), `consignment_consumption` | T-21/22/23 documents + consumption audit | →agreement/vendor/vendor_bill; line→item/location/uom/bin |
| Import batch | `import_batch`, `import_batch_row` | bulk import orchestration + row state | row→batch; txn link currently unused |
| **Source-document link (new)** | derived: `source_doc_type`/`source_doc_id`, `posted_transaction_id`, `serial_ids[]`, non-FK `lot_id` | replace free-text types + 26 posted-txn columns with one typed link | from/to (document/ledger) + role |

---

## Open questions

- Keep the five parallel stock-document families (transfer, transfer order, adjustment, worksheet, distribution) or collapse into one `stock_document` + typed lines? The split duplicates ~10 header/line patterns and owns 8 of the status-CHECK gaps.
- Is the ledger supposed to be partitioned in the new design; if so who owns maintenance and the 2027 horizon? If not, revert costing's partition-key-in-unique compromises?
- Should `cost_revaluation` / `cogs_adjustment` be documents at all if they never post a ledger transaction, or become posting requests that always go through the one posting service?
- What is the authoritative current cost: `item_cost`, `group_average_balance`, `cost_layer` sum, or derived from `cost_ledger_entry`? The schema maintains all four without a reconciliation constraint.
- Keep three balance projections + `inventory_in_transit` + `inventory_commitment_allocation`, or one keyed position table and derived views?
- Which references must be hard FKs (current state→item/location/status; cost journal→ledger line; posted_transaction_id→transaction) versus deliberate logical links? Today's split is neither written down nor testable.
- Should imports be a first-class posting path (T-31) or an orchestration wrapper over adjustments; should `import_batch_row.inventory_transaction_id` be populated per row?
- Should consignment stay a module with procurement FKs, or live purely in the ledger ownership dimension; should `consignment_consumption` be append-only?
- Do we standardize UUIDv7 + non-null unique document numbers and derive all CHECK enums from one shared enum module (63 CHECKs; 6-vs-7 cost methods; 2-vs-3 ownership values)?
- Which design extras should be dropped rather than re-implemented: `requires_expiry`, `GROUP_AVERAGE` location guard, worksheet prohibitions, item_sales deferred FKs, T-31, LOT on item_inventory, BRIN/covering indexes, `COMMENT ON` enforcement?
