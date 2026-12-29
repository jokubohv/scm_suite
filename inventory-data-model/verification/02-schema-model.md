# 02 — Schema & model verification

**Task:** task-6 · independent verification of the data model, its catalogues, its generator/validator and the as-built schema beneath them.
**Repo baseline:** `main` @ `8058075`.
**Audited snapshot:** 2026-12-23 08:29 ET, after the lead's text-only corrections (posted/document-number uniqueness) and the rebuild. Source docs were frozen for the final pass; hashes below were unchanged while this report was written.

| File | sha256 (prefix) |
|---|---|
| `inventory-data-model.json` | `5fc99fec…` |
| `build_model.py` | `f9f8929d…` |
| `validate_model.py` | `d8e298be…` |
| `ENTITY-CATALOGUE.md` | `5c16ed1b…` |
| `INVENTORY-DATA-MODEL.md` | `2f69b833…` |
| `VALIDATION.md` | `6ae3dc47…` |
| `GAP-REMEDIATION-PLAN.md` | `4dd3bf55…` |

**Method:** static only; no database and no HTTP. Recomputed directly from `app/modules/*/tables.py` (SQLAlchemy metadata), migrations `0004`–`0032`, services/engines and the committed `deployment/runtime.openapi.json`; then compared with the generated JSON/Markdown. `validate_model.py` was run as-is (47/47 reproduced); `build_model.py` was run in a `/tmp` copy and the four generated files compared byte-for-byte with the committed ones. No source doc was edited.

---

## Verdict at a glance

| Area | Result |
|---|---|
| Headline counts (86 / 1,387 / 52 / 70 / 26 / 13 / 39 boxes / 55 drawn / 47 checks) | **PASS** |
| Table coverage and distribution (21 / 4+3 / 22 / 25 / 6 / 5) | **PASS** — 86/86 mapped exactly once; only `platform.document_link` is extra in `source_tables` |
| Metadata constraint counts (218 FK / 153 UQ / 152 CK / 137 IX) | **PASS** |
| Installed foreign keys and "never closed" FK receipt | **FAIL — MAJOR**: 43 migration-only FKs, not 39 → **261 installed**, not ≈257; 51 FK targets, not 45 |
| Entity → table map and attribute names/types (all 52) | **PASS** except one wrong attribute type (`inventory_adjustment_line.ownership`) |
| Natural keys / identity claims | **FAIL — MAJOR** for `ConsignmentConsumption`; minor for `SerialEvent`, `CostLayerConsumption`, `CountSnapshot` |
| Relationship direction / cardinality / enforcement labels (70) | **PASS with one mislabel** (#69) — 43 FK-asserting edges all backed; 57 of 101 FK entity pairs are not modelled |
| State machines vs as-built code (13) | **PASS** for the three count machines and consignment/cost-version; **FAIL — MAJOR** for `stock-document`, `cogs-adjustment`, `import-batch`, `item-cost`, `inventory-commitment` |
| Invariants 26 IDs and owners | **PASS** (sequential, all named/owned); **two internal contradictions** (INV-13 vs CountSnapshot, INV-15 vs INV-23) |
| Enum / vocabulary consistency | **PASS** for costing method and counts; **FAIL** for `movement_direction` (missing `VALUE_ONLY`), malformed `in_transit_status`, non-list `transaction_types` |
| Validator claims and build determinism | **PASS** — 47/47 reproduced, report matches, 4 generated files deterministic; validator cannot detect the defects above |
| **Completeness verdict** | **Structurally complete and reviewable; NOT source-of-truth accurate until the MAJOR errata are fixed.** No BLOCKER. |

---

## 1. Recomputed schema facts

| Claim in pack | Independent recomputation | Verdict | Evidence |
|---|---|---|---|
| 86 core tables, distribution `item_master 21 · traceability 4+3 · ledger 22 · costing 25 · counts 6 · consigned 5` | 86 tables: `item_master 21`, `traceability 4`, `traceability_numbered 3`, `inventory_ledger 22`, `costing 25`, `counts 6`, `consigned 5` | PASS | metadata of the 7 modules; 6 PG schemas |
| 1,387 core columns | 1,387 (296 / 68 / 48 / 410 / 366 / 107 / 92) | PASS | column counts per table |
| 218 metadata FKs | 218 (`128` composite, `86` tenant-only, `4` `platform.currency`), 45 metadata target tables, all `NO ACTION` | PASS | metadata; matches `research/model-audit.md:41` |
| "≈257 installed after 39 migration-only FKs" | **43** migration-only FKs → **261 installed**; `171` composite + `86` tenant + `4` currency; **51** installed target tables | **FAIL (MAJOR)** | see §1.1 |
| 153 unique constraints / 152 CHECKs (63 in-list) / 137 indexes (12 partial unique) | 153 / 152 / 63 / 137 / 12, all 12 partial | PASS | metadata |
| PK shapes: 73 `id`, 12 composite, 1 none | 73 / 12 / 1 (`inventory_commitment_allocation` has `pk_alloc` as UNIQUE only) | PASS | metadata |
| 116 numeric columns, all `NUMERIC(38,12)` | 116, all `NUMERIC(38,12)` | PASS | metadata |
| 32 Alembic revisions, head `0032_currency_global_writes` | 32 migration `.py` files (`0001`–`0032`), head `0032` | PASS | `app/migrations/versions/` |
| 86/86 tables covered exactly once; no non-core counted | coverage = core exactly; entity `source_tables` = 86 core + `platform.document_link`, all distinct; 0 missing/extra | PASS | `physical-coverage.md` (51 rows, 86 tables) |
| `platform.document_link` exists and has the alleged fields/key | Created in `0001` via `REVISION_0001_TABLES` → `CORE_TABLES` (`0001_platform_core.py:31`); `link_type/from_type/from_id/to_type/to_id/qty/amount_base/created_by` exist; unique `(tenant,link_type,from_type,from_id,to_type,to_id)` exists | PASS | `app/core/models/platform.py:283-291` |

### 1.1 Installed FK count is 261, not ≈257 (MAJOR)

`research/model-audit.md:41` lists 39 migration-only FKs (6 + 8 + 21 + 1 + 3) and concludes "≈257". Two migrations it does not list also add FKs:

| Migration | FK(s) added | Target | Evidence |
|---|---|---|---|
| `0005_item_master_uom` | `fk_uom_type_base` (`uom_type.base_uom_id`) | `item_master.uom` | `0005_item_master_uom.py:59-60` |
| `0006_pricing` | `fk_item_sales_price_level_id`, `fk_item_sales_quantity_pricing_schedule_id`, `fk_item_sales_pricing_group_id` | `pricing.price_level`, `pricing.price_schedule`, `pricing.pricing_group` | `0006_pricing.py:30-34`, `247-269`, called at `294` |

None of these 43 names occurs in the 218 metadata FKs, and none is dropped by a later migration. Recomputing from all migration `ADD CONSTRAINT … FOREIGN KEY` sites gives **43** migration-only constraints → **261** installed (218 + 43), not 257. The same omission also makes the "45 distinct FK targets" an undercount: with migration FKs it is **51** (`+ traceability.lot`, `pricing.price_level`, `pricing.price_schedule`, `pricing.pricing_group`, `procurement.item_receipt_line`, `procurement.vendor_bill_line`). `ON DELETE SET NULL` has **two** instances, not one: `fk_landed_cost_vendor` and `fk_item_purchasing_preferred_vendor` (`0015_procurement_vendors.py:214-216`) — the audit at line 41 only names the former.

Corroborating error in the same paragraph (`research/model-audit.md:80-82`): `uom_type.base_uom_id`, `item_sales.price_level_id`, `item_sales.quantity_pricing_schedule_id` and `item_sales.pricing_group_id` are listed as **"Never closed"**, but they are exactly the four FKs now closed by 0005/0006. The remaining six items in that list are still unclosed.

Propagation to fix: `research/model-audit.md:28,41,80-82`; `API-REVIEW.md:15,114`; `INVENTORY-DATA-MODEL.md:101`. Concrete fix: change 39→43, ≈257→261, 45→51, update the closed/never-closed lists, and verify with a small migration scan (list every `ADD CONSTRAINT … FOREIGN KEY` plus the dynamic lists in 0007/0013/0006) rather than hand-counting.

*Caveat on the word "installed": no PostgreSQL was queried. The 261 is the static set of FK DDL that will exist if all migrations apply; 0013 adds its 21 with `NOT VALID` and 0008 wraps 8 in `EXCEPTION WHEN others THEN NULL`, so a live catalog check remains a worthwhile gate.*

### 1.2 Other count notes

- "86 physical tables" and the 86-table coverage are a **logical parent-table** count. At head the database also creates **54 partition children** (24 months × `cost_ledger_entry` and `cost_layer_consumption`, `0011_costing.py:67-69,96-106`; 6 monthly `serial_number_history`, `0013_numbered_inventory.py:106-121`), so `pg_class` has more relations than 86. The pack acknowledges partitioning, so this is a scope caveat rather than a defect; state "86 metadata parent tables" if the count could be read as a DB relation count.
- Consistent with the 08:29 corrections: the 5 ledger docs do have unique `document_number`; the 3 costing headers do not; 15 of 26 carrying tables lack a unique `posted_transaction_id` (11 have one). Verified: 8 nullable `document_number` columns (5 ledger + 3 costing), 5 ledger unique, 3 costing non-unique; `inventory_count.count_number` and `consignment_ownership_transfer.document_number` non-null unique.
- `migrations 0004–0032` add `must_be_whole_base_unit` with `ADD COLUMN IF NOT EXISTS` (`0005:52`) but the column is already in metadata, so 1,387 is consistent.

---

## 2. Entity-by-entity check (all 52)

All 52 entities were checked for (a) source-table ownership, (b) every attribute identifier existing on the entity's tables (prefix `header.`/`line.`/`batch.`/`row.`/`filter.`/`member.`/`planned.`/`rollup.`/`allocation.`/`template_line.`/`item.` resolved to the right table), (c) attribute type category against the column type, (d) stated natural key against actual unique constraints/indexes, and (e) notes against metadata/migrations/service code where the note makes an as-built claim. There are **no missing attribute names**; only `InventoryAdjustment` has a wrong type.

| Entity | Tables | Attrs | Natural key / notes verdict |
|---|---|---|---|
| Item | ✓ 11 | ✓ | ✓ (11 tables; unique item_number, partial UPC) |
| ItemType | ✓ | ✓ | ✓ (24 seeds verified) |
| ItemCategory | ✓ | ✓ | ✓ |
| UnitOfMeasure | ✓ | ✓ | ✓ |
| ItemUom | ✓ | ✓ | ✓ (composite PK) |
| ItemInventoryPolicy | ✓ | ✓ | ✓ (trigger claim verified, 0004:127-151) |
| ItemLocationPolicy | ✓ | ✓ | ✓ |
| Location | ✓ | ✓ | ✓ |
| Zone | ✓ | ✓ | ✓ |
| Bin | ✓ | ✓ | ✓ |
| InventoryStatus | ✓ | ✓ | ✓ (service `StatusInUse` guard verified) |
| Lot | ✓ | ✓ | ✓ |
| Serial | ✓ | ✓ | ✓ (projection trigger verified 0013:154-168) |
| SerialEvent | ✓ | ✓ | **m-5** natural key `(tenant_id, serial_id, occurred_at, event)` is not a unique constraint; only partition PK `(id, occurred_at)` + `(tenant_id,id,occurred_at)` exist |
| InventoryTransaction | ✓ | ✓ | ✓ |
| InventoryTransactionLine | ✓ | ✓ | ✓ (30 movement types, ownership legacy IN_TRANSIT both verified) |
| InventoryTransactionDetail | ✓ | ✓ | ✓ (no natural unique — stated as target) |
| InventoryBalance | ✓ | ✓ | ✓ (0010 generated `qty_available` vs metadata plain is correctly flagged as drift) |
| InventoryBalanceBin | ✓ | ✓ | ✓ |
| InventoryBalanceLot | ✓ | ✓ | ✓ |
| InventoryInTransit | ✓ | ✓ | ✓ |
| InventoryCommitment | ✓ | ✓ | ✓ DTO note verified (`source_ref`, `expires_at` accepted at `schemas/inventory.py:624-636`; not columns); **SM-3** |
| CommitmentAllocation | ✓ | ✓ | ✓ (unique `pk_alloc`, no PK) |
| InventoryAdjustment | ✓ | **m-4** | `line…ownership` typed `uuid`; actual TEXT enum. **SM-1** |
| InventoryTransfer | ✓ | ✓ | ✓; **SM-1** |
| TransferOrder | ✓ | ✓ | notes accurate (3 fields separate; no posted writer; close unguarded) — but `receive_transfer_order` also has no header-state guard (see SM table); **SM-1** |
| InventoryWorksheet | ✓ | ✓ | ✓ (no ownership/uom_id correctly stated); **SM-1** |
| InventoryDistribution | ✓ | ✓ | ✓; **SM-1** (SM adds states that have no routes) |
| ImportBatch | ✓ | ✓ | notes accurate (fake POSTED); **SM-3** |
| InventoryReasonCode | ✓ | ✓ | ✓ |
| CountPlan | ✓ | ✓ | ✓ (minor editorial: work-session note) |
| InventoryCount | ✓ | ✓ | ✓ |
| InventoryCountLine | ✓ | ✓ | ✓ (`uom_id` present; unique position is NULLS NOT DISTINCT) |
| CountSnapshot | ✓ | ✓ | **M-4** no `uom_id`; identity says unique key is "in target" though `uq_inventory_count_snapshot_position` already exists as built |
| CountRecount | ✓ | ✓ | ✓ |
| ItemCost | ✓ | ✓ | ✓; **SM-3** |
| CostLayer | ✓ | ✓ | ✓ |
| CostLayerConsumption | ✓ | ✓ | **m-5** natural key omits partition key `created_at` (identity text itself says the real unique includes it) |
| CostLedgerEntry | ✓ | ✓ | ✓ |
| LocationCostingGroup | ✓ | ✓ | ✓ |
| GroupAverageBalance | ✓ | ✓ | ✓ |
| CostVersion | ✓ | ✓ | ✓ (as-built transitions match `costing/engine.py:1507-1513`) |
| StandardCost | ✓ | ✓ | ✓ |
| CostRevaluation | ✓ | ✓ | ✓ notes (no posting) ; **SM-1** |
| LandedCost | ✓ | ✓ | ✓ notes; **SM-1** |
| CogsAdjustment | ✓ | ✓ | ✓ notes; **SM-2** |
| CostVariance | ✓ | ✓ | ✓ |
| CostCategory | ✓ | ✓ | ✓ |
| ConsignmentAgreement | ✓ | ✓ | ✓ |
| ConsignmentOwnershipTransfer | ✓ | ✓ | ✓ (as-built transitions match) |
| ConsignmentConsumption | ✓ | ✓ | **M-3** wrong identity/natural key |
| DocumentLink | platform only | ✓ | ✓ (platform.document_link fields verified; not one of the 86) |

**Attribute types.** Every identifier matched an actual column after prefix resolution; the only category mismatch is `InventoryAdjustment` (`build_model.py:493`): `line.item_id / location_id / inventory_status_id / ownership` is declared `uuid`, but `ownership` is `TEXT` (`inventory_adjustment_line.ownership`). Fix: split ownership out as `enum` or change the type list to `uuid / enum`.

**Natural keys that are not enforced (MINOR).** `SerialEvent` (`build_model.py:315`) and `CostLayerConsumption` (`build_model.py:724`) are stated as natural keys but have no unique constraint on those columns; only `(tenant_id,id,occurred_at)` / `(tenant_id,cost_layer_id,consumption_seq,created_at)` respectively. `CountSnapshot` identity (`build_model.py:660`) calls the position unique "in target", but `uq_inventory_count_snapshot_position` (with `snapshot_at`, NULLS NOT DISTINCT) exists in metadata and is created by 0014. Either mark these as logical/non-unique or add the constraint; do not present them as keys.

---

## 3. Relationships (70)

| Check | Recomputed | Verdict |
|---|---|---|
| Count and endpoint/type/`via`/`meaning` completeness | 70; all endpoints in entity IDs; `one_to_many 59`, `one_to_one 10`, `many_to_one 1`; enforcement `fk 33`, `fk_migration 9`, `fk_join 1`, `logical 25`, `derived 2` | PASS |
| `fk` labels are backed by metadata FKs | 33/33 (direction: target entity is the FK child; `via` is the FK column, tenant prefix ignored) | PASS |
| `fk_migration` labels are backed by migration-only FKs | 9/9 (line→item/location/status/uom; lot→line/detail/balance; serial→detail/balance) | PASS |
| `fk_join` | 1/1 (`location_costing_group_member.location_id → traceability.location`) | PASS |
| `logical`/`derived` are genuinely not FK-enforced | 24 of 25 logical + 2 derived have no direct FK; **#69 has two metadata FKs** | **FAIL (MINOR)** |
| Cardinality vs keys | all FK-backed `one_to_one`/`many_to_one` consistent with a PK/unique; 4 `one_to_one` posted links (Adjustment, Transfer, Worksheet, Distribution) are non-unique **as built** and rely on target INV-10 | PASS as target; as-built not 1:1 |

**#69 mislabel (MINOR).** `ConsignmentOwnershipTransfer -> ConsignmentConsumption` (`build_model.py:1035`) is labelled `logical`, via `source_transfer_id / source_transfer_line_id`. Both are real metadata FKs:
`consigned.consignment_consumption (tenant_id, source_transfer_id) → consigned.consignment_ownership_transfer` and
`(tenant_id, source_transfer_line_id) → consigned.consignment_ownership_transfer_line` (`consigned/tables.py:242-243`). Fix: `enforcement: "fk"` (or `fk_join` if you want to signal two FKs to header+line); optionally add a second relationship for the line-level FK.

### 3.1 Relationship coverage is incomplete (MAJOR)

The model is not claimed to enumerate every FK, but the gap is large and hides central joins. From metadata + the 43 migration FKs there are **114 cross-entity FK edges over 101 distinct entity pairs**. Of those pairs, 44 are represented by one of the 70 relationships and **57 are absent**. Examples of central omissions:

- Cost object key: `ItemCost → Location`, `ItemCost → Lot`, `ItemCost → Serial` (only `ItemCost → LocationCostingGroup` is modelled; `Item → ItemCost` is).
- Count position: `InventoryCountLine → Item/Location/Bin/InventoryStatus/UoM`, `CountSnapshot → Item/Location/InventoryStatus` (the count's key dimensions are not relationships anywhere).
- Serial traceability: `Serial → Location/Bin/InventoryStatus` (current projection), `InventoryTransactionLine → Serial`.
- Stock key on projections: `InventoryBalanceBin → Lot/Serial`, `InventoryBalanceLot → Lot`, `CommitmentAllocation → Lot/Serial`.
- Document lines to item/lot/serial: `InventoryAdjustment/InventoryTransfer/TransferOrder/InventoryDistribution → Item` and `→ Lot`; `InventoryWorksheet → Lot/Serial`; `InventoryAdjustment/Distribution → Serial`.
- Other: `ItemCost → LocationCostingGroup` exists but `LocationCostingGroup → Location` is join-only; `CostLedgerEntry → CostLayer`; `ItemLocationPolicy → Location/Bin/InventoryStatus`; `ConsignmentAgreement → Item/Location/InventoryStatus`; `StandardCost → Item`; `LandedCost → Item/CostCategory`; `CogsAdjustment → Item/ItemCost`.

Concrete fix: add the FK-derived edges (a generated relationship list would be ~100+; at minimum add the stock/cost key dimensions above), or state explicitly in the README/§5 that relationship coverage is selective and add a machine-readable FK appendix/exports. The ERD need not draw all of them; the JSON should carry them.

---

## 4. State machines vs as-built code (13)

| Machine | As-built evidence | Verdict |
|---|---|---|
| `inventory-count` | `counts/engine.py:46-55` `COUNT_TRANSITIONS` | **PASS** — exact states + transitions (independently compared) |
| `count-line` | `counts/engine.py:57-63` `LINE_TRANSITIONS` | **PASS** — exact |
| `count-plan` | `counts/engine.py:40-44` `PLAN_TRANSITIONS` | **PASS** — exact |
| `consignment-agreement` | `consigned/service.py:403-451` allowed map: DRAFT→ACTIVE, ACTIVE→SUSPENDED, SUSPENDED→ACTIVE, ACTIVE/SUSPENDED→TERMINATED | **PASS** |
| `cost-version` | `costing/engine.py:1507-1513`; activation `costing/service.py:327`, supersede `:345` | **PASS** |
| `transfer-order-status` | `documents.py:761-1041`: submit/approve/fulfil(APPROVED\|PARTIALLY_FULFILLED guard)/close(no guard)/cancel(DRAFT\|PENDING) | **PASS with caveat** — header never writes partial/received; close is unguarded (noted), so DRAFT/PENDING/CANCELLED→CLOSED is also possible but not listed |
| `transfer-order-fulfilment-status` | `documents.py:906` always FULFILLED; PARTIALLY only target (noted) | **PASS** |
| `transfer-order-receipt-status` | `documents.py:1006` every receipt→PARTIALLY_RECEIVED, `:1019` close→CLOSED, RECEIVED never written (noted) | **PASS**; **caveat:** `receive_transfer_order` has no header-state guard (`documents.py:916-1014`) although only close's lack of guard is noted; receiving after close/cancel is possible if in-transit qty remains |
| `inventory-commitment` | `documents.py:1108` (ACTIVE/PARTIAL→FULFILLED/PARTIAL), release `:170-200` (`status = RELEASED if remaining == 0 else ACTIVE`, no state guard) | **FAIL (SM-3)** — missing `PARTIALLY_FULFILLED→ACTIVE` (partial release) and `FULFILLED→RELEASED/ACTIVE`; no notes |
| `item-cost` | `costing/engine.py:906`, `:1096` only ever write `UNDERWATER`/`CURRENT`; `PENDING_RECALC` is read-only (`engine.py:698`, `:1346`) — no writer | **FAIL (SM-3)** — CURRENT↔PENDING_RECALC unbuilt, unlabelled |
| `import-batch` | `documents.py:1504` create=UPLOADED; validate `:1534-1557` → VALIDATED or PARTIAL; post `:1560-1620` → POSTED or PARTIAL. VALIDATING/POSTING/FAILED are never written | **FAIL (SM-3)** — target states/edges unlabelled |
| `stock-document` | see below | **FAIL (SM-1)** |
| `cogs-adjustment` | `costing/service.py:791-802`: only DRAFT→PENDING→APPROVED→POSTED→REVERSED | **FAIL (SM-2)** — DRAFT→POSTED and PENDING_APPROVAL→POSTED are not accepted |

### SM-1 (MAJOR) — `stock-document` applicability is over-broad and unqualified

`build_model.py:1104` applies one 6-state/8-edge machine to 7 entities. As built (`inventory_ledger/documents.py`, `costing/service.py`, `consigned/service.py`, routers):

| Entity | As-built submissions | Mismatch with the generic machine |
|---|---|---|
| InventoryAdjustment | submit; post from DRAFT/PENDING/APPROVED `:422`; reverse; void any non-posted `:470-482` | no writer/route for PENDING_APPROVAL→APPROVED; target edge only |
| InventoryTransfer | submit; post from any state `:643` (no guard); reverse; void | no APPROVED writer |
| InventoryWorksheet | submit; post from any state `:553` (no guard); reverse; void | no APPROVED writer |
| InventoryDistribution | create DRAFT; approve DRAFT→APPROVED `:1365`; post from any state `:1440`; reverse. **No submit route, no void route** (`router.py:612-643, 798`) | machine's submit/PENDING_APPROVAL/VOID states have no paths |
| CostRevaluation | submit/approve/post-from-APPROVED/reverse only `costing/service.py:510-530`; no void route (`costing/router.py:965-970`) | machine's DRAFT→POSTED, PENDING→POSTED, APPROVED→VOID, VOID state have no path |
| LandedCost | submit/approve/post-from-APPROVED/reverse; **void only from DRAFT** `costing/service.py:583-591` | DRAFT→POSTED, PENDING→POSTED, APPROVED→VOID not accepted |
| ConsignmentOwnershipTransfer | submit/approve/post(DRAFT/PENDING/APPROVED)/void(DRAFT/PENDING/APPROVED)/reverse `consigned/service.py:834-889,1217` | matches the generic machine |

Only consignment transfer matches the generic machine end-to-end. The JSON has **no `notes`/`source`** for `stock-document`, so a JSON reader cannot distinguish built from target. This contradicts the pack's own promise at `INVENTORY-DATA-MODEL.md:368` ("Target-only states are labelled in the JSON machine notes").

Fix: either (a) split `stock-document` into the as-built family machines (ledger docs / costing docs / consignment) or (b) add `as_built` notes + per-entity allowed sets to this machine, listing which states/edges are target-only. Add a validator rule that every machine contains `notes` or `source`.

### SM-2 (MAJOR) — `cogs-adjustment` overstates transitions

`transition_cogs_adjustment` (`costing/service.py:791-802`) has exactly:
`submit DRAFT→PENDING_APPROVAL`, `approve PENDING_APPROVAL→APPROVED`, `post APPROVED→POSTED`, `reverse POSTED→REVERSED`. It rejects `DRAFT→POSTED` and `PENDING_APPROVAL→POSTED`. The JSON (`build_model.py:1114-1121`) adds both, while its note only mentions VOID and the missing real posting. The narrative says target-only states are labelled; these two edges are not. Fix: remove those two edges (matching as built) or explicitly mark them `target_only`; in either case state which document families may post without approval.

### SM-3 (MAJOR) — `import-batch`, `item-cost`, `inventory-commitment` are not as-built and unlabelled

- `import-batch` (`build_model.py:1196-1203`): as-built writes `UPLOADED → {VALIDATED, PARTIAL}` then `{VALIDATED, PARTIAL} → {POSTED, PARTIAL}` (`documents.py:1504,1551-1557,1611-1615`). `VALIDATING`, `POSTING`, `FAILED` at batch level and all transitions using them are never written. No note.
- `item-cost` (`build_model.py:1190-1195`): only `CURRENT`/`UNDERWATER` are written (`costing/engine.py:906,1096`); nothing ever sets `PENDING_RECALC` (read only at `:698,1346`). No note.
- `inventory-commitment` (`build_model.py:1179-1187`): release has no status guard and computes `status = "RELEASED" if remaining == 0 else "ACTIVE"` (`documents.py:192-195`), so `PARTIALLY_FULFILLED→ACTIVE` and `FULFILLED→RELEASED/ACTIVE` are reachable as built; the SM has neither. No note.

Fix: align each machine with the code or add explicit `notes` marking target-only edges and list the as-built writers. For all three, state "target machine; as-built writers do not implement these edges", and update `INVENTORY-DATA-MODEL.md:360-368` so its blanket claim is true.

### Counts: confirmed exact

Independently (not via the validator): all three count machines have identical state sets and identical transition sets to `COUNT_TRANSITIONS`, `LINE_TRANSITIONS`, `PLAN_TRANSITIONS` in `counts/engine.py:40-63`, including self-loops. The transfer-order "three fields" are all present (`status`, `fulfilment_status`, `receipt_status`) and their as-built values match the notes/`documents.py` line numbers cited above.

---

## 5. Invariants and vocabulary

### 5.1 Invariants (26)

| Check | Recomputed | Verdict |
|---|---|---|
| IDs / count | `INV-01`…`INV-26`, unique, sequential; count = 26 | PASS |
| Name/statement/enforcement/owner populated | 26/26; owners: Ledger 6, Costing 3, Platform/data arch 2, Traceability 2, Counts 2, plus 10 joint/single owners; no TBD | PASS |
| Target vs built clearly distinguished | Prose does: `INVENTORY-DATA-MODEL.md:412` heads the table "Enforcement (target)"; `:505` says "the model documents the target invariants, not the current permissive schema". JSON `invariants` have **no built/target field**; `enforcement` strings read as if present ("unique index", "generated column + CHECKs", "single enum source"). Several are target-only (INV-10 unique posted link, INV-13 snapshot UoM, INV-18 one vocabulary, INV-21 partial unique/derived balance), some partial (INV-01/02/04/08/22). | PASS for prose; **MINOR** for machine readability |
| Statements internally consistent | 24/26 coherent as target; **INV-13 and INV-15/INV-23 conflict** (below) | **FAIL (MAJOR)** for 2 |

**M-4 (MAJOR) — INV-13 demands a field the target entity does not have.** INV-13 (`build_model.py:1053`) says "count lines/**snapshots carry uom_id**". `CountSnapshot` has 16 columns and its attribute list (`build_model.py:663-669`, `ENTITY-CATALOGUE.md:785-797`) has **no `uom_id`**; the natural key has none; G-10 (`INVENTORY-DATA-MODEL.md:502`) and GAP M-01 (`GAP-REMEDIATION-PLAN.md:52`) say snapshot UoM is absent and must be added. So the target invariant cannot be implemented from the target entity definition. Fix: add `uom_id` (uuid, FK to `item_master.uom`, not null after backfill) to `CountSnapshot` attributes and to the coverage/identity text; align G-10/M-01 as the migration that adds it. Also decide whether inventory balance/read DTOs get `base_uom_id` (M-01 already says DTO-only) and keep INV-13 wording consistent.

**M-5 (MAJOR) — INV-15 and INV-23 disagree on how a consigned count posts.** INV-15 (`build_model.py:1055`): "A count … posts one **T-20** variance transaction". INV-23 (`build_model.py:1063`): "Consigned receipts, ownership transfers, adjustments and **counts** use dedicated **T-21/T-22/T-23** templates". As built, `counts/engine.py:401-407` raises `ProhibitedCountType` for any `ownership='CONSIGNED'` line: "consigned positions cannot post through T-20; route through the consigned adjustment path". `inventory_count_line.ownership` allows `CONSIGNED`, and `post_variance` calls `assert_postable_lines` (`counts/service.py:712`), so today a count containing consigned positions cannot post at all. Neither INV nor the gap plan says what the target is. Fix: pick one and state it — e.g. "CONSIGNED positions are excluded from count scope" (and say where that is filtered) **or** "consigned count variance is a T-23 adjustment, not the count's T-20" and change INV-15 to "one T-20 for owned positions plus T-23 for consigned". Add a reconciliation check.

**Other invariant notes (no change required):**
- INV-01: as-built 128/86/4 metadata FKs are composite/tenant-only/currency; 86 tenant-only FKs are not cross-tenant safe by pair, and logical links are unprotected; the statement says "through composite FKs and RLS", i.e. only FK-enforced edges, so it is coherent as target. The prose's "Every key and unique constraint begins with tenant_id" is not true of PK `id` (target adds `(tenant_id,id)`); phrase as target.
- INV-10's "posted_transaction_id is unique in target" is now right in the prose; 3 costing headers + count partial unique + consignment + WIP + 5 WMS already have it, 5 ledger docs do not. No change.
- INV-21: the target formula `qty_fulfilled + released_qty + qty_backordered <= qty_committed` is plausible; note the as-built `release_commitment` computes `released_qty` from the full `qty_committed` even after partial fulfilment (`documents.py:183-195`), so a target-guard test is needed.
- `owners` are team/domain labels with no registry in the repo; all 26 are populated and sensible, so no defect — just not machine-verifiable.

### 5.2 Enums / vocabulary

| Vocabulary | Recompute | Verdict |
|---|---|---|
| `costing_method` | 7 values (AVERAGE, FIFO, LIFO, GROUP_AVERAGE, STANDARD, SPECIFIC, LOT) = `item_cost`/`cost_ledger_entry` CHECKs; item-master CHECK has 6 (no LOT) | PASS — divergence is documented (D-08, as-built note 10) |
| `qty_class` | ON_HAND, IN_TRANSIT = line CHECK | PASS |
| ownership | `serial_number`/count/consignment checks OWNED\|CONSIGNED; line CHECK adds legacy IN_TRANSIT; `ownership_line` lists all 3, `ownership_position` 2; entity note says normalise legacy | PASS (documented) |
| count statuses / plan / line / count_types | equal to CHECKs and engine | PASS |
| document statuses / costing document statuses | ledger doc statuses have no CHECK (8 columns, as noted); costing/consignment have CHECKs; `document_statuses` is the union (matches `DOC_STATUSES`); cogs excludes VOID; landed/reval include VOID | PASS as union; per-family SM issues §4 |
| `in_transit_status` | enum is `["IN_TRANSIT", "PARTIALLY_RECEIVED", "RECEIVED (design/target only; no as-built writer)"]` — the third element is prose, not a status; `inventory_in_transit.status` has no CHECK; code writes only IN_TRANSIT/PARTIALLY_RECEIVED | **FAIL (m-2)** — make it `[…,"RECEIVED"]` with target-only in a note |
| `movement_direction` | model `["IN","OUT"]`; service writes **`VALUE_ONLY`** for the 9 value-only posting types (`inventory_ledger/service.py:37-45,196`); column has no CHECK | **FAIL (m-1)** — actual value set is IN/OUT/VALUE_ONLY |
| `transaction_types` | stored as a one-element prose string, not a list; its prose matches `POSTING_TYPES` T-01..T-30 and the value-only set in `service.py:35-45`; T-31 absent (confirmed) | **MINOR** — not machine-enumerable; split into a 30-value list + value-only list |
| `enums` block completeness | 21 keys vs 63 in-list CHECK constraints; many closed sets live only in field notes/CHECKs (e.g. serial `event`, `adjustment_source`, `reason_type`, `import_type`, `import_batch_row.status`, `allocation_basis`, `revaluation_type`, `cogs adjustment_type`, `variance_type`, `category_type`, `filter_type`/`filter_operator`, `frequency`, `payment_trigger`, `barcode_type`, `location_type` is present) | **MINOR** — the block is selective, not the "one vocabulary" the conventions imply |

**Enum-typed columns with no as-built CHECK beyond the 8 document statuses (m-6, MINOR):** `inventory_transaction_line.movement_direction`, `inventory_balance.ownership`/`qty_class`, `inventory_balance_bin.ownership`, `inventory_balance_lot.ownership`, `inventory_commitment.ownership`, `inventory_transaction_detail.ownership`, `inventory_in_transit.status`. The conventions say closed enums are TEXT + CHECK; the as-built notes only list the 8 document statuses. Add these to the as-built note or add the CHECKs in the target migration.

---

## 6. Validator and generator

### 6.1 What `validate_model.py` really tests

| Report/README claim | What the code does | Verdict |
|---|---|---|
| 47/47 checks pass | Ran unchanged on the frozen snapshot → 47 PASS, 0 FAIL, summary identical to `VALIDATION.md` (47 rows) | PASS |
| 86/86 core tables mapped exactly once | imports SQLAlchemy metadata for the 7 modules, compares sets, checks each table appears once in `source_tables` (lines 147-158) | PASS |
| 52/70/26/13, domains, entity kinds, IDs | self-consistent counts vs `meta.counts` (lines 92-131) | PASS (and independently confirmed) |
| "all 70 relationships resolve" | only checks FK/from/to endpoints ∈ entity IDs and enum membership of type/enforcement; **no lookup of the FK, column, unique key or direction** (lines 104-111) | accurate as "endpoints resolve"; **cannot detect #69 or the 57 missing FK pairs** |
| State machines | count machines compared exactly to `counts.engine` dicts (133-144); the other 10 only checked for state/transition membership and `applies_to` IDs (120-131) | accurate per report scope; **cannot detect SM-1/SM-2/SM-3** |
| "all entity API surfaces resolve (soft check)" | path regex against `runtime.openapi.json` only (no method/schema); 97 non-skipped surfaces, 0 unresolved | PASS; **wildcard weak**: `Item` `/api/v1/items/{item_id}/*` matches 38 paths (incl. `/api/v1/items/resolve/*`), InventoryCount 18, ConsignmentOwnershipTransfer 10 |
| ERD equality / counts / boxes / relations | recomputes `build_model.build_erd()` and compares; counts boxes/relations with regex; excluded set = 13 | PASS (39 boxes, 55 drawn = 70−15) |
| SVG preview well-formed | XML parse only; not regenerated from the MMD, not compared | PASS as stated; **caveat** (m-7) |
| README headline counts | substring presence only | PASS |
| entity attributes / natural keys / types | only requires non-empty name+type (line 101); never compares to columns | **not tested** — misses M-3/M-4/m-4 |
| runtime exactly 983 paths / 1,261 ops | 983 verified; ops 1,261 (not in validator) | PASS |

**m-7 (MINOR) — assurance gap.** The validation report is honest ("structural validation only"), but 47/47 still passes a pack with two wrong as-built counts, one wrong natural key, one wrong attribute type, one mislabelled relationship, and five inaccurate state machines. Recommended added checks (cheap, static):
1. every `fk`/`fk_migration`/`fk_join` relationship resolves to an actual FK (metadata or the migration lists) on the named `via` column, with the correct direction;
2. every entity attribute identifier exists as a column in its source tables (after `header.`/`line.` prefix resolution) and type category matches;
3. every `natural_keys` entry maps to a real PK/unique unless the text says `target`;
4. every non-count state machine has `source` or `notes`, and (where a dict/transition table exists in code) matches it;
5. `build_model` and `validate_model` run against a temp copy and compare all generated artefacts, including the SVG or explicitly declaring it non-generated.

`inventory-erd.svg` (mtime Dec 22 23:22; `inventory-erd.mmd` regenerated 08:29) is not produced by `build_model.py` (`build_model.py:1487-1496` writes only JSON/MMD/catalogue/coverage); the README calls it a rendered preview, so this is only a caveat: if the MMD changes, no check fails on a stale SVG.

### 6.2 Determinism

Ran `build_model.py` from a `/tmp` copy with the repo on `PYTHONPATH`: exit 0; `inventory-data-model.json`, `inventory-erd.mmd`, `ENTITY-CATALOGUE.md`, `physical-coverage.md` all **byte-identical** to the committed 08:29 files. Re-running `validate_model.py` reproduces `VALIDATION.md` exactly. `build_model.py` output order is deterministic (`TABLE_COVERAGE` sorted; lists are literals). **PASS.** (SVG is copied, not regenerated; `--write-report` is the only file-writing mode of the validator.)

---

## 7. Ranked defects and concrete fixes

### BLOCKER
None. The model's structure, coverage, headline counts and generated artefacts hold up; the defects below are correctable without redesign.

### MAJOR

**M-1 — Installed-FK count and "never closed" list are wrong.** 39→**43** migration-only FKs; ≈257→**261** installed; 45→**51** FK targets; two `ON DELETE SET NULL` FKs not one; four FKs called "never closed" are closed by 0005/0006.
*Evidence:* `research/model-audit.md:28,41,80-82`; `API-REVIEW.md:15,114`; `INVENTORY-DATA-MODEL.md:101`; `0005_item_master_uom.py:59-60`; `0006_pricing.py:30-34,247-269,294`; `0015_procurement_vendors.py:214-216`; `0017_procurement_billing.py:58-67`.
*Fix:* correct all five locations; add a generated FK inventory (metadata + migration DDL) to the validation script so this cannot drift; state that 261 is static DDL (0013 `NOT VALID`, 0008 swallows failures) pending a live-catalog check.

**M-2 — State machines misstate as-built behaviour and break the pack's own labelling promise.** `stock-document` (SM-1) applies one transition set to 7 families but is only fully true for consignment transfer; CostRevaluation/LandedCost/InventoryDistribution list states with no route (VOID/submit, etc.); `cogs-adjustment` (SM-2) includes two transitions the service rejects; `import-batch`, `item-cost`, `inventory-commitment` (SM-3) diverge from code with no notes. Contradicts `INVENTORY-DATA-MODEL.md:368`.
*Evidence:* `build_model.py:1104-1121,1179-1203`; `INVENTORY-DATA-MODEL.md:358-368`; `inventory_ledger/documents.py:422,470-482,553-608,643,916-1041,1365-1490,1504-1620`; `costing/service.py:510-530,583-591,791-802`; `costing/engine.py:698,906,1096,1346`; `consigned/service.py:834-889`; `costing/router.py:965-970`.
*Fix:* give every machine a `source`/`notes` and explicit `as_built`/`target_only` sets; split `stock-document` by family (ledger docs / costing docs / consignment); remove or flag cogs' two extra edges; align or annotate import-batch/item-cost/commitment; mention unguarded `receive_transfer_order` and non-APPROVED close edges. Add validator requirement: non-count machines must carry `notes`/`source` and (where a dict exists) match it.

**M-3 — `ConsignmentConsumption` identity/natural key is not the actual key.** Claim: unique `(tenant, agreement, item, location, period_key, source_transfer_line_id)`. Actual: only `uq_consignment_consumption_source (tenant_id, source_transfer_line_id)`; the other columns have non-unique indexes only. The stated 6-column key would allow only one consumption row per transfer line; the actual constraint allows at most one row per source line, no period/agreement/location uniqueness.
*Evidence:* `build_model.py:927-928`; `ENTITY-CATALOGUE.md:1142,1152`; `consigned/tables.py:231-235`; `0027_consigned.py` creates from metadata (no other unique).
*Fix:* state the real constraint and mark the larger key `target` if desired, or add the 6-column unique in a migration after dedupe; update identity + natural key + any code relying on it.

**M-4 — INV-13 requires `uom_id` on count snapshots that the target entity and base table lack.** `CountSnapshot` has no `uom_id` attribute (`build_model.py:660-671`); `inventory_count_snapshot` has none; G-10/M-01 say to add it. Fix: add `uom_id` (uuid, FK `item_master.uom`, backfilled, NOT NULL) to the entity, the target key/coverage text and the migration list; or weaken INV-13.

**M-5 — Consigned count posting is self-contradictory (INV-15 T-20 vs INV-23 T-21/T-22/T-23).** As built, `counts/engine.py:401-407` rejects any CONSIGNED line from T-20 and tells callers to use the consigned adjustment path; `post_variance` enforces it (`counts/service.py:712`); no other path is defined. Fix: choose and document (exclude consigned from count scope, or route consigned count variance to T-23 and rewrite INV-15), add the invariant/code refs and a reconciliation gate.

**M-6 — Relationship graph omits 57 of 101 FK entity pairs, including central ones.** See §3.1: ItemCost→Location/Lot/Serial, count line/snapshot→item/location/status/bin/UoM, Serial→current location/bin/status, line→serial/lot, Adjustment/Transfer/TO/Distribution→Item, CostLedgerEntry→CostLayer, etc. Fix: add FK-derived relationships (or a generated FK appendix plus an explicit "relationship list is selective" statement); at minimum add the stock-key and cost-object bands.

### MINOR

- **m-1 `movement_direction` omits `VALUE_ONLY`** (`build_model.py:1215`, `:364` vs `inventory_ledger/service.py:37-45,196`; no CHECK). Add the third value (or state that the column is not enum-constrained as built).
- **m-2 `in_transit_status` embeds prose in a value; `transaction_types` is a one-element prose list; `enums` only has 21 keys** (`build_model.py:1216,1229`; 63 in-list CHECKs). Split values from notes; align `in_transit_status` with `[IN_TRANSIT, PARTIALLY_RECEIVED, RECEIVED]`.
- **m-3 Relationship #69 enforcement is wrong** (`build_model.py:1035`): `logical` but both `source_transfer_id`/`source_transfer_line_id` are metadata FKs (`consigned/tables.py:242-243`). Set `fk`.
- **m-4 `InventoryAdjustment.ownership` typed `uuid`** (`build_model.py:493`); actual TEXT enum. Fix type to `enum` (split the attribute) and add `line.ownership` CHECK to as-built notes if meant to be closed.
- **m-5 Unbacked natural keys** as above (`SerialEvent` `build_model.py:315`, `CostLayerConsumption` `:724`) and stale "in target" on `CountSnapshot` (`:660`); mark target/logical or add uniques.
- **m-6 Enum-typed columns without as-built CHECK** beyond the 8 document statuses (`movement_direction`, balance/bin/lot ownership, `qty_class`, commitment/detail ownership, `in_transit.status`). Add to as-built notes or the target CHECK migration.
- **m-7 Validator blind spots / SVG not regenerated** (§6.1); 47/47 does not cover the defects above.
- **m-8 Editorial**: the `CountPlan` note about "the 11pm-1am / 8am ET instruction was a work-session window" (`build_model.py:620`; `ENTITY-CATALOGUE.md` CountPlan Notes) is session noise in a review deliverable; remove. Also `inventory-erd.svg` is stale by mtime vs the MMD (content appears unchanged); regenerate or note it as manual.
- **m-9 `transfer-order-status` transition table** omits reachable `DRAFT/PENDING_APPROVAL/CANCELLED→CLOSED` (close has no guard; partially disclosed in notes) and `receive_transfer_order`'s lack of a header guard (`documents.py:916-1014`). Add to notes/target guards.

---

## 8. Final completeness verdict

**Verdict: structurally complete, analytically useful, and reproducible — but NOT yet an accurate as-built reference without the MAJOR fixes.** The pack delivers all requested artefacts (design doc, 52-entity catalogue, ERD, machine-readable JSON, coverage map, validator, gap plan), every one of the 86 core tables is mapped exactly once, the entity/table/attribute names all resolve, the 13 state machines and 26 invariants are complete in shape and ownership, the count machines are set-exact against the engine, and the build/validate loop is deterministic. That is a solid review baseline.

What prevents an unqualified "complete/correct" verdict: (1) the installed-FK count and its "never closed" support list are wrong in the audit, API review and model doc (261, not ≈257; 43, not 39; 51 targets, not 45); (2) five of the 13 state machines do not match as-built code or are not labelled as target, contrary to §6.3; (3) a stated natural key is not the actual unique key; (4) INV-13 and INV-15/INV-23 conflict with the entity definition and the counts engine; and (5) the relationship set omits more than half of the real FK entity pairs, including the cost-object and count-position joins. None is a redesign blocker; all are cheap text/generator fixes plus a small validator extension. Re-run after those fixes and re-diff this file.

---

## Post-fix recheck (2026-12-23 ~08:50 ET)

Lead applied the MAJOR errata and rebuilt at 08:49:06 ET. **Sections 1–8 above describe the 08:29 snapshot; where counts differ, this section supersedes them.** Current state: **52 entities, 10 domains, 70 principal relationships, 26 invariants, 16 state machines, 15 decisions, 23 enums, 86 covered tables, 51/51 validator checks, 39 ERD boxes, 55 drawn relations.** Snapshot hashes: `build_model.py 7d673735…`, `validate_model.py ca400db8…`, `inventory-data-model.json 7c5bd45d…`, `VALIDATION.md 5b350e9a…`, `ENTITY-CATALOGUE.md e19bd257…`, `INVENTORY-DATA-MODEL.md e7c1ac34…`, `README.md 8fd6cfff…`; `verification/fk_edges.json 3093624d…` (unchanged).

**Recheck result: all six MAJOR items are fixed; no new MAJOR or BLOCKER found.** Remaining items are MINOR text/cross-reference issues (below). Re-ran `validate_model.py` → 51/51 PASS, exactly equal to `VALIDATION.md`; `build_model.py` in a `/tmp` copy → JSON, MMD, catalogue and coverage byte-identical to the committed files; all three count machines still set-equal to `COUNT_TRANSITIONS`/`LINE_TRANSITIONS`/`PLAN_TRANSITIONS`; 86/86 coverage; appendix equals `verification/fk_edges.json` (43/114/101, 79 metadata + 35 migration cross-entity edges).

| Item | Status | Evidence |
|---|---|---|
| **M-1** installed-FK count / "never closed" list | **FIXED** | 43 migration-only (1+3+6+8+21+1+3), 261 installed, 51 targets, two `ON DELETE SET NULL` (`fk_landed_cost_vendor`, `fk_item_purchasing_preferred_vendor`) in `research/model-audit.md:28,41`; "Never closed" now six and the 0005/0006 closures are called out (`:80-82`); `API-REVIEW.md:15,119`; `INVENTORY-DATA-MODEL.md:103,527-528`; README:135-139. No stale `39`/`≈257`/`45` target claim remains (grep). |
| **M-2** state machines | **FIXED** (one minor label left) | `stock-document` now applies only to Adjustment/Transfer/Worksheet/ConsignmentTransfer with `basis: target reference` + explicit as-built deltas (`build_model.py:1110-1119`); new `cost-revaluation`, `landed-cost` match `costing/service.py:510-530,583-591`; `inventory-distribution` matches approve (DRAFT only) / reverse, post edge target-guarded; `cogs-adjustment` now `APPROVED→POSTED` only; `import-batch` as-built states `UPLOADED/VALIDATED/PARTIAL/POSTED` + `target_states`; `item-cost` basis/notes mark `PENDING_RECALC` target-only; `inventory-commitment` release edges + notes added; TransferOrder notes now include `receive has no header-state guard either; close can leave in-transit qty > 0`. Counts remain exact. Residual: `inventory-distribution` still says `"basis": "as-built"` while listing only the target-guarded `APPROVED→POSTED` edge (as-built `post_distribution` has no guard — its note says so); label it "as-built states + target post guard" or mark that edge target-only. |
| **M-3** ConsignmentConsumption key | **FIXED** | Identity/natural now `(tenant_id, source_transfer_line_id)` as built + notes (`inventory-data-model.json:2738`, `ENTITY-CATALOGUE.md:1145`); no stale six-column claim remains. |
| **M-4** CountSnapshot UoM | **FIXED for target** | `uom_id` and `qty_class` added as target-only attributes with notes (`build_model.py:667-668`); `INV-13` is now implementable; as-built absence preserved in G-10/M-01. Minor: three target-only attribute tokens (`qty_class` on Count line/snapshot, `uom_id` on snapshot) do not exist in the base tables — intended, but see new-minor bullets. |
| **M-5** consigned counts / T-20 vs T-23 | **FIXED** | D-15 added (exclude CONSIGNED; T-23 if ever enabled); INV-15 says counts cover OWNED ON_HAND and allows zero-variance POSTED with no transaction; INV-23 says consigned counts never T-20; narrative §5.7 and GAP M-17/D-15 aligned; `counts/engine.py:401-407` prohibition agrees with exclusion. |
| **M-6** relationship/FK completeness | **FIXED** | `foreign_key_appendix` embedded in JSON and byte-equal to `fk_edges.json` (43 migration-only; 114 edges = 79 metadata + 35 migration; 101 pairs); `relationship_scope` labels the 70 relationships selective; `#69` no longer logical (now `fk_join`); validator checks appendix counts, resolved entities and entity-map tables (`validate_model.py:117-124`). |

### New / residual MINOR issues

1. **`G-11` cross-reference is ambiguous/wrong inside the model doc** — `build_model.py:650,667` and `INVENTORY-DATA-MODEL.md:262` say "G-11/M-17" for counts `qty_class`, but in `INVENTORY-DATA-MODEL.md:516` G-11 is reporting; the counts G-11 is the *gap plan's* numbering (`GAP-REMEDIATION-PLAN.md:31`). Fix: write "GAP G-11/M-17" or just "M-17".
2. **Catalogue intro still says fields "mirror the current schema"** (`build_model.py:1428`, `ENTITY-CATALOGUE.md:5`) while CountSnapshot/CountLine now carry target-only `qty_class`/`uom_id` absent from the base tables (correctly noted per field). Fix: "logical; as-built unless marked target".
3. **`InventoryCount` note now conflicts with revised INV-15** — "Count approval writes one T-20 transaction in the as-built model" (`build_model.py:638`, `ENTITY-CATALOGUE.md:761`) vs INV-15's zero-variance "may be POSTED with no transaction"; as built `post_variance` (not approval) writes it and emits no txn when `movements` is empty. Fix: "a POSTED count with non-zero variance has one T-20; zero-variance posts with no transaction."
4. **`inventory-distribution` basis label** (see M-2) — as-built post has no state guard (`documents.py:1440-1497`: DRAFT→POSTED and repeat POSTED→POSTED are reachable); the single APPROVED→POSTED edge is target. Fix the `basis` string/edge annotation.
5. **FK appendix wording** — "114 edges … including 43 migration-only FKs" (`INVENTORY-DATA-MODEL.md:153`, README:172) can read as 43 of the 114; only 35/43 are cross-entity (the other 8: 3 item_sales→pricing, 1 item_purchasing→procurement.vendor, 3 costing→procurement.*, 1 same-entity `fk_uom_type_base`). Appendix `meta.definitions` and counts already state 79+35; tweak the prose to "plus the 43 migration-only constraints (35 cross-entity)".
6. **#69 `fk_join` label** — both `source_transfer_id` and `source_transfer_line_id` are direct FKs to transfer header/line, not a join table; `fk_join` is unconventional here (the other `fk_join` is a real membership table). Enforcement is correctly non-logical; `fk` with the existing via note would be cleaner. Not a defect.
7. **Validator** — 51 checks now include appendix counts/entities/tables and an SVG-content check; it still does not test entity attributes vs columns, natural keys, or non-count state machines. Note that an attribute-vs-column check would need to exempt the three target-only tokens above; otherwise it would false-fail.

**Post-fix verdict: PASS.** M-1…M-6 verified closed against the 08:49 sources; core counts, coverage, ERD, appendix, validator and deterministic build all hold. Only the seven minor text/annotation points above remain; none affects the model's design or the corrected counts.
