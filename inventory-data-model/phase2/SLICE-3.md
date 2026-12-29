# Phase 2 Slice 3 — fields/constraints, C-14 FKs, identity, oracle, partitions, exit gates

**Status:** implemented and verified on disposable Postgres 17 (not committed; no production DB; no
writer/Phase 3 repair). **Pending independent review.** User confirmed SCM's current data is disposable:
real-copy duplicate measurement/backfill/rehearsal is waived; fresh rebuild (plus downgrade→re-upgrade
dirty-path tests) is accepted.

**Base:** `main` @ `8058075` + uncommitted Phase 0/1/2 slices 1–2. **Head:** `0036_default_partitions`
(36 revisions). **Migrations:** `0035_fields_fks_identity` (revises 0034), `0036_default_partitions`
(revises 0035).

**Review 10 (CHANGES REQUIRED — 0 BLOCKER / 1 MAJOR / 2 MINOR) follow-up:** MAJOR-1 fixed — the
negative-`snapshot_qty` preflight in 0035 now queries `counts.inventory_count_line` (not
`counts.inventory_count_snapshot`); the dirty test seeds `inventory_count_line.snapshot_qty = -1`; a new
dedicated 0034→head test (`test_dirty_0034_negative_count_line_fails_preflight_before_ddl`) verifies the
clear preflight message, "no DDL was executed", unchanged tautology check and no raw `CheckViolationError`.
MINOR-1/MINOR-2 are addressed in `PHASE2-EXIT.md` (qualified exit row, exact I-05 residual, 11-new-checks
wording, added stale-doc and residual-FK entries). Re-verified after the fix: 0035 **21 passed**, full
migration suite **76 passed**, oracle `ORACLE MATCH`, baseline unit/integration/platform live **96 passed**,
baseline tool 86/86, 57/57, 43/43, 294/294, 38 ok / 0 unavailable; chain guard 36, feature_sets,
parallel-plan, ruff green.

## 1. Files changed

| Path | Change |
|---|---|
| `app/migrations/versions/0035_fields_fks_identity.py` | **New**: fields, checks, 33 FKs, allocation/commitment identity, costing doc numbers; read-only preflights; guarded/idempotent upgrade/downgrade |
| `app/migrations/versions/0036_default_partitions.py` | **New**: 3 DEFAULT partitions, `ensure_month_partitions` + `_ensure_month_partition` SQL functions, downgrade default-row guard |
| `app/modules/inventory_ledger/tables.py` | line non-zero check; 8 status checks; snapshot/worksheet fields (worksheet in this module); 27 new metadata FKs; allocation PK `pk_alloc`; partial `uq_alloc_active_serial`; `uq_commitment_active_source` index (unconditional UQ removed); cross-schema FK target metadata merged for 0008's compiled DDL; `use_alter` for the forward reason-code FK |
| `app/modules/counts/tables.py` | snapshot_qty `>= 0` check; snapshot `uom_id`/`qty_class` + qty_class check/default; 6 new count FKs; count-line lot/serial |
| `app/modules/costing/tables.py` | 3 partial unique document-number indexes (`cogs_adjustment`, `landed_cost`, `cost_revaluation`) |
| `tools/inventory_baseline.py` | TARGETS 54→57 partitions, 218→251 metadata FKs, 261→294 installed FKs; `DEFAULT_PARTITIONS`; partition diff includes defaults/bounds; docstrings |
| `tools/phase2_oracle.py` | **New** installed-catalog oracle + `--write` / `--check` |
| `tools/ensure_partitions.py` | **New** job-safe month-partition maintenance CLI (calls the 0036 functions; `--dry-run`, `--json`) |
| `inventory-data-model/phase2/expected-head-catalog.json` | **New** frozen fresh-head oracle (287 tables, 859 FKs, 827 unique/PK, 551 checks, 1257 indexes, 48 costing months + 3 defaults; ~1.1 MB) |
| `inventory-data-model/inventory-data-model.json`, `verification/fk_edges.json` | **Approved count fields only**: `metadata_fk_total_all_targets` 218→251, `installed_fk_total_expected` 261→294 (`migration_only_fk_total` stays 43) |
| `app/tests/migrations/test_0035_fields_fks_identity.py` | **New**: metadata + fresh behavior (allowed/violating) + dirty 0034 preflight/downgrade/re-upgrade |
| `app/tests/migrations/test_0036_default_partitions.py` | **New**: partition bounds, month/default routing, maintenance functions/script, downgrade preflight |
| `app/tests/migrations/test_phase2_exit_gates.py` | **New**: installed oracle + metadata reconciliation + C-01/C-02a/C-14/C-16 fixture gates |
| `app/tests/utils/phase2_fixtures.py` | **New** shared disposable-DB/seed helpers |
| `app/tests/migrations/test_0033_*.py`, `test_0034_*.py` | Re-scoped for later revisions: 0033 costing index set includes doc-number indexes; 0033/0034 FK totals at their revision are 283 (0035 adds 11); 0034 chain test no longer assumes it is final head; no guard weakened |
| `app/tests/migrations/test_0001_0002_0003.py`, `app/tests/integration/platform_data/test_platform_schema_live.py`, `app/tests/unit/tools/test_inventory_baseline*.py` | Expected head → 0035/0036/0036_; partition 57; FK totals 294; CNT-01/02 now executable (0 rows on clean DB); baseline unit fixtures include defaults + 57 total |
| `design/DATA-MODEL.md` | M19 (`0035_fields_fks_identity`) and M20 (`0036_default_partitions`) rows |
| `design/feature-sets.json`, `design/parallel-plan.json` | 0035 + 0036 appended to FS-00 / PAR-00 lists |
| `app/migrations/__init__.py` | Head docstring → `0036_default_partitions` |
| `deployment/HEADLESS-READINESS.md`, `inventory-data-model/README.md`, `PHASE0-1-STATUS.md`, `phase0/BASELINE.md` | Head references → 36 / `0036_default_partitions` (historical snapshot wording preserved) |
| `inventory-data-model/phase2/PHASE2-STATUS.md`, `SLICE-3.md`, `PHASE2-EXIT.md` | Status, this handoff, honest exit-gate assessment |

## 2. Fields and constraints (0035)

* **`inventory_transaction_line`**: `CHECK (qty_base <> 0 OR movement_type IN (value-only classes))`,
  name `ck_inventory_transaction_line_ck_line_nonzero_qty`. Allowed zero-qty classes:
  `COST_ONLY`, `VARIANCE`, `REVALUATION`, `STANDARD_REVALUATION`, `COGS_ADJUST`, `LANDED_COST`,
  `LANDED_COST_EST`, `DROP_SHIP` (the classes the service writes for T-04/05/06/19/24–28; service
  already rejects qty≠0 for value-only and qty=0 for physical). Physical `RECEIPT`/`ADJUSTMENT`/
  `TRANSFER`/`COUNT_VARIANCE` at qty 0 now fail at the DB.
* **`counts.inventory_count_line`**: `ck_inventory_count_line_ck_inventory_count_line_snapshot`
  changed from `snapshot_qty = snapshot_qty` to `snapshot_qty >= 0`.
* **`counts.inventory_count_snapshot`**: nullable `uom_id` (FK to `item_master.uom`), nullable
  `qty_class` default `'ON_HAND'`, CHECK `qty_class = 'ON_HAND'`. Existing 0034 snapshot rows stay
  NULL (added without default, then default set for new rows only; **no old-row update/backfill**).
  The existing counts writer does not set `uom_id`/`qty_class`; new rows get the DB default
  `qty_class` and `uom_id` stays NULL until Phase 3 M-17. (Not an API field; nothing accepted-and-ignored.)
* **`inventory_ledger.inventory_worksheet_line`**: nullable `uom_id` (FK uom), `ownership` NOT NULL
  DEFAULT `'OWNED'` with CHECK `ownership IN ('OWNED','CONSIGNED')` (existing writer inserts still
  work via default; `uom_id` not yet written — Phase 3).
* **8 ledger status CHECKs** (explicit family sets from as-built writers + state machines):
  * `inventory_transfer.status`: DRAFT, PENDING_APPROVAL, APPROVED, POSTED, REVERSED, VOID
  * `transfer_order.status`: DRAFT, PENDING_APPROVAL, APPROVED, FULFILLED, CLOSED, CANCELLED
  * `transfer_order.fulfilment_status`: PENDING, PARTIALLY_FULFILLED, FULFILLED
  * `transfer_order.receipt_status`: PENDING, PARTIALLY_RECEIVED, RECEIVED, CLOSED
  * `inventory_in_transit.status`: IN_TRANSIT, PARTIALLY_RECEIVED, RECEIVED
  * `inventory_adjustment.status`: DRAFT, PENDING_APPROVAL, APPROVED, POSTED, REVERSED, VOID
  * `inventory_worksheet.status`: DRAFT, PENDING_APPROVAL, APPROVED, POSTED, REVERSED, VOID
  * `inventory_distribution.status`: DRAFT, APPROVED, POSTED, REVERSED
* **Document numbers**: the five ledger documents already have `(tenant_id, document_number)` UNIQUE
  constraints and are unchanged. The three costing documents whose writers generate numbers on
  transition (`COGS-…`, `REVAL-…`, `LC-…`) get partial unique indexes
  `(tenant_id, document_number) WHERE document_number IS NOT NULL`:
  `uq_cogs_adjustment_document_number`, `uq_landed_cost_document_number`,
  `uq_cost_revaluation_document_number` (NULL drafts remain unconstrained).
* **Allocation / commitment identity** (I-06 where safe; writer/reallocate stays Phase 3 M-10):
  * `inventory_commitment_allocation.pk_alloc` converted from UNIQUE to a real
    `PRIMARY KEY (tenant_id, commitment_id, allocation_seq)` (same name/columns/uniqueness; no
    writer exists, no FK references it).
  * duplicate serial unique index `uq_alloc_serial` (0009) dropped; `uq_alloc_active_serial` (0013;
    same predicate) kept and declared in metadata.
  * unconditional `uq_commitment_source` constraint dropped; the existing partial
    `uq_commitment_active_source` index (status = 'ACTIVE') is the single active-source rule and is
    declared in metadata. `documents.commit` already recovers the ACTIVE row on IntegrityError, so a
    source line can now be committed again after release (as 0009 intended).
* `posted_transaction_id` FKs: **none added** (Phase 3/M-04).

## 3. C-14 / systematic FK inventory (before → after)

**Before:** metadata 218; migration-only core 43; installed core 261. **After:** metadata **251**;
migration-only core **43** (unchanged); installed core **294**. All-schema view: metadata 782→**815**;
installed local FKs 826→**859**; installed-vs-metadata extras **44** = model's 43 + 0020's
`manufacturing.assembly_item.default_routing_id → manufacturing.routing` (outside the 86-table core model).
Verified semantically (child table/columns → target table/columns): metadata FK semantics ⊆ installed,
installed − metadata == exactly those 44, no posted FK, and existing line→item/location/status/uom +
detail→line migration FKs remain.

**33 new FKs** (all composite `(tenant_id, col) → (tenant_id, id)`, validated, in metadata + 0035;
names `fk_<table>_<column>` like the 0013 deferred FKs):

| Child table | Columns → target |
|---|---|
| `inventory_balance` | item_id→item_master.item, location_id→traceability.location, inventory_status_id→traceability.inventory_status |
| `inventory_balance_bin` | item_id→item, location_id→location, bin_id→traceability.bin, inventory_status_id→inventory_status |
| `inventory_balance_lot` | item_id→item, location_id→location, inventory_status_id→inventory_status |
| `inventory_commitment` | item_id→item, location_id→location, inventory_status_id→inventory_status |
| `inventory_commitment_allocation` | bin_id→traceability.bin |
| `inventory_in_transit` | transfer_order_line_id→inventory_ledger.transfer_order_line, item_id→item, from_location_id→location, to_location_id→location |
| `inventory_transaction_detail` | inventory_transaction_id→inventory_ledger.inventory_transaction (detail→header), bin_id→bin, inventory_status_id→inventory_status |
| `inventory_count_line` | lot_id→traceability.lot, serial_id→traceability.serial_number |
| `inventory_count_snapshot` | bin_id→bin, lot_id→lot, serial_id→serial_number, uom_id→item_master.uom |
| `inventory_worksheet_line` | item_id→item, location_id→location, inventory_status_id→inventory_status, bin_id→bin, uom_id→uom, reason_code_id→inventory_ledger.inventory_reason_code |

Lot/serial FKs already added by 0013 on line/detail/balance/bin/lot/allocation/transfer lines/adjustment/
worksheet/distribution/item_cost remain; the new `lot_id`/`serial_id` FKs are only on the two count
tables (previously absent). Why each is correct: every column is a tenant-scoped identity reference to
a registry/header row with `uq_(tenant_id,id)` (item/location/status/bin/lot/serial/uom/reason code/
header), and writers already populate them from those registries. `inventory_balance`/`bin`/`lot` and
`counts` are created by hand-written 0010/0014 DDL; the fields were added in metadata so the FK set is
complete, while 0010's raw DDL is unchanged (0035 adds the 10 balance FKs; the worksheet reason-code
FK is `use_alter` in metadata because 0008 creates `inventory_reason_code` after the worksheet line).
No semantically dubious FK was added: candidate columns intentionally left out are polymorphic/
free-text refs (`source_doc_id`, `cost_object_id`, `entity_id`, `approval_request_id`, etc.),
`posted_transaction_id`, and line-level FKs outside the C-14 scope (transfer/adjustment/distribution/
TO line uom/bin/status; `inventory_transaction_line.reason_code_id`) — recorded as residual, not claimed.

**Preflights (before any DDL on an existing DB):** orphan counts for all 33 new FK columns; physical
zero-qty lines; invalid values in the 8 status columns; negative `snapshot_qty` on
`counts.inventory_count_line` (the table that receives the `snapshot_qty >= 0` check — snapshot-table
negatives are **not** blocked because no check is added there); invalid existing `qty_class`/`ownership`
if those columns already exist; duplicate costing document numbers. Any
finding raises `Phase 2 structural preflight failed (0035 …)` listing table/column/count, “no DDL was
executed and no rows were deleted”. Downgrade preflight refuses before DDL if terminal commitments
now share a `(tenant_id, source_type, source_line_ref)` (restoring the old unconditional constraint).

**Downgrade 0035** restores the 0034 shape: drops the 33 FKs, new checks/columns, costing doc-number
indexes; restores the counts tautology; converts `pk_alloc` back to UNIQUE; recreates `uq_alloc_serial`;
re-adds unconditional `uq_commitment_source`. (It does not delete documents; column values are dropped
with the new columns as usual for schema rollback.)

## 4. Partitions (0036)

* `costing.cost_ledger_entry_default`, `costing.cost_layer_consumption_default`,
  `traceability.serial_number_history_default` — `DEFAULT` partitions on the 3 parents. Core partitions
  now **57** = 48 fixed costing months (2026-01..2027-12) + 6 serial months (anchored at migration month)
  + 3 defaults. No ledger partitioning (D-01).
* `costing.ensure_month_partitions(p_from_month date DEFAULT current UTC month, p_through_month date
  DEFAULT +1/ +2 months)` and `traceability.ensure_month_partitions(...)`: transaction-scoped
  `pg_advisory_xact_lock`, idempotent, return number created. `_ensure_month_partition(...)` helper:
  if the requested month already has rows in DEFAULT, it detaches DEFAULT, creates the month partition,
  re-inserts those rows through the parent, deletes them from DEFAULT and re-attaches DEFAULT — so
  maintenance never fails or loses rows.
* `tools/ensure_partitions.py` (DSN/DATABASE_URL, `--from-month`, `--through-month`, `--dry-run`,
  `--json`): runs the functions in one transaction; reports missing/created. Job-safe; not yet wired
  to a scheduler/job handler (residual).
* Downgrade refuses before DDL if any DEFAULT partition holds rows (would lose them); when empty,
  drops functions + defaults. Dynamically created month partitions and their rows are **kept** by
  downgrade (never deleted); re-upgrade re-creates defaults/functions.

## 5. Installed oracle + fixture gates

* `tools/phase2_oracle.py --write inventory-data-model/phase2/expected-head-catalog.json` captured a
  clean fresh head: **287 tables, 859 FKs, 827 unique/PK, 551 checks, 1257 indexes, 48 costing month
  partitions, 3 default partitions**. `--check` → `ORACLE MATCH`; `test_phase2_exit_gates` compares the
  fresh head to the frozen snapshot (tables/columns, local FKs, unique/PK, checks, indexes, fixed
  costing/default partitions) and validates the dynamic 6-month serial window separately.
* Metadata reconciliation: metadata tables/columns == installed non-partition tables; metadata FK
  semantics (815) + 44 migration-only == installed local FKs (859); unique/PK semantics = 827 exact;
  all metadata explicit indexes installed and extras == the 28 known migration-only platform/pricing
  indexes; all 11 new checks in both metadata and catalog.
* **C-01** (`test_phase2_exit_gates`): header totals = sum(lines), null-safe; fixture passes and a
  header with totals but no lines is detected.
* **C-02a**: physical (`qty_base <> 0`) lines must have details with `SUM(detail.qty_base) =
  line.qty_base`; value-only lines excluded. Fixture passes; a physical line without detail is detected.
* **C-14**: zero orphan rows for all 33 new FKs on the fixture; catalog/FK oracle proves all FKs exist.
* **C-16**: 48 costing month bounds verified, 6 serial months contiguous with expected bounds, 3
  DEFAULT bounds, total 57; routing to month vs DEFAULT partitions and maintenance auto-move verified
  in `test_0036_default_partitions`. Serial window this run: **2026-12 … 2027-05**.
* Scope: gates run on a **disposable minimal fixture**, not full production data (waived by user for
  SCM's disposable data). No claim that C-03..C-13/C-18..C-21 are zero.

## 6. Tests / evidence (disposable Postgres 17, container `inv-p2-slice3-pg-5a6888c8`, port 55435, removed)

| Command (`-o addopts=''`) | Result |
|---|---|
| `pytest app/tests/migrations -q` | **76 passed** (0033 23, 0034 24, **0035 21**, 0036 3, exit gates 2, chain 3) — after review 10 MAJOR-1 fix |
| `pytest app/tests/unit -q` (with migrated DB) | **860 passed, 1 skipped** |
| `pytest app/tests/integration -q` (with migrated DB) | **433 passed, 7 failed, 4 skipped** — same pre-existing unrelated class as slice 1 (outbox partition boundaries / 400-vs-422 validation; none touch changed tables) |
| `pytest app/tests/unit/tools/test_inventory_baseline.py test_inventory_baseline_integration.py app/tests/integration/platform_data/test_platform_schema_live.py -q` | **96 passed** |
| `python -m app.migrations.chain_guard --json` | `ok=true`, 36 revisions, tail `0035_fields_fks_identity`, `0036_default_partitions` |
| `feature_sets.py validate` / `check_parallel_plan.py` | OK, 0 warnings / OK `migrations=36` |
| `phase2_oracle.py --check` | ORACLE MATCH (287 tables, 859 FKs, 827 unique/PK, 551 checks, 1257 indexes, 48 costing months, 3 defaults) |
| `inventory_baseline.py` on clean head | alembic match 0036; 86/86 tables; 57/57 partitions (3 defaults); 43/43 migration-only FKs; **294/294** FKs; probes 38 ok / 0 unavailable / 0 errors; expected model consistent |
| `ruff check` on changed/new files | All checks passed |

**Dirty path:** fresh head → `alembic downgrade 0034_posted_link_headers` (0036+0035 downgrade) →
legacy shape asserted: 261 core FKs, snapshot/worksheet new columns absent, tautology check, allocation
UNIQUE `pk_alloc`, `uq_alloc_serial` + `uq_commitment_source` restored, no defaults/functions → seed
violating rows (zero-qty physical line, orphan balance, invalid transfer status, negative
`counts.inventory_count_line.snapshot_qty`,
duplicate costing doc number) → `upgrade head` fails preflight naming all five, no DDL, version stays
0034 → truncate fixture rows → upgrade head succeeds (294 FKs, new catalog). 0036 downgrade preflight
also verified with a row in DEFAULT (fails, no DDL) and after moving it to a month partition (succeeds,
row preserved) followed by re-upgrade.

## 7. Explicit deferrals / residual

* **Posted-immutability triggers: deferred** per plan (do not enable before Phase 3 status/link
  corrections); no audited reset mechanism enabled. Only the existing append-only fact-table triggers
  remain.
* **Phase 3 writers:** snapshot `uom_id` (and counts writer qty_class) not yet populated; worksheet
  `uom_id` not yet written (ownership defaults); revaluation/COGS/landed, allocation writer/reallocate,
  import/transfer/M-14, count qty_class/approval guards, WIP/commitments, fiscal period, cost versions
  are untouched.
* **Residual metadata↔DDL drift (pre-existing I-05, 0010/0009; lead sign-off requested):** exact-name/
  column-order parity is **not** met — `inventory_balance.qty_available` is generated in 0010 DDL vs
  plain metadata; metadata `ck_balance_on_hand` missing from 0010 DDL; installed `ck_balance_lot_committed`
  and `ck_commitment_released_qty` missing from metadata; 4 FK names + 6 PK/unique names differ; 19
  metadata check names absent / 20 installed check names extra; column order differs for `platform.app_user`
  and `inventory_ledger.inventory_balance`. FK/unique/PK/index **semantics** and all 0033–0036 additions
  match; the oracle pins installed names. See `PHASE2-EXIT.md` §3 #7 for the exact inventory.
* Line-level FKs outside C-14 not added (incl. `inventory_adjustment.reason_code_id`, costing links,
  etc.). `qty_class` constrained to ON_HAND only. Partition maintenance functions/script not wired to a
  job handler.
* Real-copy duplicate measurement/rehearsal waived by user (disposable data); `audit.before.json` and
  other historical baseline docs not rewritten.
